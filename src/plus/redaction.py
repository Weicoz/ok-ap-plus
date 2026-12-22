"""ok-ap-plus 统一脱敏真源（纯 Python 标准库，0 第三方依赖）。

规则与 ap-ops-engine ``rules/redaction.py`` 对齐，覆盖：
- 游戏账号 UID（含 OCR 误读变体）、中国大陆手机号（带数值/时间戳键防误伤）、邮箱；
- 宿主机个人路径（Windows ``C:\\Users\\<user>`` 与 POSIX ``/Users/<user>``/``/home/<user>``）；
- PEM 私钥、JWT、Bearer/Basic/Token、API Key、Cookie、KV 凭据、URL 内嵌凭据；
- 非回环 IPv4/IPv6 与私网地址（保留回环 ``127.0.0.1``/``0.0.0.0``/``::1``/``::`` 与版本号）。
"""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Iterable, Sequence
from typing import Any

# UID 水印与明文 UID（兼容 OCR 误读 I->l/1/| 以及中文标签）
_UID_INLINE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:U\.?[I1l|]\.?D|账号(?:ID)?|玩家ID)[ \t]*[:：#=\-_]?[ \t]*\d(?:[ \-]\d|\d){4,14}(?!\d)"
)
_UID_PREFIX_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])U\.?[I1l|]\.?D[ \t]*[:：#=\-][ \t]*(?![ \t]*\[REDACTED)[A-Za-z0-9_\-]{4,}"
)
# 独立裸长数字 UID（仅用于 OCR/自由文本 PII 专用模式，避免误伤常规日期/路径/分支名）
_STANDALONE_UID_RE = re.compile(r"(?<!\d)\d{8,14}(?!\d)")

# 中国大陆手机号（含可选 +86 与空格/连字符分隔，排除更长数字串内嵌与常见数值/时间戳键误伤）
_CN_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[ \-]?|)(1[3-9]\d)[ \-]?(\d{4})[ \-]?(\d{4})(?!\d)")
_NON_PHONE_KEY_PREFIX_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_])(?:damage|dmg|ts|timestamp|time|duration|duration_ms|elapsed|elapsed_ms|"
    r"latency|ms|score|hp|atk|def|exp|count|size|bytes|pid|hwnd|seq|offset|port|version|ver|"
    r"run_id|recovery_run_id|seed|frame)[ \t]*[:=][ \t]*[\"']?$"
)

