from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal, cast
from uuid import uuid4

PLUGIN_NAME: Final = "xianyu-shopping-assistant"
PLUGIN_SOURCE_PATH: Final = "./plugins/xianyu-shopping-assistant"
_REPLACEFILE_IGNORE_MERGE_ERRORS: Final = 2
_GENERIC_READ: Final = 0x80000000
_DELETE_ACCESS: Final = 0x00010000
_FILE_SHARE_READ: Final = 0x00000001
_OPEN_EXISTING: Final = 3
_FILE_FLAG_OPEN_REPARSE_POINT: Final = 0x00200000
_FILE_ATTRIBUTE_DIRECTORY: Final = 0x00000010
_FILE_ATTRIBUTE_TAG_INFO_CLASS: Final = 9
_FILE_DISPOSITION_INFO_CLASS: Final = 4
_ERROR_FILE_NOT_FOUND: Final = 2
_ERROR_PATH_NOT_FOUND: Final = 3
_INVALID_HANDLE_VALUE: Final = cast(int, ctypes.c_void_p(-1).value)
_JOURNAL_HEADER: Final = b"XIANYU-MARKETPLACE-ROLLBACK-V2\n"
_TRANSACTION_PATTERN: Final = re.compile(r"^[a-f0-9]{32}$")
_CONFLICT_RESTORE_ATTEMPTS: Final = 8


class MarketplaceError(RuntimeError):
    """表示个人 marketplace 无法在不破坏用户数据的前提下修改。"""


class _FileAttributeTagInfo(ctypes.Structure):
    _fields_ = [("file_attributes", ctypes.c_uint32), ("reparse_tag", ctypes.c_uint32)]


class _FileDispositionInfo(ctypes.Structure):
    _fields_ = [("delete_file", ctypes.c_int)]


