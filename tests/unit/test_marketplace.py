# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

import xianyu_shopping_assistant.marketplace as marketplace_module
from xianyu_shopping_assistant.marketplace import (
    MarketplaceError,
    commit_marketplace_transaction,
    merge_personal_marketplace,
    remove_personal_marketplace_entry,
    rollback_marketplace_transaction,
)


def _marketplace_path(profile: Path) -> Path:
    return profile / ".agents" / "plugins" / "marketplace.json"


def _deep_unknown(depth: int) -> dict[str, object]:
    root: dict[str, object] = {}
    current = root
    for index in range(depth):
        child: dict[str, object] = {"level": index}
        current["next"] = child
        current = child
    return root


@pytest.mark.skipif(__import__("os").name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_merge_and_remove_preserve_large_integer_and_deep_unknown_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original: dict[str, Any] = {
        "name": "private-catalog",
        "plugins": [{"name": "other", "source": {"source": "local", "path": "./plugins/other"}}],
        "huge": 123456789012345678901234567890,
        "precise": Decimal("0.123456789012345678901234567890123456789"),
        "deep": _deep_unknown(120),
    }
    serialized = (
        json.dumps({key: value for key, value in original.items() if key != "precise"}, ensure_ascii=False)[:-1]
        + ', "precise": 0.123456789012345678901234567890123456789}\n'
    )
    path.write_text(serialized, encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))

    merged = merge_personal_marketplace()
    merged_payload = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    assert merged.changed is True
    assert merged_payload["huge"] == original["huge"]
    assert merged_payload["deep"] == original["deep"]

    removed = remove_personal_marketplace_entry(merged.sha256)
    restored_payload = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    assert removed.changed is True
    assert restored_payload == original


