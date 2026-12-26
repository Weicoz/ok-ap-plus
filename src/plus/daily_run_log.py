"""ok-ap-plus 日常任务结构化脱敏执行台账（JSONL，纯 Python 标准库，0 第三方依赖）。

契约为 ap-ops-engine ``runs.jsonl`` 的 plus 扩展补齐：
- 默认落盘 ``logs/okap_daily_runs.jsonl``（复用 ok-script 日志目录），支持
  ``OKAP_RUNS_LOG`` 覆盖路径、``OKAP_RUN_ID`` 覆盖运行标识；
- 每个子任务一条 ``subtask`` 记录（任务名、开始时间、耗时 ms、状态/退出码、
  错误码/错误摘要），每次失败/超时/异常一条 ``failure`` 记录，每轮一条
  ``round`` 汇总与整次运行一条 ``run`` 汇总；
- 自动关联 MCP ``logs/mcp/<run_id>/run.log``（当任务由 ok-script MCP 驱动）或
  ``logs/ok-script.log``，不修改既有 MCP ``status.json`` 与文本日志；
- 写入前强制经 ``src/plus/redaction.py`` 脱敏；超 5MB 轻量轮转；
- 写盘失败仅向 stderr 输出脱敏告警，绝不抛出、吞错或改变业务退出码，失败账号/
  错误传播仍由原 runner 语义决定。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Generator, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.plus.redaction import (
    DEFAULT_PRESERVE_KEYS,
    is_sensitive_key,
    redact_pii_text,
    sanitize_payload,
    sanitize_text,
)

RUN_LOG_SCHEMA_VERSION = "1.0.0"
REPO_NAME = "ok-ap-plus"
ENTRY_NAME = "daily_task_runner"
ENV_RUNS_LOG = "OKAP_RUNS_LOG"
ENV_RUN_ID = "OKAP_RUN_ID"
DEFAULT_RUN_LOG_RELATIVE = Path("logs") / "okap_daily_runs.jsonl"
MAX_RUN_LOG_BYTES = 5 * 1024 * 1024
_CST_TZ = timezone(timedelta(hours=8))
_MAX_ERROR_SUMMARY_CHARS = 1200
_MCP_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FREE_TEXT_KEYS: frozenset[str] = frozenset(
    {"error_summary", "exception", "message", "error", "detail", "summary", "task_name", "failed_task"}
)

EXIT_SUCCESS = 0
EXIT_FAILED = 1
EXIT_ABORTED = 2

_EXCEPTION_CODE_MAP: dict[str, str] = {
    "WaitFailedException": "TASK_TIMEOUT",
    "TimeoutError": "TASK_TIMEOUT",
    "PageNotFoundError": "PAGE_NOT_FOUND",
    "MapArrivalTimeout": "MAP_ARRIVAL_TIMEOUT",
    "HatchClaimFailed": "HATCH_CLAIM_FAILED",
    "CombatTeamError": "COMBAT_TEAM_ERROR",
    "TaskDisabledException": "TASK_DISABLED",
    "FinishedException": "TASK_FINISHED",
    "RuntimeError": "RUNTIME_ERROR",
    "ValueError": "VALUE_ERROR",
    "OSError": "OS_ERROR",
}
_SECRET_ENV_KEYS: tuple[str, ...] = ("OK_SCRIPT_MCP_TOKEN",)


def now_cst_iso() -> str:
    """返回当前 +08:00 秒级 ISO 时间戳。"""
    return datetime.now(_CST_TZ).replace(microsecond=0).isoformat()


def resolve_run_log_path(log_path: str | Path | None = None) -> Path:
    """解析台账路径：显式入参 > OKAP_RUNS_LOG > 当前目录 logs/okap_daily_runs.jsonl。"""
    raw = str(log_path).strip() if log_path is not None else ""
    if not raw:
        raw = os.environ.get(ENV_RUNS_LOG, "").strip()
    if raw:
        return Path(os.path.expanduser(raw)).resolve()
    return (Path.cwd() / DEFAULT_RUN_LOG_RELATIVE).resolve()


def _sanitize_run_id(raw: Any, runtime_secrets: Iterable[str] = ()) -> str:
    text = sanitize_text(str(raw or ""), runtime_secrets=runtime_secrets).strip()
    if text and _SAFE_RUN_ID_RE.fullmatch(text):
        return text
    if text:
        return text[:64]
    return uuid.uuid4().hex


def _warn_stderr(message: str) -> None:
    """仅向 stderr 写告警；sys.stderr 为 None 或写入失败时绝不改写到 stdout 且不抛出。"""
    for stream in (sys.stderr, sys.__stderr__):
        if stream is None:
            continue
        try:
            stream.write(message + "\n")
            stream.flush()
            return
        except Exception:
            continue


def _artifact_directory_candidates(task: Any) -> list[str]:
    candidates: list[str] = []
    executor = getattr(task, "executor", None)
    current_task = getattr(executor, "current_task", None)
    for obj in (task, executor, current_task):
        if obj is None:
            continue
        for attr in ("artifact_directory", "artifact_dir"):
            with contextlib.suppress(Exception):
                value = getattr(obj, attr, None)
                if value:
                    candidates.append(str(value))
    return candidates


def _resolve_mcp_run_id(task: Any) -> str | None:
    for candidate in _artifact_directory_candidates(task):
        with contextlib.suppress(Exception):
            name = Path(candidate.rstrip("/\\")).name
            if _MCP_RUN_ID_RE.fullmatch(name):
                return name
    return None


def resolve_run_id(task: Any = None, *, runtime_secrets: Iterable[str] = ()) -> tuple[str, str]:
    """解析运行标识，返回 ``(run_id, source)``；source 为 env/mcp/local。"""
    env_run_id = os.environ.get(ENV_RUN_ID, "").strip()
    if env_run_id:
        return _sanitize_run_id(env_run_id, runtime_secrets), "env"
    mcp_run_id = _resolve_mcp_run_id(task)
    if mcp_run_id:
        return mcp_run_id, "mcp"
    return uuid.uuid4().hex, "local"


def resolve_log_locator(run_id_source: str, run_id: str) -> str:
    if run_id_source == "mcp":
        return f"logs/mcp/{run_id}/run.log"
    return "logs/ok-script.log"


def _read_git_head_branch(git_entry: Path) -> str | None:
    try:
        if git_entry.is_dir():
            head_path = git_entry / "HEAD"
        elif git_entry.is_file():
            first_line = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if not first_line.lower().startswith("gitdir:"):
                return None
            raw_gitdir = first_line.split(":", 1)[1].strip()
            gitdir_path = Path(raw_gitdir)
            if not gitdir_path.is_absolute():
                gitdir_path = (git_entry.parent / gitdir_path).resolve()
            head_path = gitdir_path / "HEAD"
        else:
            return None
        if not head_path.is_file():
            return None
        head_text = head_path.read_text(encoding="utf-8", errors="ignore").strip()
        if head_text.startswith("ref: refs/heads/"):
            return head_text[len("ref: refs/heads/") :].strip() or None
        if head_text.startswith("ref: "):
            return head_text[len("ref: ") :].strip() or None
        return head_text[:12] if head_text else None
    except OSError:
        return None


def detect_git_branch(start_dir: Path | None = None) -> str:
    """快速纯文件探测当前 Git 分支（兼容 worktree ``.git`` 文件，零子进程开销）。"""
    candidates: list[Path] = []
    if start_dir is not None:
        candidates.append(Path(start_dir))
    else:
        with contextlib.suppress(OSError):
            candidates.append(Path.cwd())
        candidates.append(Path(__file__).resolve().parent)
    seen: set[Path] = set()
    for base in candidates:
        with contextlib.suppress(OSError):
            cur = base.resolve()
            for parent in (cur, *cur.parents):
                if parent in seen:
                    continue
                seen.add(parent)
                git_entry = parent / ".git"
                if git_entry.exists():
                    branch = _read_git_head_branch(git_entry)
                    if branch:
                        return sanitize_text(branch)
                    break
    return "unknown"


def classify_exception_code(exc: BaseException) -> str:
    """把异常稳定映射为结构化大写错误码。"""
    name = type(exc).__name__
    mapped = _EXCEPTION_CODE_MAP.get(name)
    if mapped:
        return mapped
    code = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    code = re.sub(r"[^A-Za-z0-9]+", "_", code).strip("_").upper()
    return code or "UNKNOWN_ERROR"


def account_fingerprint(account_id: Any) -> str | None:
    """返回账号标识的不可逆短指纹，避免在台账写入原始账号/UID 标识。"""
    raw = str(account_id or "").strip()
    if not raw:
        return None
    return "acc_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _harden_free_text(obj: Any, runtime_secrets: tuple[str, ...], *, redact: bool = False) -> Any:
    if isinstance(obj, str):
        return redact_pii_text(obj, runtime_secrets=runtime_secrets) if redact else obj
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for key, value in obj.items():
            key_low = str(key).strip().lower()
            if key_low in DEFAULT_PRESERVE_KEYS:
                cleaned[key] = value
                continue
            cleaned[key] = _harden_free_text(value, runtime_secrets, redact=redact or key_low in _FREE_TEXT_KEYS)
        return cleaned
    if isinstance(obj, list):
        return [_harden_free_text(item, runtime_secrets, redact=redact) for item in obj]
    if isinstance(obj, tuple):
        return [_harden_free_text(item, runtime_secrets, redact=redact) for item in obj]
    return obj


def _cap_text(value: Any, limit: int = _MAX_ERROR_SUMMARY_CHARS) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "..."
    return value


def _cap_nested(value: Any, limit: int = _MAX_ERROR_SUMMARY_CHARS) -> Any:
    if isinstance(value, str):
        return _cap_text(value, limit)
    if isinstance(value, dict):
        return {key: _cap_nested(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_cap_nested(item, limit) for item in value]
    return value


def build_daily_record(
    record_type: str,
    *,
    run_id: str,
    run_id_source: str = "local",
    log_locator: str = "logs/ok-script.log",
    entry: str = ENTRY_NAME,
    branch: str | None = None,
    ts: str | None = None,
    started_at: str | None = None,
    duration_ms: int = 0,
    status: str = "",
    exit_code: int = 0,
    error_code: str | None = None,
    error_summary: str | None = None,
    task_name: str | None = None,
    failed_task: str | None = None,
    round_index: int | None = None,
    repeat_total: int | None = None,
    account_ref: str | None = None,
    summary: Any = None,
    extra: Mapping[str, Any] | None = None,
    runtime_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """构建并深度脱敏一条日常执行台账记录（对齐 ap-ops-engine 最小 Schema 并扩展日常字段）。"""
    secrets = tuple(runtime_secrets)
    now = now_cst_iso()
    rec: dict[str, Any] = {
        "schema_version": RUN_LOG_SCHEMA_VERSION,
        "ts": ts or now,
        "repo": REPO_NAME,
        "entry": entry,
        "action": record_type,
        "record_type": record_type,
        "run_id": _sanitize_run_id(run_id, secrets),
        "run_id_source": run_id_source,
        "log_locator": log_locator,
        "branch": branch if branch is not None else detect_git_branch(),
        "fault_id": None,
        "started_at": started_at or ts or now,
        "duration_ms": max(0, int(duration_ms)),
        "status": str(status or ("success" if int(exit_code) == 0 else "failed")),
        "exit_code": int(exit_code),
        "error_code": str(error_code).strip().upper() if error_code else None,
        "error_summary": error_summary,
    }
    if task_name is not None:
        rec["task_name"] = task_name
    if failed_task is not None:
        rec["failed_task"] = failed_task
    if round_index is not None:
        rec["round"] = int(round_index)
    if repeat_total is not None:
        rec["repeat_total"] = int(repeat_total)
    if account_ref is not None:
        rec["account_ref"] = account_ref
    if extra:
        for key, value in extra.items():
            if key not in rec:
                rec[key] = value
        rec["run_id"] = _sanitize_run_id(run_id, secrets)
    rec["summary"] = summary
    cleaned = sanitize_payload(rec, runtime_secrets=secrets)
    cleaned = _harden_free_text(cleaned, secrets)
    if isinstance(cleaned, dict):
        cleaned["error_summary"] = _cap_text(cleaned.get("error_summary"))
        if "summary" in cleaned:
            cleaned["summary"] = _cap_nested(cleaned["summary"])
        if "exception" in cleaned:
            cleaned["exception"] = _cap_text(cleaned["exception"])
    return cleaned


@contextlib.contextmanager
def _runs_file_lock(lock_path: Path, *, timeout_s: float = 2.0) -> Generator[Path, None, None]:
    """同目录跨进程排他文件锁（Windows msvcrt.locking / POSIX fcntl.flock）。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                with contextlib.suppress(OSError):
                    os.write(fd, b"0")
            deadline = time.monotonic() + max(0.1, float(timeout_s))
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待日常执行台账文件锁超时: {lock_path}") from None
                    time.sleep(0.01)
        else:
            import fcntl

            deadline = time.monotonic() + max(0.1, float(timeout_s))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待日常执行台账文件锁超时: {lock_path}") from None
                    time.sleep(0.01)
        yield lock_path
    finally:
        if locked:
            with contextlib.suppress(OSError):
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _rotate_if_needed(path: Path, *, max_bytes: int = MAX_RUN_LOG_BYTES) -> None:
    if max_bytes <= 0:
        return
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size < max_bytes:
        return
    rotated = path.with_name(f"{path.name}.1")
    for attempt in range(5):
        try:
            os.replace(path, rotated)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt >= 4:
                raise
            time.sleep(0.02 * (attempt + 1))


