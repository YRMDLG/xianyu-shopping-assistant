from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event as ThreadEvent
from typing import cast

import pytest

import xianyu_shopping_assistant.mcp_server as mcp_server_module
from xianyu_shopping_assistant.collector import ItemDetailCapture, SearchPageCapture
from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME, ConfigurationError, load_config
from xianyu_shopping_assistant.doctor import DoctorError, assert_lifecycle_idle, diagnose_database
from xianyu_shopping_assistant.enrichment import ImageFetchCapture, SellerProfileCapture
from xianyu_shopping_assistant.maintenance import run_retention_cleanup
from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.platform import PageSession
from xianyu_shopping_assistant.repository import CleanupResult, JobRecord, ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.runtime import RuntimeDependencies, create_runtime
from xianyu_shopping_assistant.safety import NavigationResponse, WorkerLeaseLostError
from xianyu_shopping_assistant.search import SearchPageContinuityProof
from xianyu_shopping_assistant.service import AssistantService
from xianyu_shopping_assistant.session import LoginOpenResult, LoginState
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import (
    LeaseSnapshot,
    WorkerFence,
    WorkerLeaseRepository,
)

NOW = datetime(2026, 7, 12, 6, 0, tzinfo=UTC)


class SavedLoginSession:
    def status(self) -> LoginState:
        return LoginState.SAVED

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        assert confirm is True
        return LoginOpenResult(opened=True, state=LoginState.SAVED, message="离线登录态已就绪。")


class NoCallPlatform:
    def __init__(self) -> None:
        self.closed = False

    async def fetch_search_page(
        self,
        *,
        keyword: str,
        page_number: int,
        cursor: str | None,
        continuity_proofs: tuple[SearchPageContinuityProof, ...] = (),
    ) -> NavigationResponse[SearchPageCapture]:
        del keyword, page_number, cursor, continuity_proofs
        raise AssertionError("启动维护不得访问搜索页面")

    async def fetch_item_detail(self, *, item_id: str) -> NavigationResponse[ItemDetailCapture]:
        del item_id
        raise AssertionError("启动维护不得访问商品详情")

    async def fetch_seller_profile(
        self,
        seller_id: str,
    ) -> NavigationResponse[SellerProfileCapture]:
        del seller_id
        raise AssertionError("启动维护不得访问卖家页面")

    async def aclose(self) -> None:
        self.closed = True


class FailingClosePlatform(NoCallPlatform):
    def __init__(self) -> None:
        super().__init__()
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        self.closed = True
        raise RuntimeError("离线平台关闭失败")


class NoCallImageFetcher:
    async def fetch(self, source_url: str) -> ImageFetchCapture:
        del source_url
        raise AssertionError("启动维护不得访问图片 CDN")


