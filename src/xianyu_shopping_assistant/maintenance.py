from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from xianyu_shopping_assistant.config import DEFAULT_SAFETY_POLICY
from xianyu_shopping_assistant.repository import CleanupResult, ResearchRepository

_IMAGE_NAME: Final = re.compile(r"^[0-9a-f]{64}\.jpg$")
_EXPORT_NAME: Final = re.compile(r"^xianyu-[0-9a-f]{32}-r\d+-(?:all|screened)-v\d+-[0-9a-f]{64}\.(?:jsonl|csv)$")
_DATABASE_BATCH_SIZE: Final = 1
_EXPORT_REFERENCE_QUERY: Final = "SELECT 1 FROM export_record WHERE relative_name = ? LIMIT 1"
_IMAGE_REFERENCE_QUERY: Final = "SELECT 1 FROM item_image WHERE cached_name = ? LIMIT 1"


@dataclass(frozen=True, slots=True)
class RetentionCleanupResult:
    """一次启动维护实际清理的数据库记录与孤儿文件计数。"""

    database: CleanupResult
    exports_deleted: int
    images_deleted: int
    file_failures: int

    @property
    def changed(self) -> bool:
        """存在任何成功删除的记录或文件时返回真。"""
        return any(
            (
                self.database.jobs_deleted,
                self.database.catalog_items_deleted,
                self.database.sellers_deleted,
                self.exports_deleted,
                self.images_deleted,
            )
        )


class RetentionCleanupCancelled(RuntimeError):
    """表示运行时停止请求已中止剩余本地维护步骤。"""