def append_daily_record(
    record: dict[str, Any],
    *,
    log_path: str | Path | None = None,
    max_bytes: int = MAX_RUN_LOG_BYTES,
) -> Path | None:
    """加锁追加写入单条脱敏记录；超阈值先轮转；写盘失败仅 stderr 告警绝不抛异常。"""
    try:
        target = resolve_run_log_path(log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        cleaned = sanitize_payload(record)
        line = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")) + "\n"
        lock_path = target.parent / f".{target.name}.lock"
        with _runs_file_lock(lock_path):
            with contextlib.suppress(OSError):
                _rotate_if_needed(target, max_bytes=max_bytes)
            with target.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
        return target
    except Exception as exc:
        with contextlib.suppress(Exception):
            warn = sanitize_text(f"[ok-ap-plus] 日常执行台账写入失败（不影响业务退出码）: {type(exc).__name__}: {exc}")
            _warn_stderr(warn)
        return None


def read_daily_records(log_path: str | Path | None = None) -> list[dict[str, Any]]:
    """只读加载 okap_daily_runs.jsonl 有效记录（供诊断与单测使用）。"""
    target = resolve_run_log_path(log_path)
    if not target.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                out.append(parsed)
    except OSError:
        return out
    return out


class DailyRunLedger:
    """把 DailyTaskRunner 的执行事件写成结构化脱敏 JSONL；任何异常都不影响业务。"""

    def __init__(self, task: Any, *, log_path: str | Path | None = None, enabled: bool = True):
        self.task = task
        self.log_path = log_path
        self.enabled = enabled
        self._run_id: str | None = None
        self._run_id_source: str = "local"
        self._log_locator: str = "logs/ok-script.log"
        self._branch: str | None = None
        self._run_started_at: str | None = None
        self._run_start_monotonic: float | None = None
        self._known_secrets: list[str] = []
        self._attempt_key: str | None = None
        self._attempt_started_at: str | None = None
        self._attempt_start_monotonic: float | None = None
        self._attempt_task_recorded: bool = False
        self._attempt_failure_recorded: bool = False
        self._attempt_failure_code: str | None = None
        self._attempt_failure_summary: str | None = None
        self._round_index: int | None = None
        self._round_repeat_total: int = 0
        self._round_started_at: str | None = None
        self._round_start_monotonic: float | None = None
        self._round_error_code: str | None = None
        self._round_error_summary: str = ""
        self._last_exception_code: str | None = None
        self._last_exception_summary: str = ""

    def _warning(self, stage: str, exc: BaseException) -> None:
        try:
            message = sanitize_text(
                f"[ok-ap-plus] 日常执行台账{stage}异常（不影响任务执行）: {type(exc).__name__}: {exc}"
            )
        except Exception:
            message = "[ok-ap-plus] 日常执行台账异常（不影响任务执行）"
        _warn_stderr(message)

    def begin_run(self) -> None:
        if not self.enabled:
            return
        self._last_exception_code = None
        self._last_exception_summary = ""
        self._round_error_code = None
        self._round_error_summary = ""
        self.clear_task_attempt()
        self.end_round()
        self.runtime_secrets()
        self._run_id, self._run_id_source = resolve_run_id(self.task, runtime_secrets=tuple(self._known_secrets))
        self._log_locator = resolve_log_locator(self._run_id_source, self._run_id)
        self._branch = detect_git_branch()
        self._run_started_at = now_cst_iso()
        self._run_start_monotonic = time.perf_counter()

    def _ensure_context(self) -> None:
        if self._run_id is None:
            self.runtime_secrets()
            self._run_id, self._run_id_source = resolve_run_id(self.task, runtime_secrets=tuple(self._known_secrets))
            self._log_locator = resolve_log_locator(self._run_id_source, self._run_id)
        if self._branch is None:
            self._branch = detect_git_branch()

    @property
    def active_attempt_key(self) -> str | None:
        return self._attempt_key

    @property
    def attempt_failure_recorded(self) -> bool:
        return self._attempt_failure_recorded

    @property
    def attempt_failure_code(self) -> str | None:
        return self._attempt_failure_code

    @property
    def attempt_failure_summary(self) -> str | None:
        return self._attempt_failure_summary

    def attempt_timing(self) -> tuple[str, int]:
        started_at = self._attempt_started_at or now_cst_iso()
        if self._attempt_start_monotonic is None:
            return started_at, 0
        return started_at, max(0, round((time.perf_counter() - self._attempt_start_monotonic) * 1000))

    def begin_task_attempt(self, key: str) -> None:
        self._attempt_key = key
        self._attempt_started_at = now_cst_iso()
        self._attempt_start_monotonic = time.perf_counter()
        self._attempt_task_recorded = False
        self._attempt_failure_recorded = False
        self._attempt_failure_code = None
        self._attempt_failure_summary = None

    def clear_task_attempt(self) -> None:
        self._attempt_key = None
        self._attempt_started_at = None
        self._attempt_start_monotonic = None
        self._attempt_task_recorded = False
        self._attempt_failure_recorded = False
        self._attempt_failure_code = None
        self._attempt_failure_summary = None

    def begin_round(self, round_index: int, repeat_total: int) -> None:
        self.clear_task_attempt()
        self._round_index = round_index
        self._round_repeat_total = repeat_total
        self._round_started_at = now_cst_iso()
        self._round_start_monotonic = time.perf_counter()
        self._round_error_code = None
        self._round_error_summary = ""

    def end_round(self) -> None:
        self._round_index = None
        self._round_repeat_total = 0
        self._round_started_at = None
        self._round_start_monotonic = None
        self._round_error_code = None
        self._round_error_summary = ""

    def note_exception(self, error_code: str, summary: str) -> None:
        self._last_exception_code = error_code
        self._last_exception_summary = summary
        self._round_error_code = error_code
        self._round_error_summary = summary

    @property
    def run_id(self) -> str:
        self._ensure_context()
        assert self._run_id is not None
        return self._run_id

    @property
    def run_id_source(self) -> str:
        self._ensure_context()
        return self._run_id_source

    @property
    def run_started_at(self) -> str:
        if self._run_started_at is None:
            self._run_started_at = now_cst_iso()
        return self._run_started_at

    def run_elapsed_ms(self) -> int:
        if self._run_start_monotonic is None:
            return 0
        return max(0, round((time.perf_counter() - self._run_start_monotonic) * 1000))

    def runtime_secrets(self, account: Mapping[str, Any] | None = None) -> tuple[str, ...]:
        def _add(value: Any) -> None:
            if isinstance(value, str):
                text = value.strip()
                if len(text) >= 4 and text not in self._known_secrets:
                    self._known_secrets.append(text)

        for attr in ("current_user", "current_account_id", "current_account_name", "username"):
            with contextlib.suppress(Exception):
                _add(getattr(self.task, attr, ""))
        if isinstance(account, Mapping):
            for key in ("account_user", "account_id", "username", "current_user"):
                _add(account.get(key))
        for env_key in _SECRET_ENV_KEYS:
            _add(os.environ.get(env_key, ""))
        config = getattr(self.task, "config", None)
        if isinstance(config, Mapping):
            for key, value in config.items():
                if not isinstance(value, str):
                    continue
                if str(key).strip() == "账号列表":
                    for raw_line in value.splitlines():
                        parts = [part.strip() for part in raw_line.split(",", 1)]
                        for part in parts:
                            _add(part)
                elif is_sensitive_key(str(key)) and len(value) <= 256:
                    _add(value)
        return tuple(self._known_secrets)

    def _write(self, record_type: str, *, account: Mapping[str, Any] | None = None, **fields: Any) -> None:
        if not self.enabled:
            return
        try:
            self._ensure_context()
            secrets = self.runtime_secrets(account)
            account_ref = account_fingerprint(account.get("account_id")) if isinstance(account, Mapping) else None
            record = build_daily_record(
                record_type,
                run_id=self.run_id,
                run_id_source=self._run_id_source,
                log_locator=self._log_locator,
                branch=self._branch,
                account_ref=account_ref,
                runtime_secrets=secrets,
                **fields,
            )
            append_daily_record(record, log_path=self.log_path)
        except Exception as exc:
            self._warning("写入", exc)

    def _write_subtask(
        self,
        *,
        task_name: str,
        started_at: str,
        duration_ms: int,
        status: str,
        exit_code: int,
        error_code: str | None,
        error_summary: str | None,
        account: Mapping[str, Any] | None,
    ) -> None:
        self.record_subtask(
            task_name=task_name,
            started_at=started_at,
            duration_ms=duration_ms,
            status=status,
            exit_code=exit_code,
            round_index=self._round_index,
            repeat_total=self._round_repeat_total or None,
            error_code=error_code,
            error_summary=error_summary,
            account=account,
        )

    def _write_failure(
        self,
        *,
        failed_task: str,
        error_code: str,
        error_summary: str,
        stage: str,
        started_at: str,
        duration_ms: int,
        account: Mapping[str, Any] | None,
    ) -> None:
        self.record_failure(
            failed_task=failed_task,
            error_code=error_code,
            error_summary=error_summary,
            stage=stage,
            started_at=started_at,
            duration_ms=duration_ms,
            round_index=self._round_index,
            repeat_total=self._round_repeat_total or None,
            account=account,
        )

    def record_skipped(self, *, task_name: str, account: Mapping[str, Any] | None = None) -> None:
        self._write_subtask(
            task_name=task_name,
            started_at=now_cst_iso(),
            duration_ms=0,
            status="skipped",
            exit_code=EXIT_SUCCESS,
            error_code=None,
            error_summary=None,
            account=account,
        )

    def record_task_outcome(
        self,
        *,
        status: str,
        exit_code: int,
        error_code: str | None = None,
        error_summary: str | None = None,
        started_at: str | None = None,
        duration_ms: int | None = None,
        task_name: str | None = None,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        # 显式 task_name 用于制作类任务在结束后补记结果；仅当它与当前尝试一致时才占用尝试去重标记。
        matches_attempt = task_name is None or self._attempt_key is None or self._attempt_key == task_name
        if matches_attempt and self._attempt_task_recorded:
            return
        key = task_name or self._attempt_key
        if not key:
            return
        if matches_attempt:
            self._attempt_task_recorded = True
        default_started_at, default_duration_ms = self.attempt_timing()
        self._write_subtask(
            task_name=key,
            started_at=started_at or default_started_at,
            duration_ms=duration_ms if duration_ms is not None else default_duration_ms,
            status=status,
            exit_code=exit_code,
            error_code=error_code,
            error_summary=error_summary,
            account=account,
        )

    def record_manual_failure(
        self,
        *,
        failed_task: str,
        message: str,
        error_code: str | None = None,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        should_mark_attempt = self._attempt_key is None or self._attempt_key == failed_task
        if should_mark_attempt and self._attempt_failure_recorded:
            return
        code = error_code or "TASK_FAILURE"
        if should_mark_attempt:
            self._attempt_failure_recorded = True
            self._attempt_failure_code = code
            self._attempt_failure_summary = message
        started_at, duration_ms = self.attempt_timing()
        self._write_failure(
            failed_task=failed_task,
            error_code=code,
            error_summary=message,
            stage="task" if self._attempt_key else "manual",
            started_at=started_at,
            duration_ms=duration_ms,
            account=account,
        )

    def record_failure_event(
        self,
        *,
        failed_task: str,
        error_code: str,
        error_summary: str,
        stage: str,
        started_at: str | None = None,
        duration_ms: int | None = None,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        default_started_at, default_duration_ms = self.attempt_timing()
        self._write_failure(
            failed_task=str(failed_task or "").strip() or stage,
            error_code=error_code,
            error_summary=error_summary,
            stage=stage,
            started_at=started_at or default_started_at,
            duration_ms=duration_ms if duration_ms is not None else default_duration_ms,
            account=account,
        )

    def record_round_summary(
        self,
        *,
        round_index: int,
        repeat_total: int,
        round_summary: Mapping[str, Any],
        summary_status: str,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        round_status = "completed"
        exit_code = EXIT_SUCCESS
        if summary_status == "已中止":
            round_status, exit_code = "aborted", EXIT_ABORTED
        elif summary_status == "异常结束" or self._round_error_code:
            round_status, exit_code = "exception", EXIT_FAILED
        elif round_summary.get("failed"):
            round_status, exit_code = "failed", EXIT_FAILED
        error_code = self._round_error_code
        error_summary = self._round_error_summary or None
        failed = list(round_summary.get("failed", []))
        if round_status == "failed" and not error_code:
            error_code = "TASK_FAILED"
            error_summary = ", ".join(failed)
        duration_ms = 0
        if self._round_start_monotonic is not None:
            duration_ms = max(0, round((time.perf_counter() - self._round_start_monotonic) * 1000))
        self.record_round(
            round_index=round_index,
            repeat_total=repeat_total,
            status=round_status,
            exit_code=exit_code,
            started_at=self._round_started_at or now_cst_iso(),
            duration_ms=duration_ms,
            success=list(round_summary.get("success", [])),
            failed=failed,
            aborted=list(round_summary.get("aborted", [])),
            skipped=list(round_summary.get("skipped", [])),
            unfinished=list(round_summary.get("all", [])),
            error_code=error_code,
            error_summary=error_summary,
            account=account,
        )

    def record_yielded_round(
        self,
        *,
        round_index: int,
        repeat_total: int,
        task_status: Mapping[str, list[str]],
        account: Mapping[str, Any] | None = None,
    ) -> None:
        failed = list(task_status.get("failed", []))
        status = "failed" if failed else "yielded"
        duration_ms = 0
        if self._round_start_monotonic is not None:
            duration_ms = max(0, round((time.perf_counter() - self._round_start_monotonic) * 1000))
        self.record_round(
            round_index=round_index,
            repeat_total=repeat_total,
            status=status,
            exit_code=EXIT_FAILED if failed else EXIT_SUCCESS,
            started_at=self._round_started_at or now_cst_iso(),
            duration_ms=duration_ms,
            success=list(task_status.get("success", [])),
            failed=failed,
            aborted=list(task_status.get("aborted", [])),
            skipped=list(task_status.get("skipped", [])),
            unfinished=list(task_status.get("all", [])),
            error_code="TASK_FAILED" if failed else None,
            error_summary=", ".join(failed) if failed else None,
            account=account,
        )

    def record_base_exception(
        self, exc: BaseException, *, task_key: str = "", account: Mapping[str, Any] | None = None
    ) -> None:
        code = classify_exception_code(exc)
        reason = str(exc) or type(exc).__name__
        summary = f"{type(exc).__name__}: {reason}" if reason != type(exc).__name__ else type(exc).__name__
        started_at, duration_ms = self.attempt_timing()
        if self._attempt_key is not None:
            self.record_task_outcome(
                status="aborted",
                exit_code=EXIT_ABORTED,
                error_code=code,
                error_summary=summary,
                started_at=started_at,
                duration_ms=duration_ms,
                account=account,
            )
        self.record_failure_event(
            failed_task=self._attempt_key or task_key or "runner",
            error_code=code,
            error_summary=summary,
            stage="task" if self._attempt_key else "runner",
            started_at=started_at,
            duration_ms=duration_ms,
            account=account,
        )

    def finish_run(
        self,
        *,
        final_summary: Mapping[str, Any],
        failure_details: Mapping[str, Mapping[str, str]],
        task_status: Mapping[str, list[str]],
        rounds_executed: int,
        active_exception: BaseException | None = None,
    ) -> None:
        status_value = str(final_summary.get("status", "") or "")
        exit_code = EXIT_SUCCESS
        if status_value in ("部分失败", "异常结束"):
            exit_code = EXIT_FAILED
        elif status_value == "已中止":
            exit_code = EXIT_ABORTED
        all_fail_tasks: list[dict[str, Any]] = []
        failed_names: set[str] = set()
        for entry in final_summary.get("all_fail_tasks", []) or []:
            round_no, failed_tasks = entry if isinstance(entry, tuple) else (None, entry)
            all_fail_tasks.append({"round": round_no, "failed": list(failed_tasks)})
            failed_names.update(str(name) for name in failed_tasks)
        failures: list[dict[str, str]] = []
        for tasks_map in (failure_details or {}).values():
            if not isinstance(tasks_map, Mapping):
                continue
            for task_name, message in tasks_map.items():
                failures.append({"failed_task": str(task_name), "error_summary": str(message)})
                failed_names.add(str(task_name))
        failed_names.update(str(name) for name in task_status.get("failed", []))
        error_code = self._last_exception_code
        error_summary = self._last_exception_summary or None
        if active_exception is not None and status_value not in ("部分失败", "异常结束", "已中止"):
            status_value = "异常结束"
            exit_code = EXIT_FAILED
            error_code = classify_exception_code(active_exception)
            reason = str(active_exception) or type(active_exception).__name__
            error_summary = (
                f"{type(active_exception).__name__}: {reason}"
                if reason != type(active_exception).__name__
                else type(active_exception).__name__
            )
        if status_value == "运行中" and failed_names:
            status_value = "部分失败"
        if status_value in ("部分失败", "异常结束") and exit_code == EXIT_SUCCESS:
            exit_code = EXIT_FAILED
        if status_value == "部分失败" and not error_code:
            error_code = "TASK_FAILED"
        if not error_summary and failed_names:
            first_failure = failures[0]["error_summary"] if failures else ""
            error_summary = first_failure or ", ".join(sorted(failed_names))
        self.record_run(
            status=status_value or "unknown",
            exit_code=exit_code,
            started_at=self.run_started_at,
            duration_ms=self.run_elapsed_ms(),
            rounds_executed=rounds_executed,
            actual_repeat_total=int(final_summary.get("actual_repeat_total", 0) or 0),
            all_fail_tasks=all_fail_tasks,
            failures=failures,
            failed_tasks=sorted(failed_names),
            exception=str(final_summary.get("exception", "") or ""),
            error_code=error_code,
            error_summary=error_summary,
        )

    def record_subtask(
        self,
        *,
        task_name: str,
        started_at: str,
        duration_ms: int,
        status: str,
        exit_code: int,
        round_index: int | None = None,
        repeat_total: int | None = None,
        error_code: str | None = None,
        error_summary: str | None = None,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        self._write(
            "subtask",
            account=account,
            task_name=task_name,
            started_at=started_at,
            duration_ms=duration_ms,
            status=status,
            exit_code=exit_code,
            error_code=error_code,
            error_summary=error_summary,
            round_index=round_index,
            repeat_total=repeat_total,
            summary={
                "task": task_name,
                "status": status,
                "exit_code": exit_code,
                "error_code": error_code,
            },
        )

    def record_failure(
        self,
        *,
        failed_task: str,
        error_code: str,
        error_summary: str,
        stage: str = "task",
        started_at: str | None = None,
        duration_ms: int = 0,
        round_index: int | None = None,
        repeat_total: int | None = None,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        self._write(
            "failure",
            account=account,
            task_name=failed_task,
            failed_task=failed_task,
            started_at=started_at,
            duration_ms=duration_ms,
            status="failed",
            exit_code=EXIT_FAILED,
            error_code=error_code,
            error_summary=error_summary,
            round_index=round_index,
            repeat_total=repeat_total,
            extra={"stage": stage},
            summary={
                "failed_task": failed_task,
                "error_code": error_code,
                "stage": stage,
            },
        )

    def record_round(
        self,
        *,
        round_index: int,
        repeat_total: int,
        status: str,
        exit_code: int,
        started_at: str,
        duration_ms: int,
        success: list[str],
        failed: list[str],
        aborted: list[str],
        skipped: list[str],
        unfinished: list[str],
        error_code: str | None = None,
        error_summary: str | None = None,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        counts = {
            "total": sum(map(len, (success, failed, aborted, skipped, unfinished))),
            "success": len(success),
            "failed": len(failed),
            "aborted": len(aborted),
            "skipped": len(skipped),
            "unfinished": len(unfinished),
        }
        self._write(
            "round",
            account=account,
            started_at=started_at,
            duration_ms=duration_ms,
            status=status,
            exit_code=exit_code,
            error_code=error_code,
            error_summary=error_summary,
            round_index=round_index,
            repeat_total=repeat_total,
            extra={
                "success": list(success),
                "failed": list(failed),
                "aborted": list(aborted),
                "skipped": list(skipped),
                "unfinished": list(unfinished),
                "counts": counts,
            },
            summary={"round": round_index, "repeat_total": repeat_total, "counts": counts},
        )

    def record_run(
        self,
        *,
        status: str,
        exit_code: int,
        started_at: str,
        duration_ms: int,
        rounds_executed: int,
        actual_repeat_total: int,
        all_fail_tasks: list[dict[str, Any]],
        failures: list[dict[str, str]],
        exception: str,
        failed_tasks: list[str] | None = None,
        error_code: str | None = None,
        error_summary: str | None = None,
    ) -> None:
        failed_names: set[str] = set()
        for item in all_fail_tasks:
            failed_names.update(str(name) for name in item.get("failed", []))
        for item in failures:
            name = str(item.get("failed_task", "") or "").strip()
            if name:
                failed_names.add(name)
        for name in failed_tasks or []:
            if str(name).strip():
                failed_names.add(str(name))
        failed_task_count = len(failed_names)
        self._write(
            "run",
            started_at=started_at,
            duration_ms=duration_ms,
            status=status,
            exit_code=exit_code,
            error_code=error_code,
            error_summary=error_summary,
            extra={
                "rounds_executed": rounds_executed,
                "actual_repeat_total": actual_repeat_total,
                "all_fail_tasks": all_fail_tasks,
                "failed_tasks": sorted(failed_names),
                "failed_task_count": failed_task_count,
                "failures": failures,
                "exception": exception,
            },
            summary={
                "status": status,
                "rounds_executed": rounds_executed,
                "actual_repeat_total": actual_repeat_total,
                "failed_task_count": failed_task_count,
                "failure_count": len(failures),
            },
        )


__all__ = [
    "DEFAULT_RUN_LOG_RELATIVE",
    "ENTRY_NAME",
    "ENV_RUNS_LOG",
    "ENV_RUN_ID",
    "EXIT_ABORTED",
    "EXIT_FAILED",
    "EXIT_SUCCESS",
    "MAX_RUN_LOG_BYTES",
    "REPO_NAME",
    "RUN_LOG_SCHEMA_VERSION",
    "DailyRunLedger",
    "account_fingerprint",
    "append_daily_record",
    "build_daily_record",
    "classify_exception_code",
    "detect_git_branch",
    "now_cst_iso",
    "read_daily_records",
    "resolve_log_locator",
    "resolve_run_id",
    "resolve_run_log_path",
]