def test_retention_cleanup_removes_expired_records_and_only_unreferenced_generated_files(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    repository = ResearchRepository(connection)
    expired = _create_completed_job(repository, "旧研究", NOW - timedelta(days=45))
    recent = _create_completed_job(repository, "近期研究", NOW - timedelta(days=5))

    expired_export = _seed_export(connection, expired, "a" * 64)
    recent_export = _seed_export(connection, recent, "b" * 64)
    unique_expired_image = "c" * 64 + ".jpg"
    shared_image = "d" * 64 + ".jpg"
    _seed_cached_images(connection, expired, (unique_expired_image, shared_image), NOW - timedelta(days=45))
    _seed_cached_images(connection, recent, (shared_image,), NOW - timedelta(days=5))

    for name in (expired_export, recent_export):
        (config.paths.exports_dir / name).write_text("离线导出", encoding="utf-8")
    _set_modified_at(config.paths.exports_dir / expired_export, NOW - timedelta(days=45))
    orphan_export = f"xianyu-{'f' * 32}-r1-all-v1-{'e' * 64}.jsonl"
    orphan_export_path = config.paths.exports_dir / orphan_export
    orphan_export_path.write_text("孤儿导出", encoding="utf-8")
    _set_modified_at(orphan_export_path, NOW - timedelta(days=45))
    for name in (unique_expired_image, shared_image, "f" * 64 + ".jpg"):
        (config.paths.images_dir / name).write_bytes(b"jpeg")
    _set_modified_at(config.paths.images_dir / unique_expired_image, NOW - timedelta(days=45))
    _set_modified_at(config.paths.images_dir / ("f" * 64 + ".jpg"), NOW - timedelta(days=45))
    unknown_export = config.paths.exports_dir / "用户说明.txt"
    unknown_image = config.paths.images_dir / ".pending-image.tmp"
    unknown_export.write_text("保留", encoding="utf-8")
    unknown_image.write_bytes(b"temporary")

    result = run_retention_cleanup(
        connection,
        exports_dir=config.paths.exports_dir,
        images_dir=config.paths.images_dir,
        keep_lease_alive=lambda: None,
        now=NOW,
    )

    assert result.database.jobs_deleted == 1
    assert result.database.catalog_items_deleted == 1
    assert result.exports_deleted == 2
    assert result.images_deleted == 2
    assert result.file_failures == 0
    assert repository.get_job(expired.job_id) is None
    assert repository.get_job(recent.job_id) is not None
    assert not (config.paths.exports_dir / expired_export).exists()
    assert (config.paths.exports_dir / recent_export).is_file()
    assert not (config.paths.exports_dir / orphan_export).exists()
    assert not (config.paths.images_dir / unique_expired_image).exists()
    assert (config.paths.images_dir / shared_image).is_file()
    assert unknown_export.is_file()
    assert unknown_image.is_file()

    repeated = run_retention_cleanup(
        connection,
        exports_dir=config.paths.exports_dir,
        images_dir=config.paths.images_dir,
        keep_lease_alive=lambda: None,
        now=NOW,
    )
    assert repeated.database.jobs_deleted == 0
    assert repeated.exports_deleted == 0
    assert repeated.images_deleted == 0
    assert repeated.file_failures == 0
    connection.close()


def test_retention_cleanup_preserves_fresh_unreferenced_generated_files(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    fresh_export = config.paths.exports_dir / f"xianyu-{'a' * 32}-r1-all-v1-{'b' * 64}.jsonl"
    fresh_image = config.paths.images_dir / ("c" * 64 + ".jpg")
    fresh_export.write_text("刚发布、尚未提交审计的导出", encoding="utf-8")
    fresh_image.write_bytes("刚发布、尚未提交检查点的图片".encode())

    result = run_retention_cleanup(
        connection,
        exports_dir=config.paths.exports_dir,
        images_dir=config.paths.images_dir,
        keep_lease_alive=lambda: None,
        now=NOW,
    )

    assert result.exports_deleted == 0
    assert result.images_deleted == 0
    assert result.file_failures == 0
    assert fresh_export.is_file()
    assert fresh_image.is_file()
    connection.close()


def test_retention_cleanup_batches_all_expired_database_records(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    repository = ResearchRepository(connection)
    expired = tuple(
        _create_completed_job(repository, f"分批清理-{index}", NOW - timedelta(days=45, seconds=index))
        for index in range(21)
    )
    keepalive_calls = 0

    def record_keepalive() -> None:
        nonlocal keepalive_calls
        keepalive_calls += 1

    result = run_retention_cleanup(
        connection,
        exports_dir=config.paths.exports_dir,
        images_dir=config.paths.images_dir,
        keep_lease_alive=record_keepalive,
        now=NOW,
    )

    assert result.database.jobs_deleted == 21
    assert all(repository.get_job(job.job_id) is None for job in expired)
    assert keepalive_calls >= 4
    connection.close()


def test_retention_cleanup_stops_after_worker_fence_is_taken_over(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    takeover_connection = initialize_database(config.paths.database_path)
    repository = ResearchRepository(connection)
    for index in range(2):
        _create_completed_job(
            repository,
            f"租约接管-{index}",
            NOW - timedelta(days=45, seconds=index),
        )
    leases = WorkerLeaseRepository(connection)
    fence = leases.acquire_or_takeover("retention-worker", now=NOW).fence
    current_time = NOW
    keepalive_calls = 0

    def keep_lease_alive() -> None:
        nonlocal current_time, keepalive_calls
        keepalive_calls += 1
        if keepalive_calls == 2:
            current_time = NOW + timedelta(seconds=46)
            WorkerLeaseRepository(takeover_connection).acquire_or_takeover(
                "replacement-worker",
                now=current_time,
            )

    def guard_transaction(_connection: sqlite3.Connection) -> None:
        leases.heartbeat_in_transaction(fence, now=current_time)

    with pytest.raises(WorkerLeaseLostError):
        run_retention_cleanup(
            connection,
            exports_dir=config.paths.exports_dir,
            images_dir=config.paths.images_dir,
            keep_lease_alive=keep_lease_alive,
            transaction_guard=guard_transaction,
            now=NOW,
        )

    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1
    owner = connection.execute("SELECT owner_id FROM worker_lease WHERE lease_name = 'platform'").fetchone()
    assert owner is not None and str(owner["owner_id"]) == "replacement-worker"
    takeover_connection.close()
    connection.close()


def test_failed_expired_file_delete_is_retried_when_still_eligible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    expired = _create_completed_job(
        ResearchRepository(connection),
        "删除失败重试",
        NOW - timedelta(days=45),
    )
    relative_name = _seed_export(connection, expired, "d" * 64)
    target = config.paths.exports_dir / relative_name
    target.write_text("过期导出", encoding="utf-8")
    _set_modified_at(target, NOW - timedelta(days=45))
    real_unlink = Path.unlink
    attempts = 0

    def fail_once(path: Path, missing_ok: bool = False) -> None:
        nonlocal attempts
        if path == target and attempts == 0:
            attempts += 1
            raise PermissionError("离线模拟文件占用")
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_once)
    first = run_retention_cleanup(
        connection,
        exports_dir=config.paths.exports_dir,
        images_dir=config.paths.images_dir,
        keep_lease_alive=lambda: None,
        now=NOW,
    )
    second = run_retention_cleanup(
        connection,
        exports_dir=config.paths.exports_dir,
        images_dir=config.paths.images_dir,
        keep_lease_alive=lambda: None,
        now=NOW,
    )

    assert first.file_failures == 1
    assert target.is_file() is False
    assert second.exports_deleted == 1
    assert second.file_failures == 0
    connection.close()


def test_retention_cleanup_preserves_export_committed_by_concurrent_writer(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    recent = _create_completed_job(
        ResearchRepository(connection),
        "并发导出引用",
        NOW - timedelta(days=5),
    )
    digest = "9" * 64
    relative_name = f"xianyu-{recent.job_id}-r{recent.revision}-all-v1-{digest}.jsonl"
    target = config.paths.exports_dir / relative_name
    target.write_text("并发发布的离线导出", encoding="utf-8")
    _set_modified_at(target, NOW - timedelta(days=45))
    writer_holds_transaction = ThreadEvent()

    def commit_export_reference() -> None:
        writer = initialize_database(config.paths.database_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                """
                INSERT INTO export_record(job_id, format, relative_name, record_count, sha256, created_at)
                VALUES (?, 'jsonl', ?, 0, ?, ?)
                """,
                (
                    recent.job_id,
                    relative_name,
                    digest,
                    NOW.isoformat(timespec="milliseconds"),
                ),
            )
            writer_holds_transaction.set()
            time.sleep(0.05)
            writer.commit()
        finally:
            if writer.in_transaction:
                writer.rollback()
            writer.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer_future = executor.submit(commit_export_reference)
        assert writer_holds_transaction.wait(timeout=1)
        result = run_retention_cleanup(
            connection,
            exports_dir=config.paths.exports_dir,
            images_dir=config.paths.images_dir,
            keep_lease_alive=lambda: None,
            now=NOW,
        )
        writer_future.result(timeout=1)

    assert result.exports_deleted == 0
    assert target.is_file()
    assert (
        connection.execute(
            "SELECT count(*) FROM export_record WHERE relative_name = ?",
            (relative_name,),
        ).fetchone()[0]
        == 1
    )
    connection.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction 回归仅适用于 Windows")
def test_retention_cleanup_rejects_junction_in_runtime_path(tmp_path: Path) -> None:
    local_app_data = tmp_path / "local-app-data"
    external_root = tmp_path / "outside-runtime"
    local_app_data.mkdir()
    (external_root / "exports").mkdir(parents=True)
    (external_root / "images").mkdir()
    junction = local_app_data / APP_DIRECTORY_NAME
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(external_root)],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if created.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建目录 junction")

    outside_export = external_root / "exports" / f"xianyu-{'f' * 32}-r1-all-v1-{'e' * 64}.jsonl"
    outside_export.write_text("不得越界删除", encoding="utf-8")
    _set_modified_at(outside_export, NOW - timedelta(days=45))
    safe_connection = initialize_database(tmp_path / "safe.sqlite3")
    try:
        config = load_config({"LOCALAPPDATA": str(local_app_data)})
        assert config.paths.root == junction
        result = run_retention_cleanup(
            safe_connection,
            exports_dir=config.paths.exports_dir,
            images_dir=config.paths.images_dir,
            keep_lease_alive=lambda: None,
            now=NOW,
        )
        assert result.exports_deleted == 0
        assert result.images_deleted == 0
        assert result.file_failures == 2
        assert outside_export.is_file()
    finally:
        safe_connection.close()
        junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction 回归仅适用于 Windows")
def test_create_runtime_rejects_root_junction_before_external_database_or_file_changes(
    tmp_path: Path,
) -> None:
    local_app_data = tmp_path / "local-app-data"
    external_root = tmp_path / "outside-runtime"
    local_app_data.mkdir()
    for name in ("data", "logs", "exports", "images"):
        (external_root / name).mkdir(parents=True, exist_ok=True)
    external_connection = initialize_database(external_root / "data" / "research.sqlite3")
    expired = _create_completed_job(
        ResearchRepository(external_connection),
        "外部数据库不得清理",
        NOW - timedelta(days=45),
    )
    external_connection.close()
    outside_export = external_root / "exports" / f"xianyu-{'a' * 32}-r1-all-v1-{'b' * 64}.jsonl"
    outside_export.write_text("外部文件不得删除", encoding="utf-8")
    _set_modified_at(outside_export, NOW - timedelta(days=45))
    junction = local_app_data / APP_DIRECTORY_NAME
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(external_root)],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if created.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建目录 junction")

    platform = NoCallPlatform()
    try:
        config = load_config({"LOCALAPPDATA": str(local_app_data)})
        with pytest.raises(ConfigurationError, match="重解析点"):
            create_runtime(
                config,
                dependencies=RuntimeDependencies(
                    page_session=cast(PageSession, object()),
                    login_session=SavedLoginSession(),
                    platform=platform,
                    image_fetcher=NoCallImageFetcher(),
                    clock=lambda: NOW,
                ),
            )
        inspection = initialize_database(external_root / "data" / "research.sqlite3")
        try:
            assert ResearchRepository(inspection).get_job(expired.job_id) is not None
        finally:
            inspection.close()
        assert outside_export.is_file()
        assert (external_root / "logs" / "assistant.log").exists() is False
        assert platform.closed is False
    finally:
        junction.rmdir()


@pytest.mark.asyncio
async def test_runtime_runs_retention_cleanup_after_worker_lease_without_platform_access(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    seed_connection = initialize_database(config.paths.database_path)
    expired = _create_completed_job(
        ResearchRepository(seed_connection),
        "启动清理",
        NOW - timedelta(days=45),
    )
    seed_connection.close()
    platform = NoCallPlatform()

    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, object()),
            login_session=SavedLoginSession(),
            platform=platform,
            image_fetcher=NoCallImageFetcher(),
            clock=lambda: NOW,
        ),
    )
    inspection = initialize_database(config.paths.database_path)
    try:
        assert ResearchRepository(inspection).get_job(expired.job_id) is not None
        await runtime.start()
        for _ in range(1000):
            if ResearchRepository(inspection).get_job(expired.job_id) is None:
                break
            await asyncio.sleep(0.001)
        assert ResearchRepository(inspection).get_job(expired.job_id) is None
    finally:
        inspection.close()
        await runtime.stop()
    assert platform.closed is True