@dataclass(frozen=True, slots=True)
class MarketplaceResult:
    """描述固定 marketplace 更新后的公开结果。"""

    name: str
    sha256: str
    changed: bool
    created: bool
    original_sha256: str | None
    rollback_token: str | None
    has_target: bool

    def to_json(self) -> str:
        return json.dumps(
            {
                "name": self.name,
                "sha256": self.sha256,
                "changed": self.changed,
                "created": self.created,
                "original_sha256": self.original_sha256,
                "rollback_token": self.rollback_token,
                "has_target": self.has_target,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


def merge_personal_marketplace(*, transaction_id: str | None = None) -> MarketplaceResult:
    """保留全部未知字段，并幂等加入固定本地插件条目。"""
    path = _fixed_marketplace_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _assert_no_reparse(path.parent)
    _recover_orphan_transactions()
    if path.exists():
        original = _read_bytes(path)
        marketplace = _parse_marketplace(original)
    else:
        original = None
        marketplace: dict[str, Any] = {
            "name": "personal",
            "interface": {"displayName": "Personal"},
            "plugins": [],
        }

    plugins = _plugins(marketplace)
    matches = [entry for entry in plugins if entry.get("name") == PLUGIN_NAME]
    if len(matches) > 1:
        raise MarketplaceError("个人 marketplace 包含重复的同名插件。")
    if matches:
        _assert_target_source(matches[0])
        payload = original
        if payload is None:
            raise MarketplaceError("marketplace 状态矛盾，已拒绝写入。")
        original_sha256 = _sha256(payload)
        return MarketplaceResult(
            name=_marketplace_name(marketplace),
            sha256=original_sha256,
            changed=False,
            created=False,
            original_sha256=original_sha256,
            rollback_token=None,
            has_target=True,
        )

    plugins.append(
        {
            "name": PLUGIN_NAME,
            "source": {"source": "local", "path": PLUGIN_SOURCE_PATH},
            "policy": {
                "installation": "AVAILABLE",
                "authentication": "ON_USE",
                "products": ["codex"],
            },
            "category": "Productivity",
        }
    )
    payload = _encode_marketplace(marketplace)
    rollback_token = (
        _prepare_journal(transaction_id, original=original, replacement=payload) if transaction_id is not None else None
    )
    _publish(path, payload, expected=original)
    return MarketplaceResult(
        name=_marketplace_name(marketplace),
        sha256=_sha256(payload),
        changed=True,
        created=original is None,
        original_sha256=None if original is None else _sha256(original),
        rollback_token=rollback_token,
        has_target=True,
    )


def remove_personal_marketplace_entry(
    expected_sha256: str,
    *,
    transaction_id: str | None = None,
) -> MarketplaceResult:
    """仅在字节快照未变化时删除固定插件条目。"""
    if len(expected_sha256) != 64 or any(character not in "0123456789abcdefABCDEF" for character in expected_sha256):
        raise MarketplaceError("marketplace 预期哈希格式无效。")
    path = _fixed_marketplace_path()
    _recover_orphan_transactions()
    original = _read_bytes(path)
    if _sha256(original).casefold() != expected_sha256.casefold():
        raise MarketplaceError("marketplace 已被其他进程修改，未覆盖并发变更。")
    marketplace = _parse_marketplace(original)
    plugins = _plugins(marketplace)
    matches = [entry for entry in plugins if entry.get("name") == PLUGIN_NAME]
    if len(matches) > 1:
        raise MarketplaceError("个人 marketplace 包含重复的同名插件。")
    if not matches:
        original_sha256 = _sha256(original)
        return MarketplaceResult(
            name=_marketplace_name(marketplace),
            sha256=original_sha256,
            changed=False,
            created=False,
            original_sha256=original_sha256,
            rollback_token=None,
            has_target=False,
        )
    _assert_target_source(matches[0])
    marketplace["plugins"] = [entry for entry in plugins if entry.get("name") != PLUGIN_NAME]
    payload = _encode_marketplace(marketplace)
    rollback_token = (
        _prepare_journal(transaction_id, original=original, replacement=payload) if transaction_id is not None else None
    )
    _publish(path, payload, expected=original)
    return MarketplaceResult(
        name=_marketplace_name(marketplace),
        sha256=_sha256(payload),
        changed=True,
        created=False,
        original_sha256=_sha256(original),
        rollback_token=rollback_token,
        has_target=False,
    )


def inspect_personal_marketplace() -> MarketplaceResult:
    """只读验证固定 marketplace，并报告目标条目和精确字节哈希。"""
    path = _fixed_marketplace_path()
    _assert_no_orphan_transactions()
    payload = _read_bytes(path)
    marketplace = _parse_marketplace(payload)
    matches = [entry for entry in _plugins(marketplace) if entry.get("name") == PLUGIN_NAME]
    if len(matches) > 1:
        raise MarketplaceError("个人 marketplace 包含重复的同名插件。")
    if matches:
        _assert_target_source(matches[0])
    payload_hash = _sha256(payload)
    return MarketplaceResult(
        name=_marketplace_name(marketplace),
        sha256=payload_hash,
        changed=False,
        created=False,
        original_sha256=payload_hash,
        rollback_token=None,
        has_target=bool(matches),
    )


def commit_marketplace_transaction(transaction_id: str, expected_sha256: str) -> None:
    """在外层安装或卸载全部成功后删除固定回滚日志。"""
    journal = _journal_path(transaction_id)
    committed = _resolved_journal_path(journal, "committed")
    if not journal.is_file():
        if committed.is_file():
            _existed, replacement_sha256, _original, _payload = _read_journal(committed)
            if expected_sha256 != replacement_sha256:
                raise MarketplaceError("marketplace 已提交收据与预期哈希不一致。")
            return
        raise MarketplaceError("marketplace 回滚日志不存在，无法确认提交。")
    _assert_no_reparse(journal)
    _existed, replacement_sha256, _original, journal_payload = _read_journal(journal)
    if expected_sha256 != replacement_sha256:
        raise MarketplaceError("marketplace 提交哈希与事务目标不一致。")
    current = _read_bytes(_fixed_marketplace_path())
    if _sha256(current) != replacement_sha256:
        raise MarketplaceError("marketplace 提交前已被修改，回滚日志保持未提交。")
    _resolve_journal(journal, "committed", expected_payload=journal_payload, keep=True)


def rollback_marketplace_transaction(transaction_id: str, expected_sha256: str) -> None:
    """仅在当前文件仍是本次写入版本时恢复修改前字节。"""
    if len(expected_sha256) != 64 or any(character not in "0123456789abcdefABCDEF" for character in expected_sha256):
        raise MarketplaceError("marketplace 回滚预期哈希格式无效。")
    journal = _journal_path(transaction_id)
    existed, replacement_sha256, original, journal_payload = _read_journal(journal)
    if expected_sha256 != replacement_sha256:
        raise MarketplaceError("marketplace 回滚哈希与事务目标不一致。")
    path = _fixed_marketplace_path()
    current = _read_bytes(path)
    if _sha256(current).casefold() != expected_sha256.casefold():
        raise MarketplaceError("marketplace 回滚前又被修改，未覆盖并发变更。")
    if existed:
        _publish(path, original, expected=current)
    else:
        _remove_existing(path, expected=current)
    _resolve_journal(journal, "rolledback", expected_payload=journal_payload)


def recover_marketplace_transaction(transaction_id: str) -> bool:
    """根据日志中的原始与目标哈希收敛未知的 helper 调用结果。"""
    journal = _journal_path(transaction_id)
    if not _path_lexists(journal):
        return False
    existed, replacement_sha256, original, journal_payload = _read_journal(journal)
    path = _fixed_marketplace_path()
    if _path_lexists(path):
        current = _read_bytes(path)
        current_sha256 = _sha256(current)
        if current_sha256 == replacement_sha256:
            if existed:
                _publish(path, original, expected=current)
            else:
                _remove_existing(path, expected=current)
        elif not existed or current != original:
            _resolve_journal(journal, "conflict", expected_payload=journal_payload, keep=True)
            raise MarketplaceError("marketplace 已出现后续并发版本；该版本保持不变，遗留事务已隔离。")
    elif existed:
        raise MarketplaceError("marketplace 事务前文件存在，但恢复时固定文件已消失；未覆盖可能的并发删除。")
    _resolve_journal(journal, "recovered", expected_payload=journal_payload)
    return True


def _fixed_marketplace_path() -> Path:
    user_profile = os.environ.get("USERPROFILE")
    if not user_profile:
        raise MarketplaceError("缺少 USERPROFILE，无法定位固定 personal marketplace。")
    home = Path(user_profile)
    if not home.is_absolute():
        raise MarketplaceError("USERPROFILE 必须是绝对路径。")
    _assert_no_reparse(home)
    path = home / ".agents" / "plugins" / "marketplace.json"
    for candidate in (home / ".agents", path.parent, path):
        _assert_no_reparse(candidate)
    return path


def _read_bytes(path: Path) -> bytes:
    try:
        _assert_safe_marketplace_sibling(path)
        payload = path.read_bytes()
        _assert_safe_marketplace_sibling(path)
        return payload
    except OSError as error:
        raise MarketplaceError("个人 marketplace 无法安全读取。") from error


def _parse_marketplace(payload: bytes) -> dict[str, Any]:
    try:
        raw: object = cast(
            object,
            json.loads(
                payload.decode("utf-8-sig"),
                parse_float=Decimal,
                parse_constant=lambda value: _raise_invalid_constant(value),
                object_pairs_hook=_unique_object,
            ),
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise MarketplaceError("个人 marketplace 不是有效 UTF-8 JSON object。") from error
    if not isinstance(raw, dict):
        raise MarketplaceError("个人 marketplace 的根必须是 JSON object。")
    unknown_marketplace = cast(dict[object, object], raw)
    if any(not isinstance(key, str) for key in unknown_marketplace):
        raise MarketplaceError("个人 marketplace 包含非字符串根字段。")
    marketplace = cast(dict[str, Any], raw)
    _marketplace_name(marketplace)
    _plugins(marketplace)
    return marketplace


def _raise_invalid_constant(value: str) -> None:
    raise MarketplaceError(f"个人 marketplace 包含非标准数值：{value}。")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise MarketplaceError(f"个人 marketplace 包含重复 JSON 字段：{key}。")
        result[key] = value
    return result


def _marketplace_name(marketplace: dict[str, Any]) -> str:
    name = marketplace.get("name")
    if not isinstance(name, str) or not name.strip():
        raise MarketplaceError("个人 marketplace 缺少有效 name。")
    return name


def _plugins(marketplace: dict[str, Any]) -> list[dict[str, Any]]:
    raw_plugins = marketplace.get("plugins")
    if not isinstance(raw_plugins, list):
        raise MarketplaceError("个人 marketplace 缺少 plugins array。")
    for raw_entry in cast(list[object], raw_plugins):
        if not isinstance(raw_entry, dict):
            raise MarketplaceError("个人 marketplace 包含无效插件条目。")
        unknown_entry = cast(dict[object, object], raw_entry)
        if any(not isinstance(key, str) for key in unknown_entry):
            raise MarketplaceError("个人 marketplace 包含非字符串插件字段。")
        entry = cast(dict[str, Any], raw_entry)
        if not isinstance(entry.get("name"), str) or not cast(str, entry["name"]).strip():
            raise MarketplaceError("个人 marketplace 包含无名称插件条目。")
    return cast(list[dict[str, Any]], raw_plugins)


def _assert_target_source(entry: dict[str, Any]) -> None:
    source = entry.get("source")
    if not isinstance(source, dict):
        raise MarketplaceError("个人 marketplace 的同名插件缺少来源。")
    typed_source = cast(dict[object, object], source)
    if typed_source.get("source") != "local" or typed_source.get("path") != PLUGIN_SOURCE_PATH:
        raise MarketplaceError("个人 marketplace 的同名插件指向其他来源。")


def _encode_marketplace(marketplace: dict[str, Any]) -> bytes:
    try:
        return f"{_encode_json_value(marketplace, depth=0)}\n".encode()
    except (TypeError, ValueError, RecursionError, MarketplaceError) as error:
        raise MarketplaceError("个人 marketplace 无法无损序列化。") from error


def _encode_json_value(value: object, *, depth: int) -> str:
    indent = "  " * depth
    child_indent = "  " * (depth + 1)
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MarketplaceError("个人 marketplace 包含非有限小数。")
        return str(value)
    if isinstance(value, list):
        if not value:
            return "[]"
        items = cast(list[object], value)
        rendered = [f"{child_indent}{_encode_json_value(item, depth=depth + 1)}" for item in items]
        return "[\n" + ",\n".join(rendered) + f"\n{indent}]"
    if isinstance(value, dict):
        unknown_mapping = cast(dict[object, object], value)
        if any(not isinstance(key, str) for key in unknown_mapping):
            raise MarketplaceError("个人 marketplace 包含非字符串 JSON key。")
        if not value:
            return "{}"
        mapping = cast(dict[str, object], value)
        rendered_items = [
            f"{child_indent}{json.dumps(key, ensure_ascii=False)}: {_encode_json_value(item, depth=depth + 1)}"
            for key, item in mapping.items()
        ]
        return "{\n" + ",\n".join(rendered_items) + f"\n{indent}}}"
    raise MarketplaceError("个人 marketplace 包含非 JSON 数据类型。")


def _publish(path: Path, payload: bytes, *, expected: bytes | None) -> None:
    _assert_safe_marketplace_sibling(path)
    temporary = path.parent / f".marketplace.{uuid4().hex}.tmp"
    _assert_safe_marketplace_sibling(temporary)
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is None:
            try:
                os.link(temporary, path)
            except FileExistsError as error:
                raise MarketplaceError("marketplace 被并发创建，未覆盖新文件。") from error
            _safe_unlink(temporary, payload)
        else:
            _replace_existing(path, temporary, expected=expected, replacement=payload)
        if _read_bytes(path) != payload:
            raise MarketplaceError("marketplace 发布后内容校验失败。")
    finally:
        _safe_unlink(temporary, payload)


def _replace_existing(path: Path, temporary: Path, *, expected: bytes, replacement: bytes) -> None:
    if os.name != "nt":
        raise MarketplaceError("marketplace 原子比较替换仅支持 Windows。")
    backup = path.parent / f".marketplace.{uuid4().hex}.backup"
    _assert_safe_marketplace_sibling(backup)
    _replace_file_checked(path, temporary, backup, expected=expected, replacement=replacement)
    backup_payload = _read_bytes(backup)
    if backup_payload != expected:
        _restore_concurrent_file(path, backup, replacement=replacement, concurrent=backup_payload)
        raise MarketplaceError("marketplace 在发布瞬间被并发修改，已恢复并发版本。")
    if _read_bytes(path) != replacement:
        raise MarketplaceError(f"marketplace 发布后又被并发修改；旧字节备份保留在 {backup}。")
    _safe_unlink(backup, expected)


def _remove_existing(path: Path, *, expected: bytes) -> None:
    quarantine = path.parent / f".marketplace.{uuid4().hex}.removed"
    _assert_safe_marketplace_sibling(path)
    _assert_safe_marketplace_sibling(quarantine)
    os.replace(path, quarantine)
    quarantine_payload = _read_bytes(quarantine)
    if quarantine_payload != expected:
        try:
            os.link(quarantine, path)
        except FileExistsError as error:
            raise MarketplaceError(f"marketplace 删除竞态无法恢复；并发文件保留在 {quarantine}。") from error
        _safe_unlink(quarantine, quarantine_payload)
        raise MarketplaceError("marketplace 删除瞬间发生并发变更，已恢复并发版本。")
    _safe_unlink(quarantine, expected)
    if _path_lexists(path):
        raise MarketplaceError("marketplace 删除后被并发重建，未覆盖新文件。")


def _restore_concurrent_file(path: Path, backup: Path, *, replacement: bytes, concurrent: bytes) -> None:
    candidate = backup
    candidate_payload = concurrent
    expected_active = replacement
    for _attempt in range(_CONFLICT_RESTORE_ATTEMPTS):
        if _read_bytes(path) != expected_active:
            raise MarketplaceError(f"无法覆盖后续 marketplace 变更；并发版本备份保留在 {candidate}。")
        displaced = path.parent / f".marketplace.{uuid4().hex}.displaced"
        _assert_safe_marketplace_sibling(displaced)
        replaced = _replace_file_checked(
            path,
            candidate,
            displaced,
            expected=expected_active,
            replacement=candidate_payload,
            activate_replacement_on_failure=True,
        )
        if not replaced:
            continue
        displaced_payload = _read_bytes(displaced)
        if displaced_payload == expected_active:
            _safe_unlink(displaced, displaced_payload)
            return
        candidate = displaced
        expected_active = candidate_payload
        candidate_payload = displaced_payload
    raise MarketplaceError(f"marketplace 并发修改持续发生；最新冲突版本保留在 {candidate}。")


def _replace_file_checked(
    path: Path,
    replacement_path: Path,
    backup_path: Path,
    *,
    expected: bytes,
    replacement: bytes,
    activate_replacement_on_failure: bool = False,
) -> bool:
    try:
        _replace_file(path, replacement_path, backup_path)
    except MarketplaceError as error:
        if activate_replacement_on_failure:
            return _reconcile_failed_restore(
                path,
                replacement_path,
                backup_path,
                expected=expected,
                replacement=replacement,
            )
        if _reconcile_failed_replace(
            path,
            replacement_path,
            backup_path,
            expected=expected,
            replacement=replacement,
        ):
            return True
        raise error
    return True


def _reconcile_failed_restore(
    path: Path,
    candidate: Path,
    displaced: Path,
    *,
    expected: bytes,
    replacement: bytes,
) -> bool:
    """恢复并发版本时优先保持候选为 canonical，绝不回装本事务版本。"""
    current = _read_optional_bytes(path)
    candidate_payload = _read_optional_bytes(candidate)
    displaced_payload = _read_optional_bytes(displaced)
    if current == replacement and displaced_payload == expected:
        return True
    if current is None and candidate_payload == replacement:
        with suppress(FileExistsError):
            os.link(candidate, path)
        if _read_optional_bytes(path) == replacement:
            return True
    if current == expected and candidate_payload == replacement:
        if displaced_payload is not None:
            if displaced_payload != expected:
                raise MarketplaceError(f"并发恢复部分失败；未知版本保留在 {displaced}。")
            _safe_unlink(displaced, displaced_payload)
        return False
    raise MarketplaceError(f"并发恢复状态不明；候选版本保留在 {candidate}。")


def _reconcile_failed_replace(
    path: Path,
    temporary: Path,
    backup: Path,
    *,
    expected: bytes,
    replacement: bytes,
) -> bool:
    """保守收敛 ReplaceFileW 的部分失败；仅在完整后验成立时视为成功。"""
    current = _read_optional_bytes(path)
    backup_payload = _read_optional_bytes(backup)
    temporary_payload = _read_optional_bytes(temporary)
    if current == replacement and backup_payload == expected:
        return True
    if current is None and backup_payload == expected:
        with suppress(FileExistsError):
            os.link(backup, path)
        if _read_optional_bytes(path) == expected:
            _safe_unlink(backup, expected)
            raise MarketplaceError("marketplace 原子替换部分失败，原版本已恢复。")
    if current == expected and temporary_payload in {replacement, None}:
        if backup_payload == expected:
            _safe_unlink(backup, expected)
        return False
    raise MarketplaceError(f"marketplace 原子替换状态不明；所有可用版本均已保留在 {path.parent}。")


def _replace_file(destination: Path, replacement: Path, backup: Path) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    replace_file = kernel32.ReplaceFileW
    replace_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    replace_file.restype = ctypes.c_int
    if not replace_file(
        str(destination),
        str(replacement),
        str(backup),
        _REPLACEFILE_IGNORE_MERGE_ERRORS,
        None,
        None,
    ):
        error_code = ctypes.get_last_error()
        raise MarketplaceError(f"marketplace 原子替换失败，Windows 错误码：{error_code}。")


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _assert_no_reparse(path: Path) -> None:
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise MarketplaceError("marketplace 固定路径包含重解析点。")
    except FileNotFoundError:
        return
    except OSError as error:
        raise MarketplaceError("marketplace 固定路径无法安全检查。") from error


def _path_lexists(path: Path) -> bool:
    return os.path.lexists(path)


def _assert_safe_marketplace_sibling(path: Path) -> None:
    fixed = _fixed_marketplace_path()
    parent = path.parent
    if os.path.normcase(os.path.abspath(parent)) != os.path.normcase(os.path.abspath(fixed.parent)):
        raise MarketplaceError("marketplace 操作路径越过固定目录。")
    for candidate in (fixed.parent.parent, fixed.parent, path):
        _assert_no_reparse(candidate)


def _read_optional_bytes(path: Path) -> bytes | None:
    if not _path_lexists(path):
        return None
    return _read_bytes(path)


def _safe_unlink(path: Path, expected: bytes) -> None:
    if not _path_lexists(path):
        return
    _assert_safe_marketplace_sibling(path)
    if os.name != "nt":
        if _read_bytes(path) != expected:
            raise MarketplaceError("marketplace 清理文件已被并发替换，未删除新版本。")
        path.unlink()
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    handle = cast(
        int,
        create_file(
            str(path),
            _GENERIC_READ | _DELETE_ACCESS,
            _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        ),
    )
    if handle == _INVALID_HANDLE_VALUE:
        error_code = ctypes.get_last_error()
        if error_code in {_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND}:
            return
        raise MarketplaceError(f"marketplace 清理文件无法安全打开，Windows 错误码：{error_code}。")
    try:
        _assert_file_handle(path, handle)
        if _read_file_handle(handle) != expected:
            raise MarketplaceError("marketplace 清理文件已被并发替换，未删除新版本。")
        disposition = _FileDispositionInfo(1)
        set_information = kernel32.SetFileInformationByHandle
        set_information.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        set_information.restype = ctypes.c_int
        if not set_information(
            handle,
            _FILE_DISPOSITION_INFO_CLASS,
            ctypes.byref(disposition),
            ctypes.sizeof(disposition),
        ):
            error_code = ctypes.get_last_error()
            raise MarketplaceError(f"marketplace 清理文件无法按句柄删除，Windows 错误码：{error_code}。")
    finally:
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        close_handle(handle)


def _assert_file_handle(path: Path, handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_attributes = kernel32.GetFileInformationByHandleEx
    get_attributes.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    get_attributes.restype = ctypes.c_int
    info = _FileAttributeTagInfo()
    if not get_attributes(
        handle,
        _FILE_ATTRIBUTE_TAG_INFO_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        raise MarketplaceError("marketplace 清理文件属性无法验证。")
    if info.file_attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | _FILE_ATTRIBUTE_DIRECTORY):
        raise MarketplaceError("marketplace 清理路径不是普通文件。")
    get_final_path = kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    get_final_path.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_final_path(handle, buffer, len(buffer), 0)
    if length == 0 or length >= len(buffer):
        raise MarketplaceError("marketplace 清理文件句柄路径无法验证。")
    actual = buffer.value
    if actual.startswith("\\\\?\\UNC\\"):
        actual = "\\\\" + actual[8:]
    elif actual.startswith("\\\\?\\"):
        actual = actual[4:]
    if os.path.normcase(os.path.abspath(actual)) != os.path.normcase(os.path.abspath(path)):
        raise MarketplaceError("marketplace 清理文件句柄越过固定路径。")


def _read_file_handle(handle: int) -> bytes:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    read_file = kernel32.ReadFile
    read_file.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    read_file.restype = ctypes.c_int
    chunks: list[bytes] = []
    while True:
        buffer = ctypes.create_string_buffer(65536)
        read = ctypes.c_uint32()
        if not read_file(handle, buffer, len(buffer), ctypes.byref(read), None):
            raise MarketplaceError("marketplace 清理文件内容无法验证。")
        if read.value == 0:
            return b"".join(chunks)
        chunks.append(buffer.raw[: read.value])


def _prepare_journal(transaction_id: str, *, original: bytes | None, replacement: bytes) -> str:
    journal = _journal_path(transaction_id)
    temporary = journal.parent / f".xianyu-marketplace-journal-{uuid4().hex}.tmp"
    _assert_safe_marketplace_sibling(temporary)
    existed = original is not None
    payload = (
        _JOURNAL_HEADER
        + (b"1\n" if existed else b"0\n")
        + _sha256(replacement).encode("ascii")
        + b"\n"
        + str(len(original or b"")).encode("ascii")
        + b"\n"
        + _sha256(original or b"").encode("ascii")
        + b"\n"
        + (original or b"")
    )
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, journal)
        except FileExistsError as error:
            raise MarketplaceError("marketplace 回滚日志已存在，未覆盖既有事务。") from error
    except OSError as error:
        raise MarketplaceError("marketplace 回滚日志无法安全创建。") from error
    finally:
        _safe_unlink(temporary, payload)
    return transaction_id


def _read_journal(journal: Path) -> tuple[bool, str, bytes, bytes]:
    try:
        _assert_safe_marketplace_sibling(journal)
        payload = journal.read_bytes()
        _assert_safe_marketplace_sibling(journal)
    except OSError as error:
        raise MarketplaceError("marketplace 回滚日志无法读取。") from error
    if not payload.startswith(_JOURNAL_HEADER):
        raise MarketplaceError("marketplace 回滚日志头无效。")
    remainder = payload[len(_JOURNAL_HEADER) :]
    marker, separator, remainder = remainder.partition(b"\n")
    if not separator or marker not in {b"0", b"1"}:
        raise MarketplaceError("marketplace 回滚日志状态无效。")
    replacement_hash_bytes, hash_separator, remainder = remainder.partition(b"\n")
    try:
        replacement_sha256 = replacement_hash_bytes.decode("ascii")
    except UnicodeError as error:
        raise MarketplaceError("marketplace 回滚日志目标哈希编码无效。") from error
    if (
        not hash_separator
        or len(replacement_sha256) != 64
        or any(character not in "0123456789abcdef" for character in replacement_sha256)
    ):
        raise MarketplaceError("marketplace 回滚日志目标哈希无效。")
    original_length_bytes, length_separator, remainder = remainder.partition(b"\n")
    original_hash_bytes, original_hash_separator, original = remainder.partition(b"\n")
    try:
        original_length = int(original_length_bytes.decode("ascii"))
        original_sha256 = original_hash_bytes.decode("ascii")
    except (UnicodeError, ValueError) as error:
        raise MarketplaceError("marketplace 回滚日志原始内容元数据无效。") from error
    if (
        not length_separator
        or not original_hash_separator
        or original_length < 0
        or len(original_sha256) != 64
        or any(character not in "0123456789abcdef" for character in original_sha256)
        or len(original) != original_length
        or _sha256(original) != original_sha256
    ):
        raise MarketplaceError("marketplace 回滚日志原始内容完整性校验失败。")
    if marker == b"0" and original:
        raise MarketplaceError("marketplace 回滚日志内容矛盾。")
    if marker == b"1":
        _parse_marketplace(original)
    return marker == b"1", replacement_sha256, original, payload


def _resolved_journal_path(journal: Path, resolution: str) -> Path:
    resolved = journal.with_name(f"{journal.name}.{resolution}")
    _assert_safe_marketplace_sibling(resolved)
    return resolved


def _resolve_journal(
    journal: Path,
    resolution: str,
    *,
    expected_payload: bytes,
    keep: bool = False,
) -> None:
    resolved = _resolved_journal_path(journal, resolution)
    _assert_safe_marketplace_sibling(journal)
    try:
        os.replace(journal, resolved)
    except OSError as error:
        raise MarketplaceError("marketplace 内容已收敛，但事务日志无法标记完成。") from error
    if keep:
        if _read_bytes(resolved) != expected_payload:
            raise MarketplaceError("marketplace 事务收据在发布时被并发替换，冲突文件已保留。")
    else:
        try:
            _safe_unlink(resolved, expected_payload)
        except (OSError, MarketplaceError):
            return


def _recover_orphan_transactions() -> None:
    directory = _fixed_marketplace_path().parent
    _cleanup_committed_receipts(directory)
    journals = sorted(directory.glob(".xianyu-marketplace-*.rollback")) if directory.exists() else []
    if len(journals) > 1:
        raise MarketplaceError("检测到多个未收敛 marketplace 事务，已拒绝自动猜测顺序。")
    if journals:
        match = re.fullmatch(r"\.xianyu-marketplace-([a-f0-9]{32})\.rollback", journals[0].name)
        if match is None:
            raise MarketplaceError("遗留 marketplace 事务日志名称无效。")
        recover_marketplace_transaction(match.group(1))
        if _path_lexists(journals[0]):
            raise MarketplaceError("marketplace 已恢复，但遗留事务日志仍未收敛。")


def _cleanup_committed_receipts(directory: Path) -> None:
    receipts = sorted(directory.glob(".xianyu-marketplace-*.rollback.committed")) if directory.exists() else []
    for receipt in receipts:
        _existed, _replacement_sha256, _original, receipt_payload = _read_journal(receipt)
        _safe_unlink(receipt, receipt_payload)


def _assert_no_orphan_transactions() -> None:
    directory = _fixed_marketplace_path().parent
    journals = tuple(directory.glob(".xianyu-marketplace-*.rollback")) if directory.exists() else ()
    if journals:
        raise MarketplaceError("检测到未收敛 marketplace 事务；只读检查不会自动修改，请先运行维护脚本恢复。")


def _journal_path(transaction_id: str) -> Path:
    if _TRANSACTION_PATTERN.fullmatch(transaction_id) is None:
        raise MarketplaceError("marketplace 事务 ID 格式无效。")
    path = _fixed_marketplace_path().parent / f".xianyu-marketplace-{transaction_id}.rollback"
    _assert_safe_marketplace_sibling(path)
    return path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="安全维护闲鱼选品助手的 personal marketplace 条目。")
    parser.add_argument(
        "action",
        choices=("inspect", "merge", "remove", "commit", "rollback", "recover", "recover-orphans"),
    )
    parser.add_argument("--expected-sha256")
    parser.add_argument("--transaction-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _build_parser().parse_args(argv)
    action = cast(
        Literal["inspect", "merge", "remove", "commit", "rollback", "recover", "recover-orphans"],
        arguments.action,
    )
    expected_sha256 = cast(str | None, arguments.expected_sha256)
    transaction_id = cast(str | None, arguments.transaction_id)
    try:
        if action == "recover-orphans":
            if expected_sha256 is not None or transaction_id is not None:
                raise MarketplaceError("recover-orphans 不接受事务 ID 或预期哈希。")
            _recover_orphan_transactions()
            print('{"ok":true}')
            return 0
        if action == "inspect":
            if expected_sha256 is not None or transaction_id is not None:
                raise MarketplaceError("inspect 不接受事务 ID 或预期哈希。")
            print(inspect_personal_marketplace().to_json())
            return 0
        if action == "merge":
            if expected_sha256 is not None:
                raise MarketplaceError("merge 不接受预期哈希。")
            if transaction_id is None:
                raise MarketplaceError("merge 必须提供事务 ID。")
            result = merge_personal_marketplace(transaction_id=transaction_id)
            print(result.to_json())
            return 0
        if action == "remove":
            if expected_sha256 is None or transaction_id is None:
                raise MarketplaceError("remove 必须提供预期哈希和事务 ID。")
            result = remove_personal_marketplace_entry(expected_sha256, transaction_id=transaction_id)
            print(result.to_json())
            return 0
        if transaction_id is None:
            raise MarketplaceError("提交或回滚必须提供事务 ID。")
        if action == "commit":
            if expected_sha256 is None:
                raise MarketplaceError("commit 必须提供预期哈希。")
            commit_marketplace_transaction(transaction_id, expected_sha256)
        elif action == "rollback":
            if expected_sha256 is None:
                raise MarketplaceError("rollback 必须提供预期哈希。")
            rollback_marketplace_transaction(transaction_id, expected_sha256)
        else:
            if expected_sha256 is not None:
                raise MarketplaceError("recover 不接受预期哈希。")
            recover_marketplace_transaction(transaction_id)
    except MarketplaceError as error:
        print(f"[marketplace 失败] {error}", file=sys.stderr)
        return 2
    print('{"ok":true}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