@pytest.mark.skipif(__import__("os").name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_remove_rejects_stale_hash_without_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    payload = {
        "name": "personal",
        "plugins": [
            {
                "name": "xianyu-shopping-assistant",
                "source": {"source": "local", "path": "./plugins/xianyu-shopping-assistant"},
            }
        ],
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv("USERPROFILE", str(profile))

    with pytest.raises(MarketplaceError):
        remove_personal_marketplace_entry("0" * 64)

    assert path.read_bytes() == before
    assert hashlib.sha256(before).hexdigest() != "0" * 64


def test_marketplace_rejects_foreign_same_name_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    payload: dict[str, Any] = {
        "name": "personal",
        "plugins": [
            {
                "name": "xianyu-shopping-assistant",
                "source": {"source": "local", "path": "../foreign"},
            }
        ],
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))

    with pytest.raises(MarketplaceError):
        merge_personal_marketplace()

    parsed = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    assert parsed == payload


@pytest.mark.skipif(__import__("os").name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_marketplace_transaction_rolls_back_only_its_own_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original: dict[str, Any] = {"name": "personal", "plugins": [], "unknown": {"keep": True}}
    path.write_text(json.dumps(original) + "\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "a" * 32

    merged = merge_personal_marketplace(transaction_id=token)
    rollback_marketplace_transaction(token, merged.sha256)
    assert json.loads(path.read_text(encoding="utf-8")) == original

    second = merge_personal_marketplace(transaction_id=token)
    changed = json.loads(path.read_text(encoding="utf-8"))
    changed["concurrent"] = True
    path.write_text(json.dumps(changed) + "\n", encoding="utf-8")
    with pytest.raises(MarketplaceError):
        rollback_marketplace_transaction(token, second.sha256)
    assert json.loads(path.read_text(encoding="utf-8"))["concurrent"] is True


@pytest.mark.skipif(__import__("os").name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_orphan_journal_recovers_replace_committed_before_helper_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original: dict[str, Any] = {"name": "personal", "plugins": [], "keep": 1}
    path.write_text(json.dumps(original) + "\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "c" * 32
    real_publish = marketplace_module._publish

    def committed_then_failed(destination: Path, payload: bytes, *, expected: bytes | None) -> None:
        real_publish(destination, payload, expected=expected)
        raise MarketplaceError("注入发布后异常。")

    monkeypatch.setattr(marketplace_module, "_publish", committed_then_failed)
    with pytest.raises(MarketplaceError):
        merge_personal_marketplace(transaction_id=token)
    monkeypatch.setattr(marketplace_module, "_publish", real_publish)

    with pytest.raises(MarketplaceError):
        marketplace_module.inspect_personal_marketplace()
    marketplace_module._recover_orphan_transactions()
    inspected = marketplace_module.inspect_personal_marketplace()
    assert inspected.has_target is False
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_marketplace_rejects_duplicate_json_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[],"plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))

    with pytest.raises(MarketplaceError):
        marketplace_module.inspect_personal_marketplace()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_marketplace_commit_removes_active_journal_only_after_exact_postcondition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "d" * 32

    merged = merge_personal_marketplace(transaction_id=token)
    commit_marketplace_transaction(token, merged.sha256)
    commit_marketplace_transaction(token, merged.sha256)

    assert marketplace_module.inspect_personal_marketplace().has_target is True
    assert not os.path.lexists(marketplace_module._journal_path(token))
    committed = marketplace_module._resolved_journal_path(marketplace_module._journal_path(token), "committed")
    assert committed.is_file()
    assert merge_personal_marketplace().changed is False
    assert not committed.exists()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_marketplace_commit_preserves_concurrent_file_and_active_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "e" * 32
    merged = merge_personal_marketplace(transaction_id=token)
    concurrent = b'{"name":"personal","plugins":[],"concurrent":true}\n'
    path.write_bytes(concurrent)

    with pytest.raises(MarketplaceError, match="提交前已被修改"):
        commit_marketplace_transaction(token, merged.sha256)

    assert path.read_bytes() == concurrent
    assert marketplace_module._journal_path(token).is_file()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_truncated_marketplace_journal_never_restores_corrupt_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[],"keep":true}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "f" * 32
    merge_personal_marketplace(transaction_id=token)
    replacement = path.read_bytes()
    journal = marketplace_module._journal_path(token)
    journal.write_bytes(journal.read_bytes()[:-1])

    with pytest.raises(MarketplaceError, match="完整性校验失败"):
        marketplace_module.recover_marketplace_transaction(token)

    assert path.read_bytes() == replacement
    assert journal.is_file()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_unresolved_journal_blocks_followup_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original = b'{"name":"personal","plugins":[],"keep":1}\n'
    path.write_bytes(original)
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "1" * 32
    merged = merge_personal_marketplace(transaction_id=token)
    journal = marketplace_module._journal_path(token)
    real_replace = marketplace_module.os.replace

    def reject_journal_resolution(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
        if Path(source) == journal:
            raise PermissionError("注入日志锁定")
        real_replace(source, destination)

    monkeypatch.setattr(marketplace_module.os, "replace", reject_journal_resolution)
    with pytest.raises(MarketplaceError, match="日志无法标记完成"):
        rollback_marketplace_transaction(token, merged.sha256)
    assert path.read_bytes() == original

    with pytest.raises(MarketplaceError, match="日志无法标记完成"):
        merge_personal_marketplace(transaction_id="2" * 32)

    assert [entry.name for entry in journal.parent.glob("*.rollback")] == [journal.name]
    assert path.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_replace_partial_failure_restores_original_without_losing_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original = b'{"name":"personal","plugins":[],"keep":2}\n'
    path.write_bytes(original)
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "3" * 32
    real_replace_file = marketplace_module._replace_file

    def move_destination_then_fail(destination: Path, _replacement: Path, backup: Path) -> None:
        os.replace(destination, backup)
        raise MarketplaceError("注入 ReplaceFileW 部分失败")

    monkeypatch.setattr(marketplace_module, "_replace_file", move_destination_then_fail)
    with pytest.raises(MarketplaceError, match="原版本已恢复"):
        merge_personal_marketplace(transaction_id=token)

    assert path.read_bytes() == original
    assert marketplace_module._journal_path(token).is_file()
    monkeypatch.setattr(marketplace_module, "_replace_file", real_replace_file)
    assert marketplace_module.recover_marketplace_transaction(token) is True
    assert path.read_bytes() == original
    assert not marketplace_module._journal_path(token).exists()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_compare_replace_restores_latest_of_two_concurrent_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    first_concurrent = b'{"name":"personal","plugins":[],"concurrent":1}\n'
    latest_concurrent = b'{"name":"personal","plugins":[],"concurrent":2}\n'
    real_replace_file = marketplace_module._replace_file
    call_count = 0

    def race_twice(destination: Path, replacement: Path, backup: Path) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            destination.write_bytes(first_concurrent)
        elif call_count == 2:
            destination.write_bytes(latest_concurrent)
        real_replace_file(destination, replacement, backup)

    monkeypatch.setattr(marketplace_module, "_replace_file", race_twice)
    with pytest.raises(MarketplaceError, match="并发修改"):
        merge_personal_marketplace()

    assert call_count == 3
    assert path.read_bytes() == latest_concurrent


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_partial_failure_while_restoring_conflict_keeps_concurrent_version_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    concurrent = b'{"name":"personal","plugins":[],"concurrent":"keep"}\n'
    real_replace_file = marketplace_module._replace_file
    call_count = 0

    def fail_after_displacing_canonical(destination: Path, replacement: Path, backup: Path) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            destination.write_bytes(concurrent)
            real_replace_file(destination, replacement, backup)
            return
        if call_count == 2:
            os.replace(destination, backup)
            raise MarketplaceError("注入并发恢复的部分失败")
        real_replace_file(destination, replacement, backup)

    monkeypatch.setattr(marketplace_module, "_replace_file", fail_after_displacing_canonical)
    with pytest.raises(MarketplaceError, match="并发修改"):
        merge_personal_marketplace()

    assert call_count == 2
    assert path.read_bytes() == concurrent


def test_journal_publish_failure_leaves_no_partial_active_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original = b'{"name":"personal","plugins":[]}\n'
    path.write_bytes(original)
    monkeypatch.setenv("USERPROFILE", str(profile))
    journal = marketplace_module._journal_path("4" * 32)
    real_link = marketplace_module.os.link

    def reject_journal_link(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
        if Path(destination) == journal:
            raise PermissionError("注入 journal 发布失败")
        real_link(source, destination)

    monkeypatch.setattr(marketplace_module.os, "link", reject_journal_link)
    with pytest.raises(MarketplaceError, match="日志无法安全创建"):
        merge_personal_marketplace(transaction_id="4" * 32)

    assert path.read_bytes() == original
    assert not journal.exists()
    assert not list(journal.parent.glob(".xianyu-marketplace-journal-*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_recovery_never_overwrites_concurrent_canonical_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "5" * 32
    merge_personal_marketplace(transaction_id=token)
    path.unlink()

    with pytest.raises(MarketplaceError, match="并发删除"):
        marketplace_module.recover_marketplace_transaction(token)

    assert not path.exists()
    assert marketplace_module._journal_path(token).is_file()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_recovery_isolates_journal_but_keeps_third_party_file_and_conflict_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[],"original":true}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "7" * 32
    merge_personal_marketplace(transaction_id=token)
    third_party = b'{"name":"personal","plugins":[],"thirdParty":true}\n'
    path.write_bytes(third_party)
    journal = marketplace_module._journal_path(token)

    with pytest.raises(MarketplaceError, match="并发版本"):
        marketplace_module.recover_marketplace_transaction(token)

    conflict = marketplace_module._resolved_journal_path(journal, "conflict")
    assert path.read_bytes() == third_party
    assert not journal.exists()
    assert conflict.is_file()
    marketplace_module._read_journal(conflict)


@pytest.mark.skipif(os.name != "nt", reason="按句柄清理仅支持 Windows")
def test_sidecar_cleanup_deletes_exact_opened_file_and_blocks_path_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    directory = _marketplace_path(profile).parent
    directory.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(profile))
    sidecar = directory / ".marketplace.test.tmp"
    expected = b"owned-sidecar"
    sidecar.write_bytes(expected)
    attacker = directory / ".marketplace.attacker.tmp"
    attacker_payload = b"third-party-new-version"
    attacker.write_bytes(attacker_payload)
    real_assert_handle = marketplace_module._assert_file_handle
    replacement_blocked = False

    def race_after_handle_open(path: Path, handle: int) -> None:
        nonlocal replacement_blocked
        real_assert_handle(path, handle)
        try:
            os.replace(attacker, sidecar)
        except PermissionError:
            replacement_blocked = True

    monkeypatch.setattr(marketplace_module, "_assert_file_handle", race_after_handle_open)
    marketplace_module._safe_unlink(sidecar, expected)

    assert replacement_blocked is True
    assert not sidecar.exists()
    assert attacker.read_bytes() == attacker_payload


@pytest.mark.skipif(os.name != "nt", reason="按句柄清理仅支持 Windows")
def test_committed_receipt_cleanup_never_retrusts_replaced_path_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    path.write_text('{"name":"personal","plugins":[]}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "8" * 32
    merged = merge_personal_marketplace(transaction_id=token)
    commit_marketplace_transaction(token, merged.sha256)
    journal = marketplace_module._journal_path(token)
    committed = marketplace_module._resolved_journal_path(journal, "committed")
    saved_original = committed.with_name(f"{committed.name}.saved")
    attacker = committed.with_name(f"{committed.name}.attacker")
    attacker_payload = b"third-party-receipt"
    attacker.write_bytes(attacker_payload)
    real_safe_unlink = marketplace_module._safe_unlink
    swapped = False

    def swap_after_validation(target: Path, expected: bytes) -> None:
        nonlocal swapped
        if target == committed and not swapped:
            swapped = True
            os.replace(committed, saved_original)
            os.replace(attacker, committed)
        real_safe_unlink(target, expected)

    monkeypatch.setattr(marketplace_module, "_safe_unlink", swap_after_validation)
    with pytest.raises(MarketplaceError, match="并发替换"):
        marketplace_module._recover_orphan_transactions()

    assert committed.read_bytes() == attacker_payload
    assert saved_original.is_file()


@pytest.mark.skipif(os.name != "nt", reason="原子 marketplace 替换仅支持 Windows")
def test_resolved_sidecar_cleanup_failure_does_not_make_rollback_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    path = _marketplace_path(profile)
    path.parent.mkdir(parents=True)
    original = b'{"name":"personal","plugins":[],"keep":true}\n'
    path.write_bytes(original)
    monkeypatch.setenv("USERPROFILE", str(profile))
    token = "9" * 32
    merged = merge_personal_marketplace(transaction_id=token)
    journal = marketplace_module._journal_path(token)
    real_safe_unlink = marketplace_module._safe_unlink

    def reject_resolved_cleanup(target: Path, expected: bytes) -> None:
        if target.name.endswith(".rolledback"):
            raise MarketplaceError("注入收据清理失败")
        real_safe_unlink(target, expected)

    monkeypatch.setattr(marketplace_module, "_safe_unlink", reject_resolved_cleanup)
    rollback_marketplace_transaction(token, merged.sha256)

    assert path.read_bytes() == original
    assert not journal.exists()
    assert marketplace_module._resolved_journal_path(journal, "rolledback").is_file()