# 邮箱账号
_EMAIL_RE = re.compile(r"(?i)(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# 宿主机个人路径（仅脱敏用户名段，保留后续相对项目路径；兼容空格、连字符、非 ASCII 与中文标点边界）
_PATH_TERM_CHARS = r"\\/\s'\"<>|(),\]}:;=，。；：、！？（）【】《》"
_PATH_SEG_NO_SPACE = rf"[^{_PATH_TERM_CHARS}]+"
_PATH_PLACEHOLDER_EXCL = rf"(?!(?:<|\[REDACTED_USER\]|(?:user|example|placeholder)(?=[{_PATH_TERM_CHARS}]|$)))"
_WIN_USER_PATH_RE = re.compile(
    rf"([A-Za-z]:[\\/]+Users[\\/]+){_PATH_PLACEHOLDER_EXCL}"
    rf"((?:{_PATH_SEG_NO_SPACE}(?: {_PATH_SEG_NO_SPACE}){{1,2}}(?=[\\/]))|{_PATH_SEG_NO_SPACE})"
    rf"(?=[{_PATH_TERM_CHARS}]|$)",
    re.IGNORECASE,
)
_POSIX_USER_PATH_RE = re.compile(
    rf"((?<![A-Za-z0-9_])/(?:mnt/[a-z]/)?(?:Users|home)/){_PATH_PLACEHOLDER_EXCL}"
    rf"((?:{_PATH_SEG_NO_SPACE}(?: {_PATH_SEG_NO_SPACE}){{1,2}}(?=/))|{_PATH_SEG_NO_SPACE})"
    rf"(?=[{_PATH_TERM_CHARS}]|$)"
)

# PEM 私钥常量分段拼接（避免触发静态扫描误报；配合 O(n) 线性扫描消除 ReDoS 与未闭合泄露）
_PEM_BEGIN = "-----" + "BEGIN "
_PEM_END = "-----" + "END "
_PEM_TAIL = "PRIVATE " + "KEY" + "-----"
_PEM_LABEL_CHARS: frozenset[str] = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ")
_PEM_MAX_LABEL_LEN: int = 40

# URL 内嵌凭据（贪婪匹配至最后 @，支持密码中含 @ 且不跨越 / 空白 ? #）
_URL_USERINFO_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)(?!\[REDACTED\]@)([^/\s?#]+)@")

# Cookie / Set-Cookie 整值脱敏（禁跨行，覆盖多值 Cookie 如 session=a; csrf=b）
_COOKIE_HEADER_RE = re.compile(
    r"(?i)(\b(?:set[-_])?cookie[ \t]*[\"']?[ \t]*[:=：][ \t]*)"
    r"(?![ \t]*[\"']?(?:\[REDACTED|<REDACTED))"
    r"(\"(?:\\.|[^\"\\\r\n])+\"|'(?:\\.|[^'\\\r\n])+'|[^\s\}][^\r\n\}]*)"
)

# Authorization / Bearer / Basic / Token 凭据（支持可选引号）
_AUTH_HEADER_SCHEME_RE = re.compile(
    r"(?i)((?<![A-Za-z0-9_])[\"']?(?:authorization|auth[-_]?header|token|tokens|access[-_]?token|"
    r"refresh[-_]?token|bearer[-_]?token|auth[-_]?token|password|passwords|passwd|pwd|secret|secrets|"
    r"api[-_]?key|credential)[\"']?[ \t]*[:=：][ \t]*[\"']?(?:Bearer|Basic|Token)[ \t]+)"
    r"(?![ \t]*[\"']?\[REDACTED)"
    r"(?:([\"'])([^\r\n\"']{4,})\2|([^\s\"',;}\]\r\n]{4,}))"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(Bearer[ \t]+)(?![ \t]*[\"']?\[REDACTED)"
    r"(?:([\"'])([^\r\n\"']{4,})\2|([^\s\"',;}\]\r\n]{4,}))"
)
_STANDALONE_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b((?:Basic|Token)[ \t]+)(?![ \t]*[\"']?\[REDACTED)"
    r"(?:([\"'])([^\r\n\"']{4,})\2|([A-Za-z0-9._~+/=-]{6,}))"
)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_API_SECRET_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|"
    r"sk-[A-Za-z0-9_-]{8,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AIza[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{12,})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)([\"']?(?:(?:[a-z0-9_-]*[-_])?(?:api[-_]?key|access[-_]?key|private[-_]?key|client[-_]?secret|"
    r"access[-_]?token|refresh[-_]?token|bearer[-_]?token|auth[-_]?token|tokens?|secrets?|"
    r"passwords?|passwd|pwd|authorization|auth[-_]?header|auth|credential|session[-_]?id|"
    r"account[-_]?id|account[-_]?user|account[-_]?name|account[-_]?list|account|username|user[-_]?id|"
    r"user|phone|mobile|email|cookies?|uid|玩家id)|"
    r"用户名|密码|账号列表|账号|手机号|密钥|令牌|邮箱)[\"']?[ \t]*[:=：][ \t]*)"
    r"(?![ \t]*(?:(?:Bearer|Basic|Token)\b|[\"']?(?:\[REDACTED|<REDACTED)))"
    r"(\"(?:\\.|[^\"\\\r\n])+\"|'(?:\\.|[^'\\\r\n])+'|[^\s&,;\}\]\r\n]+)"
)

# IPv6（含 IPv4-mapped IPv6）与 IPv4（兼容句末标点与端口）
_BRACKET_IPV6_RE = re.compile(r"\[([0-9a-fA-F:]+(?:\d{1,3}(?:\.\d{1,3}){3})?(?:%[A-Za-z0-9._-]+)?)\](?::\d{1,5})?")
_IPV4_MAPPED_IPV6_RE = re.compile(
    r"(?<![A-Za-z0-9:])([0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){1,6}:\d{1,3}(?:\.\d{1,3}){3}"
    r"(?:%[A-Za-z0-9._-]+)?)(?::\d{1,5})?(?!(?:\d|\.\d))"
)
_BARE_IPV6_RE = re.compile(
    r"(?<![A-Za-z0-9:])([0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7}(?:%[A-Za-z0-9._-]+)?)(?![A-Za-z0-9:.])"
)
_IPV4_RE = re.compile(r"(?<![A-Za-z0-9._-])(\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?(?!(?:\d|\.\d))")

_SENSITIVE_KEY_EXACT: frozenset[str] = frozenset(
    {
        "uid",
        "user_id",
        "account_id",
        "account_user",
        "account_name",
        "username",
        "user",
        "phone",
        "mobile",
        "email",
        "token",
        "bearer",
        "bearer_token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "cookie",
        "set_cookie",
        "api_key",
        "apikey",
        "authorization",
        "auth_header",
        "access_key",
        "private_key",
        "credential",
        "credentials",
        "session_id",
        "session",
        "auth",
        "pwd",
        "cookies",
        "tokens",
        "secrets",
        "passwords",
        "accounts",
        "account",
        "account_list",
        "用户名",
        "密码",
        "账号列表",
        "账号",
        "手机号",
        "密钥",
        "令牌",
        "邮箱",
    }
)
_SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "uid",
        "token",
        "tokens",
        "bearer",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "pwd",
        "auth",
        "cookie",
        "cookies",
        "apikey",
        "authorization",
        "credential",
        "credentials",
        "sessionid",
        "phone",
        "mobile",
        "email",
    }
)
_SENSITIVE_ZH_SUBSTRINGS: tuple[str, ...] = (
    "用户名",
    "密码",
    "账号列表",
    "账号",
    "手机号",
    "密钥",
    "令牌",
    "邮箱",
)
_ENDPOINT_KEY_NAMES: frozenset[str] = frozenset({"local_ai_url", "gateway_url", "base_url", "endpoint"})
_SAFE_FLAG_KEYS: frozenset[str] = frozenset(
    {
        "uid_redacted",
        "credentials_redacted",
        "has_plaintext_credentials",
        "run_id",
        "recovery_run_id",
        "fault_id",
    }
)
DEFAULT_PRESERVE_KEYS: frozenset[str] = frozenset({"run_id", "recovery_run_id", "fault_id"})

_SENSITIVE_CLI_FLAG_RE = re.compile(
    r"(?i)^--?(?:[a-z0-9_-]+[-_])?(?:token|bearer|api[-_]?key|access[-_]?key|private[-_]?key|"
    r"client[-_]?secret|secret|password|passwd|auth(?:orization)?|cookie)"
    r"(?:[-_](?:key|token|val|value|str|file|header|id))?$"
)
_ACRONYM_BOUNDARY_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def _find_pem_marker(s: str, start: int, prefix: str) -> tuple[int, int] | None:
    """线性查找 ``-----BEGIN/END [A-Z0-9 ]*PRIVATE KEY-----`` 标记，零回溯 O(n)。"""
    search = start
    prefix_len = len(prefix)
    tail_len = len(_PEM_TAIL)
    while True:
        pos = s.find(prefix, search)
        if pos < 0:
            return None
        label_start = pos + prefix_len
        window_end = label_start + _PEM_MAX_LABEL_LEN + tail_len
        tail_pos = s.find(_PEM_TAIL, label_start, window_end)
        if tail_pos >= 0:
            label = s[label_start:tail_pos]
            if all(ch in _PEM_LABEL_CHARS for ch in label):
                return (pos, tail_pos + tail_len)
        search = label_start


def _has_pem_private_key(s: str) -> bool:
    return _find_pem_marker(s, 0, _PEM_BEGIN) is not None


def _redact_pem_blocks(s: str) -> str:
    """单遍 O(n) 扫描 PEM 私钥块；遇未闭合 BEGIN 直接脱敏至文末，杜绝正文泄露与 ReDoS。"""
    if _PEM_BEGIN not in s:
        return s
    parts: list[str] = []
    cursor = 0
    while True:
        begin_hit = _find_pem_marker(s, cursor, _PEM_BEGIN)
        if begin_hit is None:
            parts.append(s[cursor:])
            break
        b_start, b_end = begin_hit
        parts.append(s[cursor:b_start])
        parts.append("[REDACTED_PRIVATE_KEY]")
        end_hit = _find_pem_marker(s, b_end, _PEM_END)
        if end_hit is None:
            cursor = len(s)
            break
        cursor = end_hit[1]
    return "".join(parts)


def is_sensitive_key(key: str) -> bool:
    """判断字典键名是否属于 UID、账号或凭据敏感字段（兼容 snake/kebab/camelCase 与中文键）。"""
    raw = str(key or "").strip()
    low = raw.lower()
    if not low or low in _SAFE_FLAG_KEYS:
        return False
    if low in _SENSITIVE_KEY_EXACT:
        return True
    if any(zh in raw for zh in _SENSITIVE_ZH_SUBSTRINGS):
        return True
    norm = _ACRONYM_BOUNDARY_RE.sub(r"\1_\2", raw)
    norm = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", norm).replace("-", "_").lower()
    if norm in _SENSITIVE_KEY_EXACT:
        return True
    parts = [p for p in norm.split("_") if p]
    if any(p in _SENSITIVE_KEY_TOKENS for p in parts):
        return True
    joined = "".join(parts)
    return any(
        tok in norm
        for tok in (
            "api_key",
            "session_id",
            "access_token",
            "auth_token",
            "auth_header",
            "access_key",
            "private_key",
            "client_secret",
            "set_cookie",
        )
    ) or (
        "apikey" in joined
        or "accesstoken" in joined
        or "authtoken" in joined
        or "privatekey" in joined
        or "accesskey" in joined
        or "clientsecret" in joined
        or "accountid" in joined
        or "accountuser" in joined
        or "accountname" in joined
        or "accountlist" in joined
    )


def _is_sensitive_ipv4(addr: ipaddress.IPv4Address) -> bool:
    if str(addr) in ("127.0.0.1", "0.0.0.0"):
        return False
    return bool(addr.is_private or addr.is_link_local or not addr.is_global)


def _redact_ipv4(match: re.Match[str]) -> str:
    ip = match.group(1)
    if ip in ("127.0.0.1", "0.0.0.0"):
        return match.group(0)
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return match.group(0)
    if _is_sensitive_ipv4(addr):
        return "[REDACTED_IP]"
    return match.group(0)


def _is_non_loopback_ipv6(raw_addr: str) -> bool:
    addr = raw_addr.split("%", 1)[0]
    if ":" not in addr:
        return False
    try:
        parsed = ipaddress.IPv6Address(addr)
    except ValueError:
        return False
    if parsed.ipv4_mapped is not None:
        return _is_sensitive_ipv4(parsed.ipv4_mapped)
    return not (parsed.is_loopback or parsed.is_unspecified)


def _redact_ipv6_match(match: re.Match[str]) -> str:
    return "[REDACTED_IP]" if _is_non_loopback_ipv6(match.group(1)) else match.group(0)


def _is_non_phone_context(raw: str, match_start: int) -> bool:
    prefix = raw[max(0, match_start - 32) : match_start]
    return bool(_NON_PHONE_KEY_PREFIX_RE.search(prefix))


def _redact_cn_phone(raw: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        if _is_non_phone_context(raw, match.start()):
            return match.group(0)
        return "[REDACTED_PHONE]"

    return _CN_PHONE_RE.sub(_sub, raw)


def _is_likely_auth_credential(val: str) -> bool:
    if not val.isalpha():
        return True
    return len(val) >= 8 and any(c.isupper() for c in val[1:]) and any(c.islower() for c in val)


def _sub_quoted_or_plain_auth(match: re.Match[str]) -> str:
    prefix = match.group(1)
    quote = match.group(2)
    if quote:
        return f"{prefix}{quote}[REDACTED]{quote}"
    return f"{prefix}[REDACTED]"


def _sub_standalone_auth(match: re.Match[str]) -> str:
    prefix = match.group(1)
    quote = match.group(2)
    if quote:
        return f"{prefix}{quote}[REDACTED]{quote}"
    val = match.group(4) or ""
    if _is_likely_auth_credential(val):
        return f"{prefix}[REDACTED]"
    return match.group(0)


def _sub_kv_value(match: re.Match[str]) -> str:
    val = match.group(2)
    if val.startswith('"'):
        return f'{match.group(1)}"[REDACTED]"'
    if val.startswith("'"):
        return f"{match.group(1)}'[REDACTED]'"
    return f"{match.group(1)}[REDACTED]"


def contains_plaintext_uid(text: str) -> bool:
    """检测文本中是否残留明文 UID 标识。"""
    raw = str(text or "")
    return bool(_UID_INLINE_RE.search(raw) or _UID_PREFIX_RE.search(raw))


def contains_cn_phone(text: str) -> bool:
    """检测文本中是否残留中国大陆手机号（排除 damage=/ts= 等数值/时间戳键）。"""
    raw = str(text or "")
    return any(not _is_non_phone_context(raw, m.start()) for m in _CN_PHONE_RE.finditer(raw))


def _contains_standalone_auth_leak(raw: str) -> bool:
    for m in _STANDALONE_AUTH_SCHEME_RE.finditer(raw):
        if m.group(2) or _is_likely_auth_credential(m.group(4) or ""):
            return True
    return False


def _contains_non_loopback_ip(raw: str) -> bool:
    for m in _BRACKET_IPV6_RE.finditer(raw):
        if _is_non_loopback_ipv6(m.group(1)):
            return True
    for m in _IPV4_MAPPED_IPV6_RE.finditer(raw):
        if _is_non_loopback_ipv6(m.group(1)):
            return True
    for m in _BARE_IPV6_RE.finditer(raw):
        if _is_non_loopback_ipv6(m.group(1)):
            return True
    return any(_redact_ipv4(m) == "[REDACTED_IP]" for m in _IPV4_RE.finditer(raw))


def contains_sensitive_leak(text: str) -> bool:
    """检测文本是否包含未脱敏 UID、手机号、邮箱、私钥/Token/Cookie、私网 IP 或宿主机个人路径。"""
    raw = str(text or "")
    if not raw:
        return False
    return bool(
        _has_pem_private_key(raw)
        or contains_plaintext_uid(raw)
        or contains_cn_phone(raw)
        or _EMAIL_RE.search(raw)
        or _WIN_USER_PATH_RE.search(raw)
        or _POSIX_USER_PATH_RE.search(raw)
        or _COOKIE_HEADER_RE.search(raw)
        or _AUTH_HEADER_SCHEME_RE.search(raw)
        or _BEARER_TOKEN_RE.search(raw)
        or _contains_standalone_auth_leak(raw)
        or _JWT_RE.search(raw)
        or _API_SECRET_RE.search(raw)
        or _KV_SECRET_RE.search(raw)
        or _URL_USERINFO_RE.search(raw)
        or _contains_non_loopback_ip(raw)
    )


def _normalize_secrets(runtime_secrets: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {str(secret).strip() for secret in runtime_secrets if isinstance(secret, str) and len(secret.strip()) >= 4},
            key=len,
            reverse=True,
        )
    )


def sanitize_text(
    text: Any,
    *,
    runtime_secrets: Iterable[str] = (),
    redact_ips: bool = True,
) -> str:
    """对单条字符串执行 UID、手机号、邮箱、凭据、Cookie、宿主机路径与非回环 IP 脱敏。"""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    for tok in _normalize_secrets(runtime_secrets):
        if tok in s:
            s = s.replace(tok, "[REDACTED]")
    s = _redact_pem_blocks(s)
    s = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", s)
    s = _COOKIE_HEADER_RE.sub(_sub_kv_value, s)
    s = _AUTH_HEADER_SCHEME_RE.sub(_sub_quoted_or_plain_auth, s)
    s = _BEARER_TOKEN_RE.sub(_sub_quoted_or_plain_auth, s)
    s = _STANDALONE_AUTH_SCHEME_RE.sub(_sub_standalone_auth, s)
    s = _JWT_RE.sub("[REDACTED_JWT]", s)
    s = _API_SECRET_RE.sub("[REDACTED_SECRET]", s)
    s = _KV_SECRET_RE.sub(_sub_kv_value, s)
    s = _UID_INLINE_RE.sub("UID:[REDACTED_UID]", s)
    s = _UID_PREFIX_RE.sub("UID:[REDACTED_UID]", s)
    s = _redact_cn_phone(s)
    s = _EMAIL_RE.sub("[REDACTED_EMAIL]", s)
    s = _WIN_USER_PATH_RE.sub(r"\1[REDACTED_USER]", s)
    s = _POSIX_USER_PATH_RE.sub(r"\1[REDACTED_USER]", s)
    if redact_ips:
        s = _BRACKET_IPV6_RE.sub(_redact_ipv6_match, s)
        s = _IPV4_MAPPED_IPV6_RE.sub(_redact_ipv6_match, s)
        s = _BARE_IPV6_RE.sub(_redact_ipv6_match, s)
        s = _IPV4_RE.sub(_redact_ipv4, s)
    return s


def sanitize_command(cmd: Sequence[str] | None, *, runtime_secrets: Iterable[str] = ()) -> list[str] | None:
    """脱敏命令参数数组中的凭据旗标与敏感值。"""
    if cmd is None:
        return None
    secrets = _normalize_secrets(runtime_secrets)
    items = [str(part) for part in cmd]
    out: list[str] = []
    idx = 0
    while idx < len(items):
        part = items[idx]
        if "=" in part:
            flag, _val = part.split("=", 1)
            if _SENSITIVE_CLI_FLAG_RE.match(flag):
                out.append(f"{flag}=[REDACTED]")
                idx += 1
                continue
        if _SENSITIVE_CLI_FLAG_RE.match(part):
            out.append(part)
            if idx + 1 < len(items) and not items[idx + 1].startswith("-"):
                out.append("[REDACTED]")
                idx += 2
                continue
        else:
            out.append(sanitize_text(part, runtime_secrets=secrets))
        idx += 1
    return out


def sanitize_payload(
    obj: Any,
    *,
    runtime_secrets: Iterable[str] = (),
    redact_ips: bool = True,
    redact_endpoints: bool = False,
    preserve_keys: frozenset[str] = DEFAULT_PRESERVE_KEYS,
    _key_name: str | None = None,
    _depth: int = 0,
) -> Any:
    """递归脱敏任意 JSON 兼容结构。"""
    secrets = _normalize_secrets(runtime_secrets) if _depth == 0 else tuple(runtime_secrets)
    if _depth >= 12:
        return sanitize_text(str(obj), runtime_secrets=secrets, redact_ips=redact_ips)[:200]
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, str):
        return sanitize_text(obj, runtime_secrets=secrets, redact_ips=redact_ips)
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = sanitize_text(str(k), runtime_secrets=secrets, redact_ips=redact_ips)
            key_low = key_str.strip().lower()
            if key_low in preserve_keys:
                cleaned[key_str] = sanitize_payload(
                    v,
                    runtime_secrets=secrets,
                    redact_ips=redact_ips,
                    redact_endpoints=redact_endpoints,
                    preserve_keys=frozenset(),
                    _depth=_depth + 1,
                )
                continue
            if redact_endpoints and key_low in _ENDPOINT_KEY_NAMES:
                cleaned[key_str] = "[REDACTED_ENDPOINT]"
                continue
            if is_sensitive_key(key_str):
                if isinstance(v, (dict, list, tuple, set, frozenset)):
                    cleaned[key_str] = "[REDACTED]" if v else ("[]" if isinstance(v, (list, tuple)) else "{}")
                else:
                    cleaned[key_str] = "" if (v is None or v == "") else "[REDACTED]"
                continue
            cleaned[key_str] = sanitize_payload(
                v,
                runtime_secrets=secrets,
                redact_ips=redact_ips,
                redact_endpoints=redact_endpoints,
                preserve_keys=preserve_keys,
                _key_name=key_low,
                _depth=_depth + 1,
            )
        return cleaned
    if isinstance(obj, (list, tuple)):
        if _key_name in {"command", "cmdline"} and all(isinstance(x, str) for x in obj):
            return sanitize_command(obj, runtime_secrets=secrets)
        return [
            sanitize_payload(
                item,
                runtime_secrets=secrets,
                redact_ips=redact_ips,
                redact_endpoints=redact_endpoints,
                preserve_keys=preserve_keys,
                _depth=_depth + 1,
            )
            for item in obj
        ]
    if isinstance(obj, (set, frozenset)):
        items = [
            sanitize_payload(
                item,
                runtime_secrets=secrets,
                redact_ips=redact_ips,
                redact_endpoints=redact_endpoints,
                preserve_keys=preserve_keys,
                _depth=_depth + 1,
            )
            for item in obj
        ]
        return sorted(items, key=lambda x: str(x))
    return sanitize_text(str(obj), runtime_secrets=secrets, redact_ips=redact_ips)


def redact_pii_text(text: str, *, runtime_secrets: Iterable[str] = ()) -> str:
    """脱敏 OCR 或自由文本中的账号 UID（含裸长数字）、邮箱、手机号、宿主机路径与凭据。"""
    out = sanitize_text(text, runtime_secrets=runtime_secrets, redact_ips=False)
    return _STANDALONE_UID_RE.sub("[REDACTED_UID]", out)


def redact_pii_recursive(obj: Any, *, runtime_secrets: Iterable[str] = ()) -> Any:
    """递归脱敏对象中的账号 UID/邮箱/手机与凭据，同时保留 MCP run_id 与 recovery_run_id。"""
    secrets = _normalize_secrets(runtime_secrets)

    def _walk(val: Any, *, preserve: bool = False) -> Any:
        if isinstance(val, str):
            if preserve:
                return sanitize_text(val, runtime_secrets=secrets, redact_ips=False)
            return redact_pii_text(val, runtime_secrets=secrets)
        if isinstance(val, dict):
            cleaned: dict[str, Any] = {}
            for key, item in val.items():
                key_str = str(key)
                if is_sensitive_key(key_str):
                    if isinstance(item, (dict, list, tuple, set, frozenset)):
                        cleaned[key] = "[REDACTED]" if item else ("[]" if isinstance(item, (list, tuple)) else "{}")
                    else:
                        cleaned[key] = "" if (item is None or item == "") else "[REDACTED]"
                    continue
                cleaned[key] = _walk(item, preserve=key_str.strip().lower() in DEFAULT_PRESERVE_KEYS)
            return cleaned
        if isinstance(val, (list, tuple)):
            return [_walk(x) for x in val]
        return val

    return _walk(obj)


def redact_secrets(
    obj: Any,
    secrets: Iterable[str] = (),
    *,
    redact_ips: bool = False,
) -> Any:
    """递归脱敏 MCP Bearer Token、敏感凭据及（可选）非回环 IPv4/IPv6/私有端点。"""
    return sanitize_payload(
        obj,
        runtime_secrets=secrets,
        redact_ips=redact_ips,
        redact_endpoints=redact_ips,
    )


__all__ = [
    "DEFAULT_PRESERVE_KEYS",
    "contains_cn_phone",
    "contains_plaintext_uid",
    "contains_sensitive_leak",
    "is_sensitive_key",
    "redact_pii_recursive",
    "redact_pii_text",
    "redact_secrets",
    "sanitize_command",
    "sanitize_payload",
    "sanitize_text",
]