@pytest.mark.asyncio
async def test_runtime_throttles_maintenance_heartbeats_for_large_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    for index in range(200):
        (config.paths.images_dir / f"用户文件-{index}.txt").write_text("保留", encoding="utf-8")
    completion_marker = config.paths.images_dir / ("f" * 64 + ".jpg")
    completion_marker.write_bytes("过期孤儿图片".encode())
    _set_modified_at(completion_marker, NOW - timedelta(days=45))
    heartbeat_calls = 0
    real_heartbeat = WorkerLeaseRepository.heartbeat

    def count_heartbeat(
        repository: WorkerLeaseRepository,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> LeaseSnapshot:
        nonlocal heartbeat_calls
        heartbeat_calls += 1
        return real_heartbeat(repository, fence, now=now)

    monkeypatch.setattr(WorkerLeaseRepository, "heartbeat", count_heartbeat)
    platform = NoCallPlatform()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, object()),
            login_session=SavedLoginSession(),
            platform=platform,
            image_fetcher=NoCallImageFetcher(),
            clock=lambda: NOW,
            poll_interval_seconds=0.01,
        ),
    )

    try:
        await runtime.start()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10.0
        while completion_marker.exists() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert completion_marker.exists() is False
    finally:
        await runtime.stop()

    assert heartbeat_calls < 10
    assert len(tuple(config.paths.images_dir.iterdir())) == 200
    assert platform.closed is True


