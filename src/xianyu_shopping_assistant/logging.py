from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final, cast

from xianyu_shopping_assistant.config import RuntimePaths

REDACTED_TEXT: Final = "【敏感字段已脱敏】"
MAX_LOG_TEXT_LENGTH: Final = 2000
_CHINESE_CHARACTER = re.compile(r"[\u3400-\u9fff]")
_SENSITIVE_FIELD_NAMES: Final = (
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "password",
    "passwd",
    "secret",
    "api_key",
    "api-key",
    "apikey",
    "session",
    "x5sec",
    "sgcookie",
    "cookie2",
    "_m_h5_tk",
    "storage_state",
    "response",
    "response_body",
    "raw_response",
    "body",
    "html",
)
_SENSITIVE_NORMALIZED_NAMES: Final = tuple(re.sub(r"[^a-z0-9]", "", name) for name in _SENSITIVE_FIELD_NAMES)
_SENSITIVE_PATTERN = "|".join(re.escape(name) for name in sorted(_SENSITIVE_FIELD_NAMES, key=len, reverse=True))
_HEADER_PATTERN = re.compile(r"(?i)[\"']?(?:cookie|set-cookie|authorization|proxy-authorization)[\"']?\s*:\s*[^\r\n]*")
_QUOTED_ASSIGNMENT_PATTERN = re.compile(
    rf"(?i)[\"']?(?:{_SENSITIVE_PATTERN})[\"']?\s*[:=]\s*(?P<quote>[\"']).*?(?P=quote)"
)
_UNQUOTED_ASSIGNMENT_PATTERN = re.compile(
    rf"(?i)[\"']?(?:{_SENSITIVE_PATTERN})[\"']?\s*[:=]\s*(?:Bearer\s+)?[^&,\s;}}\]]+"
)
_LEVEL_NAMES: Final = {
    logging.DEBUG: "调试",
    logging.INFO: "信息",
    logging.WARNING: "警告",
    logging.ERROR: "错误",
    logging.CRITICAL: "严重",
}


def redact_text(text: str) -> str:
    """移除文本中的敏感字段名和值，并限制单条日志长度。"""
    redacted = _HEADER_PATTERN.sub(REDACTED_TEXT, text)
    redacted = _QUOTED_ASSIGNMENT_PATTERN.sub(REDACTED_TEXT, redacted)
    redacted = _UNQUOTED_ASSIGNMENT_PATTERN.sub(REDACTED_TEXT, redacted)
    if len(redacted) > MAX_LOG_TEXT_LENGTH:
        return f"{redacted[:MAX_LOG_TEXT_LENGTH]}【内容过长，已截断】"
    return redacted


def redact_for_logging(value: object) -> object:
    """递归复制日志字段，删除秘密字段、完整响应和不安全对象。"""
    return _redact_value(value, seen=set(), depth=0)


class RedactingFormatter(logging.Formatter):
    """仅输出脱敏消息和异常类型的 UTF-8 文本格式器。"""

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = redact_text(record.getMessage())
        except Exception:
            message = "日志消息格式化失败，原始内容已丢弃。"
        timestamp = datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="seconds")
        level_name = _LEVEL_NAMES.get(record.levelno, "日志")
        output = f"{timestamp} {level_name} {record.name} {message}"
        if record.exc_info is not None:
            exception_type = record.exc_info[0]
            if exception_type is not None:
                output = f"{output} | 异常类型：{exception_type.__name__}"
        return output


def configure_logging(
    paths: RuntimePaths,
    *,
    logger_name: str = "xianyu_shopping_assistant",
    level: int = logging.INFO,
    log_file: Path | None = None,
) -> logging.Logger:
    """配置只写固定轮转文件和 stderr 的脱敏日志。"""
    paths.ensure_directories()
    target_log_file = paths.log_file if log_file is None else log_file
    if target_log_file not in {paths.log_file, paths.companion_log_file}:
        raise ValueError("日志文件必须使用固定运行路径。")
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()

    handler = RotatingFileHandler(
        target_log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
        delay=True,
    )
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter())
    logger.addHandler(handler)
    stderr_handler = logging.StreamHandler()
    stderr_handler.setLevel(level)
    stderr_handler.setFormatter(RedactingFormatter())
    logger.addHandler(stderr_handler)
    return logger


def log_event(logger: logging.Logger, level: int, message: str, **fields: object) -> None:
    """写入一条中文结构化事件，并在格式化前递归脱敏字段。"""
    if _CHINESE_CHARACTER.search(message) is None:
        raise ValueError("日志消息必须包含中文。")
    if fields:
        safe_fields = redact_for_logging(fields)
        serialized = json.dumps(safe_fields, ensure_ascii=False, sort_keys=True, allow_nan=False)
        logger.log(level, "%s | %s", message, serialized)
    else:
        logger.log(level, "%s", message)


def _redact_value(value: object, *, seen: set[int], depth: int) -> object:
    if depth > 8:
        return "【内容层级过深，已省略】"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else "【非有限数值已省略】"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (bytes, bytearray)):
        return f"【二进制内容已隐藏：{len(value)} 字节】"
    if isinstance(value, memoryview):
        return f"【二进制内容已隐藏：{value.nbytes} 字节】"
    if isinstance(value, Path):
        return redact_text(str(value))

    value_id = id(value)
    if value_id in seen:
        return "【循环引用已省略】"
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        seen.add(value_id)
        redacted_mapping: dict[str, object] = {}
        redacted_count = 0
        for raw_key, item in mapping.items():
            key = str(raw_key)
            if _is_sensitive_field(key):
                redacted_count += 1
                continue
            redacted_mapping[redact_text(key)] = _redact_value(item, seen=seen, depth=depth + 1)
        seen.remove(value_id)
        if redacted_count:
            redacted_mapping["已脱敏字段数"] = redacted_count
        return redacted_mapping
    if isinstance(value, (list, tuple, set, frozenset)):
        iterable = cast(Iterable[object], value)
        seen.add(value_id)
        redacted_items = [_redact_value(item, seen=seen, depth=depth + 1) for item in iterable]
        seen.remove(value_id)
        return redacted_items
    try:
        return redact_text(str(value))
    except Exception:
        return "【对象无法安全显示】"


def _is_sensitive_field(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", name.casefold())
    return any(fragment in normalized for fragment in _SENSITIVE_NORMALIZED_NAMES)
