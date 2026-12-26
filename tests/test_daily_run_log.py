"""ok-ap-plus 日常任务结构化脱敏执行台账回归测试。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.task.exceptions import FinishedException, TaskDisabledException, WaitFailedException

from src.plus.daily_run_log import (
    ENV_RUN_ID,
    ENV_RUNS_LOG,
    EXIT_ABORTED,
    EXIT_FAILED,
    EXIT_SUCCESS,
    REPO_NAME,
    RUN_LOG_SCHEMA_VERSION,
    append_daily_record,
    build_daily_record,
    classify_exception_code,
    read_daily_records,
    resolve_run_log_path,
)
from src.plus.redaction import (
    contains_sensitive_leak,
    is_sensitive_key,
    redact_pii_recursive,
    redact_pii_text,
    sanitize_payload,
    sanitize_text,
)
from src.tasks.daily.daily_task_runner import DailyTaskRunner

KEYS = ("家园每日", "委托每日", "每日收菜")


def _fake_uid() -> str:
    return "".join(["10", "00", "00", "00", "001"])


def _fake_phone() -> str:
    return "".join(["138", "0013", "8000"])


def _fake_email() -> str:
    return "ops.tester" + "@example.com"


def _fake_win_path(user: str = "demo_win_user") -> str:
    return "C:\\" + "Users" + "\\" + user + "\\orca\\ok-ap-plus"


def _fake_pem() -> str:
    head = "-----" + "BEGIN RSA PRIVATE " + "KEY-----"
    tail = "-----" + "END RSA PRIVATE " + "KEY-----"
    return f"{head}\nMIIEFAKEBODYDATA1234567890\n{tail}"


class TestRedaction(unittest.TestCase):
    def test_sanitize_text_redacts_required_pii_and_secrets(self):
        fake_uid = _fake_uid()
        fake_phone = _fake_phone()
        fake_phone_dash = "+86 " + "-".join(["139", "1234", "5678"])
        fake_email = _fake_email()
        win_path = _fake_win_path()
        mac_path = "/" + "Users" + "/demo_mac_user/repo/ok-ap"
        linux_path = "/" + "home" + "/demo_linux_user/.config/okap"
        pem = _fake_pem()
        jwt_tok = ".".join(
            ["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTYifQ", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"]
        )
        bearer_tok = "tok_live_bearer_99887766"
        api_sk = "sk-" + "abcDEF1234567890xyz999"
        api_gh = "ghp_" + "AbCdEf1234567890GhIjKlMnOpQr"
        priv_ip = ".".join(["192", "168", "31", "88"])
        url_cred = f"https://admin_user:UrlPass123@{priv_ip}:8443/api"
        zh_password = "ZhPass456"
        raw = (
            f"UID:{fake_uid} U1D:99887766 phone={fake_phone} alt={fake_phone_dash} email={fake_email} "
            f"win={win_path} mac={mac_path} linux={linux_path} "
            f"Authorization: Bearer {bearer_tok} jwt={jwt_tok} key={api_sk} gh={api_gh} "
            f"url={url_cred} keep_loop=http://127.0.0.1:28080/mcp keep_ver=1.0.0.30 "
            f"用户名:测试员 密码={zh_password}\n{pem}"
        )
        self.assertTrue(contains_sensitive_leak(raw))
        cleaned = sanitize_text(raw)
        for leaked in (
            fake_uid,
            "99887766",
            fake_phone,
            "139-1234-5678",
            fake_email,
            "demo_win_user",
            "demo_mac_user",
            "demo_linux_user",
            "MIIEFAKEBODYDATA1234567890",
            jwt_tok,
            bearer_tok,
            api_sk,
            api_gh,
            "admin_user",
            "UrlPass123",
            priv_ip,
            "测试员",
            "ZhPass456",
        ):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("http://127.0.0.1:28080/mcp", cleaned)
        self.assertIn("1.0.0.30", cleaned)
        self.assertIn("\\orca\\ok-ap-plus", cleaned)
        self.assertFalse(contains_sensitive_leak(cleaned))
        self.assertEqual(sanitize_text(cleaned), cleaned)

    def test_sanitize_payload_redacts_sensitive_keys_and_preserves_run_id(self):
        payload = {
            "run_id": "db41fc8d276b40c4aac5a05c8f8a09e7",
            "用户名": "player_alpha",
            "密码": "p@ssword_zh",
            "账号列表": ["acc1", "acc2"],
            "手机号": _fake_phone(),
            "apiKey": "plain_camel_key",
            "access-token": "plain_kebab_token",
            "nested": {"token": "secret_tok", "message": f"mail {_fake_email()}"},
        }
        cleaned = sanitize_payload(payload)
        self.assertEqual(cleaned["run_id"], "db41fc8d276b40c4aac5a05c8f8a09e7")
        self.assertEqual(cleaned["用户名"], "[REDACTED]")
        self.assertEqual(cleaned["密码"], "[REDACTED]")
        self.assertEqual(cleaned["账号列表"], "[REDACTED]")
        self.assertEqual(cleaned["手机号"], "[REDACTED]")
        self.assertEqual(cleaned["apiKey"], "[REDACTED]")
        self.assertEqual(cleaned["access-token"], "[REDACTED]")
        serialized = json.dumps(cleaned, ensure_ascii=False)
        for leaked in ("player_alpha", "p@ssword_zh", "plain_camel_key", "plain_kebab_token", "secret_tok"):
            self.assertNotIn(leaked, serialized)
        self.assertNotIn(_fake_email(), serialized)

    def test_redact_pii_text_catches_standalone_uid_and_runtime_secrets(self):
        fake_uid = _fake_uid()
        bare = "".join(["9988", "7766", "55"])
        raw = f"玩家UID:{fake_uid} 裸号 {bare} runtime=player_secret_name"
        cleaned = redact_pii_text(raw, runtime_secrets=("player_secret_name",))
        self.assertNotIn(fake_uid, cleaned)
        self.assertNotIn(bare, cleaned)
        self.assertNotIn("player_secret_name", cleaned)
        self.assertIn("[REDACTED_UID]", cleaned)

    def test_preserve_keys_values_are_still_sanitized(self):
        fake_uid = _fake_uid()
        fake_phone = _fake_phone()
        payload = {
            "run_id": "202612190099",
            "fault_id": f"UID:{fake_uid} Bearer tok_secret_abc",
            "recovery_run_id": {"password": "nested_secret_pw"},
        }
        cleaned = sanitize_payload(payload)
        self.assertEqual(cleaned["run_id"], "202612190099")
        self.assertNotIn(fake_uid, json.dumps(cleaned, ensure_ascii=False))
        self.assertNotIn("tok_secret_abc", json.dumps(cleaned, ensure_ascii=False))
        self.assertEqual(cleaned["recovery_run_id"], {"password": "[REDACTED]"})
        direct = sanitize_payload({"fault_id": fake_phone})
        self.assertEqual(direct["fault_id"], "[REDACTED_PHONE]")

    def test_redact_pii_recursive_redacts_sensitive_keys(self):
        cleaned = redact_pii_recursive(
            {
                "run_id": "202612190001",
                "recovery_run_id": "202612190002",
                "password": "plain_password",
                "username": "alice",
                "uid": "12345",
                "nested": {"token": "tok_value"},
            }
        )
        self.assertEqual(cleaned["run_id"], "202612190001")
        self.assertEqual(cleaned["recovery_run_id"], "202612190002")
        self.assertEqual(cleaned["password"], "[REDACTED]")
        self.assertEqual(cleaned["username"], "[REDACTED]")
        self.assertEqual(cleaned["uid"], "[REDACTED]")
        self.assertEqual(cleaned["nested"]["token"], "[REDACTED]")

    def test_text_redaction_covers_quoted_kv_plural_keys_and_mixed_paths(self):
        fake_uid = _fake_uid()
        quoted = f'{{"uid": "{fake_uid}", "user_id": "acc_alice", "password": "pw_quoted"}}'
        cleaned = sanitize_text(quoted)
        for leaked in (fake_uid, "acc_alice", "pw_quoted"):
            self.assertNotIn(leaked, cleaned)
        auth = sanitize_text("token=Basic myplainsecret password=Token supersecretword")
        self.assertNotIn("myplainsecret", auth)
        self.assertNotIn("supersecretword", auth)
        kv = sanitize_text("username=alice_secret user=bob_secret account_id=acc_12345 pwd=mysecret")
        for leaked in ("alice_secret", "bob_secret", "acc_12345", "mysecret"):
            self.assertNotIn(leaked, kv)
        paths = sanitize_text("C:/Users\\\\demo_user\\\\repo C:\\\\Users/demo_user/repo /mnt/c/Users/demo_user/repo")
        self.assertNotIn("demo_user", paths)
        self.assertIn("\\repo", paths)
        self.assertIn("/mnt/c/Users/[REDACTED_USER]/repo", paths)

    def test_sensitive_key_variants_and_account_ref_preserved(self):
        sensitive = ("cookies", "tokens", "secrets", "passwords", "account", "account_list", "pwd", "auth")
        for key in sensitive:
            with self.subTest(key=key):
                self.assertTrue(is_sensitive_key(key), key)
        self.assertFalse(is_sensitive_key("account_ref"))
        self.assertFalse(is_sensitive_key("failed_task"))


class TestDailyRunLogStorage(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._old_env = {key: os.environ.get(key) for key in (ENV_RUNS_LOG, ENV_RUN_ID)}

    def tearDown(self):
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def test_env_override_default_path_schema_and_redaction(self):
        log_file = self.tmp_path / "runs.jsonl"
        os.environ[ENV_RUNS_LOG] = str(log_file)
        self.assertEqual(resolve_run_log_path(), log_file.resolve())

        fake_uid = _fake_uid()
        fake_phone = _fake_phone()
        record = build_daily_record(
            "subtask",
            run_id="20261221abcd",
            task_name="家园每日",
            started_at="2026-12-21T03:00:00+08:00",
            duration_ms=42,
            status="failed",
            exit_code=EXIT_FAILED,
            error_code="task_returned_false",
            error_summary=(
                f"UID:{fake_uid} phone={fake_phone} path={_fake_win_path()} token=Bearer tok_secret_abc " + "x" * 1500
            ),
            summary={"note": f"mail {_fake_email()}", "run_id": "keep-me"},
            extra={
                "password": "should-redact",
                "run_id": f"UID:{fake_uid}",
                "fault_id": f"UID:{fake_uid} phone={fake_phone}",
            },
        )
        required = {
            "schema_version",
            "ts",
            "repo",
            "entry",
            "action",
            "record_type",
            "run_id",
            "log_locator",
            "started_at",
            "duration_ms",
            "status",
            "exit_code",
            "error_code",
            "error_summary",
            "summary",
        }
        self.assertTrue(required.issubset(record.keys()))
        self.assertEqual(record["schema_version"], RUN_LOG_SCHEMA_VERSION)
        self.assertEqual(record["repo"], REPO_NAME)
        self.assertTrue(record["ts"].endswith("+08:00"))
        self.assertEqual(record["duration_ms"], 42)
        self.assertEqual(record["error_code"], "TASK_RETURNED_FALSE")
        self.assertEqual(record["run_id"], "20261221abcd")
        self.assertIsNone(record["fault_id"])
        self.assertEqual(record["password"], "[REDACTED]")
        self.assertLessEqual(len(record["error_summary"]), 1203)

        written = append_daily_record(record)
        self.assertEqual(written, log_file.resolve())
        raw_content = log_file.read_text(encoding="utf-8")
        for leaked in (fake_uid, fake_phone, _fake_email(), "demo_win_user", "tok_secret_abc", "should-redact"):
            self.assertNotIn(leaked, raw_content)
        loaded = read_daily_records()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["task_name"], "家园每日")
        self.assertIn("UID:[REDACTED", loaded[0]["error_summary"])
        self.assertIn("logs/ok-script.log", json.dumps(loaded[0], ensure_ascii=False))

    def test_default_path_used_when_env_missing(self):
        os.environ.pop(ENV_RUNS_LOG, None)
        old_cwd = Path.cwd()
        try:
            os.chdir(self.tmp_path)
            self.assertEqual(resolve_run_log_path(), (self.tmp_path / "logs" / "okap_daily_runs.jsonl").resolve())
        finally:
            os.chdir(old_cwd)

    def test_rotation_and_invalid_lines(self):
        log_file = self.tmp_path / "rotate.jsonl"
        os.environ[ENV_RUNS_LOG] = str(log_file)
        first = build_daily_record(
            "subtask", run_id="r1", task_name="A", duration_ms=1, status="success", exit_code=EXIT_SUCCESS
        )
        second = build_daily_record(
            "subtask", run_id="r1", task_name="B", duration_ms=2, status="success", exit_code=EXIT_SUCCESS
        )
        self.assertIsNotNone(append_daily_record(first))
        self.assertIsNotNone(append_daily_record(second, max_bytes=10))
        rotated = log_file.with_name("rotate.jsonl.1")
        self.assertTrue(rotated.is_file())
        self.assertEqual(len(read_daily_records()), 1)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write("not json\n")
        self.assertEqual(len(read_daily_records()), 1)

    def test_write_failure_warns_stderr_and_returns_none(self):
        bad_target = self.tmp_path / "dir_as_log"
        bad_target.mkdir()
        record = build_daily_record(
            "subtask", run_id="r1", task_name="A", duration_ms=1, status="success", exit_code=EXIT_SUCCESS
        )
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            result = append_daily_record(record, log_path=bad_target)
        self.assertIsNone(result)
        stderr_text = captured.getvalue()
        self.assertIn("[ok-ap-plus]", stderr_text)
        self.assertIn("写入失败", stderr_text)
        if Path.home().name and len(Path.home().name) >= 4:
            self.assertNotIn(str(Path.home().name), stderr_text)

    def test_rotation_permission_error_falls_back_to_append(self):
        log_file = self.tmp_path / "fallback.jsonl"
        os.environ[ENV_RUNS_LOG] = str(log_file)
        record = build_daily_record(
            "subtask", run_id="r1", task_name="A", duration_ms=1, status="success", exit_code=EXIT_SUCCESS
        )
        with patch("src.plus.daily_run_log._rotate_if_needed", side_effect=PermissionError("locked")):
            written = append_daily_record(record, max_bytes=1)
        self.assertEqual(written, log_file.resolve())
        self.assertEqual(len(read_daily_records()), 1)

    def test_broken_or_missing_stderr_never_writes_stdout_or_raises(self):
        bad_target = self.tmp_path / "dir_as_log"
        bad_target.mkdir()
        record = build_daily_record(
            "subtask", run_id="r1", task_name="A", duration_ms=1, status="success", exit_code=EXIT_SUCCESS
        )

        class _BrokenStream:
            def write(self, _text):
                raise OSError("broken pipe")

            def flush(self):
                raise OSError("broken pipe")

        stdout = io.StringIO()
        fallback_stderr = io.StringIO()
        with (
            patch.object(sys, "stderr", _BrokenStream()),
            patch.object(sys, "__stderr__", fallback_stderr),
            contextlib.redirect_stdout(stdout),
        ):
            self.assertIsNone(append_daily_record(record, log_path=bad_target))
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("写入失败", fallback_stderr.getvalue())

        stdout2 = io.StringIO()
        with (
            patch.object(sys, "stderr", None),
            patch.object(sys, "__stderr__", None),
            contextlib.redirect_stdout(stdout2),
        ):
            self.assertIsNone(append_daily_record(record, log_path=bad_target))
        self.assertEqual(stdout2.getvalue(), "")


class _RunnerTask(SimpleNamespace):
    def __init__(self):
        super().__init__(
            name="一键日常",
            config=dict.fromkeys(KEYS, True),
            tr=str,
            log_info=Mock(),
            info_set=Mock(),
            ensure_main=Mock(),
            screenshot=Mock(),
            current_user="",
            current_account_id="",
            executor=SimpleNamespace(check_enabled=Mock()),
        )

    def loop(self, *args, **kwargs):
        # 上游 DailyQueue 依赖任务循环逐成员推进；单轮跑完即 return，生成器随之关闭。
        while True:
            yield None


class TestDailyRunnerLedger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.log_file = self.tmp_path / "okap_daily_runs.jsonl"
        self._old_env = {key: os.environ.get(key) for key in (ENV_RUNS_LOG, ENV_RUN_ID, "OK_SCRIPT_MCP_TOKEN")}
        os.environ[ENV_RUNS_LOG] = str(self.log_file)
        os.environ.pop(ENV_RUN_ID, None)
        os.environ.pop("OK_SCRIPT_MCP_TOKEN", None)
        self.task = _RunnerTask()
        self.actions = [Mock(return_value=None) for _ in KEYS]
        self.plan: list[tuple] = list(zip(KEYS, self.actions, strict=True))

    def tearDown(self):
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _records(self, record_type: str | None = None) -> list[dict]:
        records = read_daily_records(self.log_file)
        if record_type is None:
            return records
        return [item for item in records if item.get("record_type") == record_type]

    def test_success_skipped_records_round_and_run_summary(self):
        self.task.config[KEYS[2]] = False
        runner = DailyTaskRunner(self.task, self.plan)
        runner.run()

        self.assertEqual(runner.final_summary["status"], "完成")
        subtasks = {item["task_name"]: item for item in self._records("subtask")}
        self.assertEqual(set(subtasks), set(KEYS))
        for key in KEYS[:2]:
            self.assertEqual(subtasks[key]["status"], "success")
            self.assertEqual(subtasks[key]["exit_code"], EXIT_SUCCESS)
            self.assertGreaterEqual(subtasks[key]["duration_ms"], 0)
            self.assertTrue(subtasks[key]["started_at"].endswith("+08:00"))
        self.assertEqual(subtasks[KEYS[2]]["status"], "skipped")
        self.assertEqual(subtasks[KEYS[2]]["duration_ms"], 0)

        rounds = self._records("round")
        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["status"], "completed")
        self.assertEqual(rounds[0]["exit_code"], EXIT_SUCCESS)
        self.assertEqual(rounds[0]["counts"]["success"], 2)
        self.assertEqual(rounds[0]["counts"]["skipped"], 1)
        self.assertEqual(rounds[0]["counts"]["total"], 3)

        runs = self._records("run")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "完成")
        self.assertEqual(runs[0]["exit_code"], EXIT_SUCCESS)
        self.assertEqual(runs[0]["failed_task_count"], 0)
        run_ids = {item["run_id"] for item in self._records()}
        self.assertEqual(len(run_ids), 1)
        self.assertEqual(self._records()[0]["log_locator"], "logs/ok-script.log")

    def test_false_failure_record_and_execution_continues(self):
        self.actions[1].return_value = False
        runner = DailyTaskRunner(self.task, self.plan)
        runner.run()

        self.assertEqual(runner.final_summary["status"], "部分失败")
        self.assertEqual(runner.final_summary["per_round"][0]["failed"], [KEYS[1]])
        self.actions[2].assert_called_once()

        failures = self._records("failure")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["failed_task"], KEYS[1])
        self.assertEqual(failures[0]["error_code"], "TASK_RETURNED_FALSE")
        self.assertEqual(failures[0]["error_summary"], "任务返回 False")
        self.assertEqual(failures[0]["exit_code"], EXIT_FAILED)
        self.assertTrue(failures[0]["run_id"])
        self.assertTrue(failures[0]["log_locator"])
        failed_subtask = next(item for item in self._records("subtask") if item["task_name"] == KEYS[1])
        self.assertEqual(failed_subtask["status"], "failed")
        self.assertEqual(failed_subtask["exit_code"], EXIT_FAILED)
        self.assertEqual(failed_subtask["error_code"], "TASK_RETURNED_FALSE")
        round_record = self._records("round")[0]
        self.assertEqual(round_record["status"], "failed")
        self.assertEqual(round_record["error_code"], "TASK_FAILED")
        self.assertIn(KEYS[1], round_record["error_summary"])
        run_record = self._records("run")[0]
        self.assertEqual(run_record["exit_code"], EXIT_FAILED)
        self.assertEqual(run_record["failed_task_count"], 1)
        self.assertEqual(run_record["error_code"], "TASK_FAILED")
        self.assertEqual(run_record["error_summary"], "任务返回 False")

    def test_timeout_exception_records_failure_reraises_and_preserves_fail_closed(self):
        error = WaitFailedException("UI goto page_commission_daily_boss timed out after 30.0s")
        self.actions[1].side_effect = error
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(WaitFailedException) as caught:
            runner.run()
        self.assertIs(caught.exception, error)
        self.assertEqual(self.actions[2].call_count, 0)
        self.assertEqual(runner.final_summary["status"], "异常结束")
        self.assertIn("timed out", runner.final_summary["exception"])
        self.assertEqual(runner.final_summary["per_round"][0]["failed"], [KEYS[1]])

        failures = self._records("failure")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["failed_task"], KEYS[1])
        self.assertEqual(failures[0]["error_code"], "TASK_TIMEOUT")
        self.assertIn("timed out", failures[0]["error_summary"])
        failed_subtask = next(item for item in self._records("subtask") if item["task_name"] == KEYS[1])
        self.assertEqual(failed_subtask["status"], "failed")
        self.assertEqual(failed_subtask["error_code"], "TASK_TIMEOUT")
        round_record = self._records("round")[0]
        self.assertEqual(round_record["status"], "exception")
        self.assertEqual(round_record["exit_code"], EXIT_FAILED)
        self.assertEqual(round_record["error_code"], "TASK_TIMEOUT")
        run_record = self._records("run")[0]
        self.assertEqual(run_record["status"], "异常结束")
        self.assertEqual(run_record["exit_code"], EXIT_FAILED)
        self.assertEqual(run_record["error_code"], "TASK_TIMEOUT")
        self.assertEqual(run_record["failed_task_count"], 1)

    def test_control_signals_aborted_without_failure_record(self):
        for error, expected_code in (
            (TaskDisabledException(), "TASK_DISABLED"),
            (FinishedException(), "TASK_FINISHED"),
        ):
            with self.subTest(error=type(error).__name__):
                if self.log_file.exists():
                    self.log_file.unlink()
                self.actions[1].side_effect = error
                runner = DailyTaskRunner(self.task, self.plan)
                with self.assertRaises(type(error)):
                    runner.run()
                self.assertEqual(runner.final_summary["status"], "已中止")
                self.assertEqual(runner.final_summary["failure_details"], {})
                self.assertEqual(self._records("failure"), [])
                subtask = next(item for item in self._records("subtask") if item["task_name"] == KEYS[1])
                self.assertEqual(subtask["status"], "aborted")
                self.assertEqual(subtask["exit_code"], EXIT_ABORTED)
                self.assertEqual(subtask["error_code"], expected_code)
                self.assertEqual(self._records("round")[0]["status"], "aborted")
                self.assertEqual(self._records("round")[0]["exit_code"], EXIT_ABORTED)
                self.assertEqual(self._records("run")[0]["status"], "已中止")
                self.assertEqual(self._records("run")[0]["exit_code"], EXIT_ABORTED)
                self.actions[1].side_effect = None

    def test_predicate_exception_records_failure_without_changing_existing_state(self):
        error = ValueError("cannot read switch")
        self.plan[0] = (KEYS[0], self.actions[0], Mock(side_effect=error))
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(ValueError):
            runner.run()
        self.assertEqual(runner.final_summary["failure_details"], {})
        self.assertFalse(self.task_status_has_failure(runner, KEYS[0]))
        self.actions[0].assert_not_called()
        failures = self._records("failure")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["failed_task"], KEYS[0])
        self.assertEqual(failures[0]["error_code"], "VALUE_ERROR")
        self.assertEqual(failures[0]["stage"], "task_setup")

    def task_status_has_failure(self, runner, key):
        return key in runner.task_status["failed"]

    def test_sensitive_data_redacted_end_to_end(self):
        fake_uid = _fake_uid()
        fake_phone = _fake_phone()
        fake_email = _fake_email()
        win_path = _fake_win_path()
        secret_message = (
            f"UID:{fake_uid} phone={fake_phone} email={fake_email} path={win_path} "
            "Authorization: Bearer tok_live_987654321 user=demo_player_name token=secret_kv_123"
        )
        self.task.current_user = "demo_player_name"
        self.task.current_account_id = "acc_secret_account_id"
        self.actions[0].side_effect = RuntimeError(secret_message)
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(RuntimeError):
            runner.run()

        raw_content = self.log_file.read_text(encoding="utf-8")
        for leaked in (
            fake_uid,
            fake_phone,
            fake_email,
            "demo_win_user",
            "tok_live_987654321",
            "demo_player_name",
            "secret_kv_123",
            "acc_secret_account_id",
        ):
            self.assertNotIn(leaked, raw_content)
        failures = self._records("failure")
        self.assertTrue(failures)
        self.assertIn("UID:[REDACTED", failures[0]["error_summary"])
        self.assertIn("[REDACTED]", failures[0]["error_summary"])
        self.assertIn("[REDACTED_USER]", failures[0]["error_summary"])
        parsed_records = self._records()
        self.assertTrue(all(item["run_id"] for item in parsed_records))
        self.assertNotIn(str(self.tmp_path), raw_content)

    def test_write_failure_does_not_change_runner_result_or_exception(self):
        bad_target = self.tmp_path / "dir_as_log"
        bad_target.mkdir()
        self.log_file = bad_target
        os.environ[ENV_RUNS_LOG] = str(bad_target)

        captured = io.StringIO()
        runner = DailyTaskRunner(self.task, self.plan)
        with contextlib.redirect_stderr(captured):
            runner.run()
        self.assertEqual(runner.final_summary["status"], "完成")
        self.assertEqual(runner.final_summary["per_round"][0]["success"], list(KEYS))
        self.assertIn("写入失败", captured.getvalue())

        error = WaitFailedException("timeout")
        self.actions[0].side_effect = error
        runner2 = DailyTaskRunner(self.task, self.plan)
        captured2 = io.StringIO()
        with contextlib.redirect_stderr(captured2), self.assertRaises(WaitFailedException) as caught:
            runner2.run()
        self.assertIs(caught.exception, error)
        self.assertEqual(runner2.final_summary["status"], "异常结束")

    def test_mcp_run_id_log_locator_and_status_json_untouched(self):
        run_id = "db41fc8d276b40c4aac5a05c8f8a09e7"
        artifact_dir = self.tmp_path / "logs" / "mcp" / run_id
        artifact_dir.mkdir(parents=True)
        status_file = artifact_dir / "status.json"
        status_content = f'{{"run_id": "{run_id}", "state": "running"}}\n'
        status_file.write_text(status_content, encoding="utf-8")
        self.task.executor = SimpleNamespace(
            current_task=SimpleNamespace(artifact_directory=str(artifact_dir)),
            check_enabled=Mock(),
        )
        runner = DailyTaskRunner(self.task, self.plan)
        runner.run()

        self.assertEqual(status_file.read_text(encoding="utf-8"), status_content)
        records = self._records()
        self.assertTrue(records)
        for record in records:
            self.assertEqual(record["run_id"], run_id)
            self.assertEqual(record["run_id_source"], "mcp")
            self.assertEqual(record["log_locator"], f"logs/mcp/{run_id}/run.log")
        raw_content = self.log_file.read_text(encoding="utf-8")
        self.assertNotIn(str(self.tmp_path), raw_content)
        self.assertNotIn(Path.home().name, raw_content)

    def test_multi_account_uses_account_ref_without_raw_identity(self):
        def accounts(**_):
            self.task.current_account_id = "acc_raw_account_identifier"
            self.task.current_user = "raw_player_username"
            yield 0, 1

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = accounts
        runner = DailyTaskRunner(self.task, self.plan)
        runner.run()
        raw_content = self.log_file.read_text(encoding="utf-8")
        self.assertNotIn("acc_raw_account_identifier", raw_content)
        self.assertNotIn("raw_player_username", raw_content)
        records = self._records("subtask")
        self.assertTrue(records)
        self.assertTrue(all(str(item.get("account_ref", "")).startswith("acc_") for item in records))

    def test_run_log_path_argument_overrides_env(self):
        custom = self.tmp_path / "custom.jsonl"
        self.task.config[KEYS[1]] = False
        self.task.config[KEYS[2]] = False
        runner = DailyTaskRunner(self.task, self.plan, run_log_path=custom)
        runner.run()
        self.assertTrue(custom.is_file())
        self.assertFalse(self.log_file.exists())

    def test_multi_account_run_summary_redacts_prior_account_identity(self):
        runner_holder: dict[str, DailyTaskRunner] = {}

        def fail_with_account_identity():
            task = self.task
            runner_holder["runner"].set_task_failure(
                f"hatch failed for {task.current_user} ({task.current_account_id})"
            )
            return False

        calls = {"count": 0}

        def first_round_fails():
            calls["count"] += 1
            if calls["count"] == 1:
                return fail_with_account_identity()
            return None

        self.actions[0].side_effect = first_round_fails

        def accounts(**_):
            self.task.current_account_id = "acc_secret_001"
            self.task.current_user = "alice_real_login"
            yield 0, 2
            self.task.current_account_id = "acc_secret_002"
            self.task.current_user = "bob_real_login"
            yield 1, 2
            self.task.current_account_id = ""
            self.task.current_user = ""

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = accounts
        runner = DailyTaskRunner(self.task, self.plan)
        runner_holder["runner"] = runner
        runner.run()

        raw_content = self.log_file.read_text(encoding="utf-8")
        for leaked in ("alice_real_login", "acc_secret_001", "bob_real_login", "acc_secret_002"):
            self.assertNotIn(leaked, raw_content)
        run_record = self._records("run")[0]
        self.assertEqual(run_record["failed_task_count"], 1)
        self.assertIn("[REDACTED]", json.dumps(run_record, ensure_ascii=False))
        self.assertNotIn("hatch failed for alice", raw_content)

    def test_login_failure_and_config_secrets_redacted_before_account_scope(self):
        self.task.config["账号列表"] = "carol_login,carol_pass_123\n"
        os.environ["OK_SCRIPT_MCP_TOKEN"] = "mcp_secret_token_456"

        def accounts(**_):
            raise RuntimeError("login failed carol_login password=pw_kv_secret token=mcp_secret_token_456")
            yield 0, 1

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = accounts
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(RuntimeError):
            runner.run()
        raw_content = self.log_file.read_text(encoding="utf-8")
        for leaked in ("carol_login", "carol_pass_123", "mcp_secret_token_456", "pw_kv_secret"):
            self.assertNotIn(leaked, raw_content)
        failures = self._records("failure")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["error_code"], "RUNTIME_ERROR")
        self.assertEqual(failures[0]["failed_task"], "runner")

    def test_manual_failure_message_preserved_in_failed_subtask_record(self):
        runner_holder: dict[str, DailyTaskRunner] = {}

        def action():
            runner_holder["runner"].set_task_failure("HatchClaimFailed: 孵化领取失败", screenshot_taken=True)
            return False

        self.actions[0].side_effect = action
        runner = DailyTaskRunner(self.task, self.plan)
        runner_holder["runner"] = runner
        runner.run()
        failure = self._records("failure")[0]
        self.assertEqual(failure["error_code"], "TASK_FAILURE")
        self.assertEqual(failure["error_summary"], "HatchClaimFailed: 孵化领取失败")
        subtask = next(item for item in self._records("subtask") if item["task_name"] == KEYS[0])
        self.assertEqual(subtask["status"], "failed")
        self.assertEqual(subtask["error_code"], "TASK_FAILURE")
        self.assertEqual(subtask["error_summary"], "HatchClaimFailed: 孵化领取失败")

    def test_queue_yield_after_failure_records_partial_run_and_round(self):
        class _QueueContext:
            def __init__(self):
                self.checkpoint: dict = {}
                self.result = object()

            def boundary(self, checkpoint, final=False):
                self.checkpoint = checkpoint
                return True

        ctx = _QueueContext()
        vars(self.task)["queue_context"] = ctx
        self.actions[0].return_value = False
        runner = DailyTaskRunner(self.task, self.plan)
        runner.run()

        self.assertEqual(runner.final_summary["status"], "运行中")
        round_record = self._records("round")[0]
        self.assertEqual(round_record["status"], "failed")
        self.assertEqual(round_record["exit_code"], EXIT_FAILED)
        self.assertEqual(round_record["error_code"], "TASK_FAILED")
        run_record = self._records("run")[0]
        self.assertEqual(run_record["status"], "部分失败")
        self.assertEqual(run_record["exit_code"], EXIT_FAILED)
        self.assertEqual(run_record["failed_task_count"], 1)
        self.assertEqual(run_record["failed_tasks"], [KEYS[0]])
        self.assertEqual(run_record["error_code"], "TASK_FAILED")

    def test_keyboard_interrupt_keeps_original_propagation_but_records_exception(self):
        self.actions[0].side_effect = KeyboardInterrupt("user stop")
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(KeyboardInterrupt):
            runner.run()
        self.assertEqual(runner.final_summary["status"], "运行中")
        failure = self._records("failure")[0]
        self.assertEqual(failure["failed_task"], KEYS[0])
        self.assertEqual(failure["error_code"], "KEYBOARD_INTERRUPT")
        run_record = self._records("run")[0]
        self.assertEqual(run_record["status"], "异常结束")
        self.assertEqual(run_record["exit_code"], EXIT_FAILED)
        self.assertEqual(run_record["error_code"], "KEYBOARD_INTERRUPT")

    def test_home_daily_prepare_production_job_settles_with_submission_timing(self):
        import time as time_module

        from src.tasks.home_production import ProductionJob
        from src.tasks.onetime.home_daily_task import HomeDailyTask
        from src.account.store import account_key

        home = HomeDailyTask(Mock(pause_start=None), Mock(tr=str))
        home.config = dict(home.default_config)
        home.config["家园订单"] = True
        terminal = Mock()
        terminal.account = account_key(self.task.current_account_id)
        snapshot = {"revision": 1, "requests": [], "batches": [], "stock": {}}
        board = Mock()
        board.scan.return_value = Mock(orders=[])
        module = "src.tasks.onetime.home_daily_task."

        def slow_production_done(*_args, **_kwargs):
            time_module.sleep(0.2)
            return "done", None

        with (
            patch(module + "claim_home"),
            patch(module + "task_terminal", return_value=terminal),
            patch(module + "OrderBoard", return_value=board),
            patch(module + "update_inventory", return_value=snapshot),
            patch(module + "select_orders", return_value=None),
            patch(module + "process_sales"),
            patch.object(ProductionJob, "advance", side_effect=slow_production_done),
        ):
            runner = DailyTaskRunner(self.task, [("家园每日", home.prepare)])
            runner.run()

        self.assertTrue(runner.final_summary["status"] == "完成")
        self.assertEqual(runner.final_summary["per_round"][0]["success"], ["家园每日"])
        self.assertEqual(runner._pending_attempts, {})
        subtask = self._records("subtask")[0]
        self.assertEqual(subtask["task_name"], "家园每日")
        self.assertEqual(subtask["status"], "success")
        self.assertEqual(subtask["exit_code"], EXIT_SUCCESS)
        # 延迟结清必须使用提交 ProductionJob 时刻的计时，不包含 DailyQueue 等待制作的 0.2s。
        self.assertLess(subtask["duration_ms"], 100)

    def test_pre_round_switch_failure_does_not_inherit_previous_round_index(self):
        def accounts(**_):
            self.task.current_account_id = "acc_first"
            self.task.current_user = "first_user"
            yield 0, 2
            self.task.current_account_id = ""
            self.task.current_user = ""
            raise RuntimeError("switch failed")

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = accounts
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(RuntimeError):
            runner.run()
        self.assertEqual(len(self._records("round")), 1)
        failure = self._records("failure")[0]
        self.assertNotIn("round", failure)
        self.assertEqual(failure["failed_task"], "runner")
        self.assertEqual(failure["error_code"], "RUNTIME_ERROR")


class TestErrorCodeMapping(unittest.TestCase):
    def test_classify_exception_code(self):
        self.assertEqual(classify_exception_code(WaitFailedException()), "TASK_TIMEOUT")
        self.assertEqual(classify_exception_code(TimeoutError()), "TASK_TIMEOUT")
        self.assertEqual(classify_exception_code(TaskDisabledException()), "TASK_DISABLED")
        self.assertEqual(classify_exception_code(FinishedException()), "TASK_FINISHED")

        class CustomNetworkError(Exception):
            pass

        self.assertEqual(classify_exception_code(CustomNetworkError()), "CUSTOM_NETWORK_ERROR")


if __name__ == "__main__":
    unittest.main()