def run_retention_cleanup(
    connection: sqlite3.Connection,
    *,
    exports_dir: Path,
    images_dir: Path,
    keep_lease_alive: Callable[[], None],
    transaction_guard: Callable[[sqlite3.Connection], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    now: datetime | None = None,
) -> RetentionCleanupResult:
    """在唯一 worker 租约内清理 30 天前终态快照及其生成文件。"""
    return _drain_cleanup_steps(
        _retention_cleanup_steps(
            connection,
            exports_dir=exports_dir,
            images_dir=images_dir,
            keep_lease_alive=keep_lease_alive,
            transaction_guard=transaction_guard,
            should_stop=should_stop or (lambda: False),
            now=now,
        )
    )


def _retention_cleanup_steps(
    connection: sqlite3.Connection,
    *,
    exports_dir: Path,
    images_dir: Path,
    keep_lease_alive: Callable[[], None],
    transaction_guard: Callable[[sqlite3.Connection], None] | None,
    should_stop: Callable[[], bool],
    now: datetime | None,
) -> Generator[None, None, RetentionCleanupResult]:
    current_time = _ensure_utc(now)
    cutoff = current_time - timedelta(days=DEFAULT_SAFETY_POLICY.snapshot_retention_days)
    repository = ResearchRepository(connection)
    database = CleanupResult(jobs_deleted=0, catalog_items_deleted=0, sellers_deleted=0)
    while True:
        _raise_if_stopping(should_stop)
        keep_lease_alive()
        batch = repository.cleanup_expired_data(
            now=current_time,
            batch_size=_DATABASE_BATCH_SIZE,
            transaction_guard=transaction_guard,
        )
        database = CleanupResult(
            jobs_deleted=database.jobs_deleted + batch.jobs_deleted,
            catalog_items_deleted=database.catalog_items_deleted + batch.catalog_items_deleted,
            sellers_deleted=database.sellers_deleted + batch.sellers_deleted,
        )
        yield
        if not any((batch.jobs_deleted, batch.catalog_items_deleted, batch.sellers_deleted)):
            break
    exports_deleted, export_failures = yield from _remove_unreferenced_generated_files(
        connection,
        exports_dir,
        name_pattern=_EXPORT_NAME,
        reference_query=_EXPORT_REFERENCE_QUERY,
        orphan_cutoff=cutoff,
        keep_lease_alive=keep_lease_alive,
        transaction_guard=transaction_guard,
        should_stop=should_stop,
    )
    images_deleted, image_failures = yield from _remove_unreferenced_generated_files(
        connection,
        images_dir,
        name_pattern=_IMAGE_NAME,
        reference_query=_IMAGE_REFERENCE_QUERY,
        orphan_cutoff=cutoff,
        keep_lease_alive=keep_lease_alive,
        transaction_guard=transaction_guard,
        should_stop=should_stop,
    )
    return RetentionCleanupResult(
        database=database,
        exports_deleted=exports_deleted,
        images_deleted=images_deleted,
        file_failures=export_failures + image_failures,
    )


def _drain_cleanup_steps(
    steps: Generator[None, None, RetentionCleanupResult],
) -> RetentionCleanupResult:
    try:
        while True:
            result = _advance_cleanup(steps)
            if result is not None:
                return result
    finally:
        steps.close()


def _advance_cleanup(
    steps: Generator[None, None, RetentionCleanupResult],
) -> RetentionCleanupResult | None:
    try:
        next(steps)
    except StopIteration as completion:
        result = completion.value
        if not isinstance(result, RetentionCleanupResult):
            raise RuntimeError("保留维护未返回完整结果。") from None
        return result
    return None


def _remove_unreferenced_generated_files(
    connection: sqlite3.Connection,
    root: Path,
    *,
    name_pattern: re.Pattern[str],
    reference_query: str,
    orphan_cutoff: datetime,
    keep_lease_alive: Callable[[], None],
    transaction_guard: Callable[[sqlite3.Connection], None] | None,
    should_stop: Callable[[], bool],
) -> Generator[None, None, tuple[int, int]]:
    configured_root = Path(root)
    if not configured_root.is_absolute():
        return (0, 1)
    try:
        if _path_chain_contains_reparse(configured_root):
            return (0, 1)
        resolved_root = configured_root.resolve(strict=True)
        if not _same_lexical_path(configured_root, resolved_root):
            return (0, 1)
    except OSError:
        return (0, 1)

    deleted = 0
    failures = 0
    try:
        entries = configured_root.iterdir()
        for candidate in entries:
            _raise_if_stopping(should_stop)
            keep_lease_alive()
            removed, failed = _remove_generated_file(
                connection,
                candidate,
                configured_root=configured_root,
                resolved_root=resolved_root,
                name_pattern=name_pattern,
                reference_query=reference_query,
                orphan_cutoff=orphan_cutoff,
                transaction_guard=transaction_guard,
            )
            deleted += int(removed)
            failures += int(failed)
            yield
    except OSError:
        failures += 1
    return deleted, failures


def _raise_if_stopping(should_stop: Callable[[], bool]) -> None:
    if should_stop():
        raise RetentionCleanupCancelled("本地保留维护已按运行时停止请求中止。")


def _remove_generated_file(
    connection: sqlite3.Connection,
    candidate: Path,
    *,
    configured_root: Path,
    resolved_root: Path,
    name_pattern: re.Pattern[str],
    reference_query: str,
    orphan_cutoff: datetime,
    transaction_guard: Callable[[sqlite3.Connection], None] | None,
) -> tuple[bool, bool]:
    """只删除过期任务衍生文件或已经超过保留期的孤儿文件。"""
    try:
        if name_pattern.fullmatch(candidate.name) is None:
            return False, False
        if candidate.is_symlink() or _is_reparse_point(candidate) or not candidate.is_file():
            return False, True
        modified_at = datetime.fromtimestamp(candidate.lstat().st_mtime, tz=UTC)
        if modified_at >= orphan_cutoff:
            return False, False
        resolved_candidate = candidate.resolve(strict=True)
        if resolved_candidate.parent != resolved_root:
            return False, True
        if _path_chain_contains_reparse(configured_root) or not _same_lexical_path(
            configured_root,
            configured_root.resolve(strict=True),
        ):
            return False, True
        if connection.in_transaction:
            return False, True
        connection.execute("BEGIN IMMEDIATE")
        if transaction_guard is not None:
            transaction_guard(connection)
        if connection.execute(reference_query, (candidate.name,)).fetchone() is not None:
            connection.commit()
            return False, False
        if candidate.is_symlink() or _is_reparse_point(candidate) or not candidate.is_file():
            connection.rollback()
            return False, True
        if datetime.fromtimestamp(candidate.lstat().st_mtime, tz=UTC) >= orphan_cutoff:
            connection.rollback()
            return False, False
        if candidate.resolve(strict=True).parent != resolved_root:
            connection.rollback()
            return False, True
        if _path_chain_contains_reparse(configured_root) or not _same_lexical_path(
            configured_root,
            configured_root.resolve(strict=True),
        ):
            connection.rollback()
            return False, True
        candidate.unlink()
        connection.commit()
        return True, False
    except (OSError, sqlite3.Error):
        if connection.in_transaction:
            connection.rollback()
        return False, True
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise


def _ensure_utc(value: datetime | None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("维护时间必须包含时区。")
    return current.astimezone(UTC)


def _is_reparse_point(path: Path) -> bool:
    try:
        attributes = int(getattr(path.lstat(), "st_file_attributes", 0))
    except OSError:
        return True
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _path_chain_contains_reparse(path: Path) -> bool:
    return any(candidate.is_symlink() or _is_reparse_point(candidate) for candidate in (path, *path.parents))


def _same_lexical_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))