@pytest.mark.asyncio
async def test_runtime_closes_database_when_platform_close_fails(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    platform = FailingClosePlatform()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, object()),
            login_session=SavedLoginSession(),
            platform=platform,
            image_fetcher=NoCallImageFetcher(),
            clock=lambda: NOW,
        ),
    )

    await runtime.start()
    with pytest.raises(RuntimeError, match="离线平台关闭失败"):
        await runtime.stop()
    with pytest.raises(RuntimeError, match="离线平台关闭失败"):
        await runtime.stop()

    wal_path = config.paths.database_path.with_name(f"{config.paths.database_path.name}-wal")
    assert platform.closed is True
    assert platform.close_calls == 2
    assert not wal_path.exists() or wal_path.stat().st_size == 0
    assert diagnose_database(config.paths.database_path).active_operation is False


@pytest.mark.parametrize("attempt_status", ["reserved", "started"])
def test_doctor_blocks_every_unfinished_shortlist_refresh_attempt_after_budget_settles(
    tmp_path: Path,
    attempt_status: str,
) -> None:
    database_path = tmp_path / "research.sqlite3"
    connection = initialize_database(database_path)
    job = (
        ResearchRepository(connection)
        .create_or_reuse_job(
            ResearchRequest(original_keyword=f"刷新审计-{attempt_status}"),
            now=NOW,
        )
        .job
    )
    query_id = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0].query_id
    timestamp = NOW.isoformat(timespec="milliseconds")
    item_id = f"refresh-{attempt_status}"
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(job_id, item_id, first_query_id, first_seen_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (job.job_id, item_id, query_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, seller_status,
            requested_at, updated_at, availability_requested, availability_status
        ) VALUES (?, ?, 1, 1, 'succeeded', ?, ?, 1, 'pending')
        """,
        (job.job_id, item_id, timestamp, timestamp),
    )
    budget = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome
        ) VALUES (?, ?, 'detail', ?, ?, 'completed')
        """,
        (f"refresh-{attempt_status}", job.job_id, timestamp, timestamp),
    )
    assert budget.lastrowid is not None
    connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at
        ) VALUES (?, ?, ?, 1, ?, ?, ?)
        """,
        (
            job.job_id,
            item_id,
            budget.lastrowid,
            attempt_status,
            timestamp,
            timestamp if attempt_status == "started" else None,
        ),
    )
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()

    diagnosis = diagnose_database(database_path)

    assert diagnosis.inflight_budget_count == 0
    assert diagnosis.active_detail_attempt_count == 0
    assert diagnosis.active_seller_attempt_count == 0
    assert diagnosis.active_shortlist_refresh_attempt_count == 1
    assert diagnosis.collecting_availability_count == 0
    assert any("未收敛短名单在售刷新尝试：1" in line for line in diagnosis.lines())
    with pytest.raises(DoctorError, match="短名单在售刷新尝试"):
        assert_lifecycle_idle(database_path, now=NOW)


def test_doctor_blocks_collecting_shortlist_availability_without_an_active_attempt(tmp_path: Path) -> None:
    database_path = tmp_path / "research.sqlite3"
    connection = initialize_database(database_path)
    job = (
        ResearchRepository(connection)
        .create_or_reuse_job(
            ResearchRequest(original_keyword="刷新状态审计"),
            now=NOW,
        )
        .job
    )
    query_id = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0].query_id
    timestamp = NOW.isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('refresh-state', ?, ?)",
        (timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(job_id, item_id, first_query_id, first_seen_at, last_seen_at)
        VALUES (?, 'refresh-state', ?, ?, ?)
        """,
        (job.job_id, query_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, seller_status,
            requested_at, updated_at, availability_requested, availability_status
        ) VALUES (?, 'refresh-state', 1, 1, 'succeeded', ?, ?, 1, 'collecting')
        """,
        (job.job_id, timestamp, timestamp),
    )
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()

    diagnosis = diagnose_database(database_path)

    assert diagnosis.active_shortlist_refresh_attempt_count == 0
    assert diagnosis.collecting_availability_count == 1
    assert any("正在刷新短名单在售状态：1" in line for line in diagnosis.lines())
    with pytest.raises(DoctorError, match="短名单在售状态处于刷新中"):
        assert_lifecycle_idle(database_path, now=NOW)


@pytest.mark.asyncio
async def test_stdio_starts_while_retention_database_step_is_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    cleanup_calls = 0
    cleanup_started = ThreadEvent()
    release_cleanup = ThreadEvent()

    def cleanup_in_batches(
        _repository: ResearchRepository,
        *,
        now: datetime | None = None,
        batch_size: int | None = None,
        transaction_guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> CleanupResult:
        nonlocal cleanup_calls
        del now, transaction_guard
        assert batch_size == 1
        cleanup_calls += 1
        cleanup_started.set()
        assert release_cleanup.wait(timeout=2)
        return CleanupResult(jobs_deleted=0, catalog_items_deleted=0, sellers_deleted=0)

    monkeypatch.setattr(ResearchRepository, "cleanup_expired_data", cleanup_in_batches)
    platform = NoCallPlatform()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, object()),
            login_session=SavedLoginSession(),
            platform=platform,
            image_fetcher=NoCallImageFetcher(),
            clock=lambda: NOW,
            poll_interval_seconds=0.01,
        ),
    )
    server_started = asyncio.Event()
    release_server = asyncio.Event()

    class ProbeServer:
        async def run_stdio_async(self) -> None:
            server_started.set()
            await release_server.wait()

    def create_probe_server(_service: AssistantService) -> ProbeServer:
        return ProbeServer()

    monkeypatch.setattr(
        mcp_server_module,
        "create_mcp_server",
        create_probe_server,
    )
    runner = asyncio.create_task(mcp_server_module.run_runtime_stdio_async(runtime))
    try:
        for _ in range(1000):
            if cleanup_started.is_set():
                break
            await asyncio.sleep(0.001)
        assert cleanup_started.is_set()
        await asyncio.wait_for(server_started.wait(), timeout=1.0)
        assert cleanup_calls == 1
    finally:
        release_cleanup.set()
        release_server.set()
        await runner

    assert platform.closed is True


@pytest.mark.asyncio
async def test_runtime_waits_for_existing_worker_lease_before_retention_cleanup(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    lease_connection = initialize_database(config.paths.database_path)
    expired = _create_completed_job(
        ResearchRepository(lease_connection),
        "等待旧 worker",
        NOW - timedelta(days=45),
    )
    old_lease = WorkerLeaseRepository(lease_connection).acquire_or_takeover("old-worker", now=NOW)
    fresh_image = config.paths.images_dir / ("e" * 64 + ".jpg")
    fresh_image.write_bytes("旧 worker 已发布但尚未提交的图片".encode())
    platform = NoCallPlatform()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, object()),
            login_session=SavedLoginSession(),
            platform=platform,
            image_fetcher=NoCallImageFetcher(),
            clock=lambda: NOW,
            poll_interval_seconds=0.01,
        ),
    )

    await runtime.start()
    await asyncio.sleep(0.03)
    inspection = initialize_database(config.paths.database_path)
    try:
        assert ResearchRepository(inspection).get_job(expired.job_id) is not None
        assert fresh_image.is_file()
    finally:
        inspection.close()
        await runtime.stop()
        WorkerLeaseRepository(lease_connection).release(old_lease.fence, now=NOW)
        lease_connection.close()
    assert platform.closed is True


def _create_completed_job(
    repository: ResearchRepository,
    keyword: str,
    finished_at: datetime,
) -> JobRecord:
    created = repository.create_or_reuse_job(ResearchRequest(original_keyword=keyword), now=finished_at).job
    return repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        coverage_state="complete",
        now=finished_at,
    )


def _seed_export(connection: sqlite3.Connection, job: JobRecord, digest: str) -> str:
    assert job.finished_at is not None
    relative_name = f"xianyu-{job.job_id}-r{job.revision}-all-v1-{digest}.jsonl"
    connection.execute(
        """
        INSERT INTO export_record(job_id, format, relative_name, record_count, sha256, created_at)
        VALUES (?, 'jsonl', ?, 0, ?, ?)
        """,
        (job.job_id, relative_name, digest, job.finished_at.isoformat(timespec="milliseconds")),
    )
    return relative_name


def _seed_cached_images(
    connection: sqlite3.Connection,
    job: JobRecord,
    cached_names: tuple[str, ...],
    observed_at: datetime,
) -> None:
    query_id = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0].query_id
    item_id = f"item-{job.job_id}"
    timestamp = observed_at.isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job.job_id, item_id, query_id, timestamp, timestamp),
    )
    budget = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at, outcome
        ) VALUES (?, ?, 'detail', ?, ?, 'completed')
        """,
        (f"detail-{job.job_id}", job.job_id, timestamp, timestamp),
    )
    assert budget.lastrowid is not None
    attempt = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job.job_id, item_id, budget.lastrowid, timestamp, timestamp, timestamp),
    )
    assert attempt.lastrowid is not None
    detail = connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, collected_at, title, price_cents,
            description, interaction_metrics_json, detail_snapshot_json
        ) VALUES (?, ?, ?, ?, '离线商品', 100, '离线描述', '{}', '{}')
        """,
        (job.job_id, item_id, attempt.lastrowid, timestamp),
    )
    assert detail.lastrowid is not None
    for position, cached_name in enumerate(cached_names, start=1):
        digest = cached_name.removesuffix(".jpg")
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, mime_type, byte_size, width, height, sha256, cached_name, collected_at
            ) VALUES (?, ?, ?, ?, ?, 'gw.alicdn.com', 'cached', 'image/jpeg', 4, 1, 1, ?, ?, ?)
            """,
            (
                detail.lastrowid,
                job.job_id,
                item_id,
                position,
                f"https://gw.alicdn.com/{job.job_id}-{position}.jpg",
                digest,
                cached_name,
                timestamp,
            ),
        )


def _set_modified_at(path: Path, modified_at: datetime) -> None:
    timestamp = modified_at.timestamp()
    os.utime(path, (timestamp, timestamp))
