from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, StopReason, TaskState
from xianyu_shopping_assistant.repository import (
    ITEM_NOT_REDISCOVERED_LABEL,
    CandidateSnapshotChangedError,
    RepositoryError,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.storage import initialize_database


@pytest.fixture
def repository(tmp_path: Path) -> Iterator[tuple[ResearchRepository, sqlite3.Connection, Path]]:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    try:
        yield ResearchRepository(connection), connection, config.paths.encrypted_session_path
    finally:
        connection.close()


def test_create_preserves_original_keyword_and_reuses_normalized_request(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    request = ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        requirement="  成色好   无维修  ",
        exclude_terms=("配件", "求购", "维修", "租赁"),
    )

    created = repo.create_or_reuse_job(request, now=now)
    repeated = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7sPRO12+256",
            alias_keyword="小米 7S Pro 12+256",
            requirement="成色好 无维修",
            exclude_terms=("租赁", "维修", "求购", "配件"),
        ),
        now=now + timedelta(minutes=9),
    )

    assert created.reused is False
    assert repeated.reused is True
    assert repeated.job.job_id == created.job.job_id
    assert repeated.job.cache_reused is True
    assert (created.job.revision, repeated.job.revision) == (0, 0)
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1
    queries = repo.get_query_checkpoints(created.job.job_id)
    assert [(query.position, query.keyword) for query in queries] == [
        (1, "小米7sPRO12+256"),
        (2, "小米 7S Pro 12+256"),
    ]
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0

    different_platform_keyword = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7spro12+256",
            alias_keyword="小米 7s pro 12+256",
            requirement="成色好 无维修",
            exclude_terms=("租赁", "维修", "求购", "配件"),
        ),
        now=now + timedelta(minutes=1),
    )
    assert different_platform_keyword.reused is False
    assert different_platform_keyword.job.job_id != created.job.job_id
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2

    cancelled_request = ResearchRequest(original_keyword="取消后缓存")
    cancelled_created = repo.create_or_reuse_job(cancelled_request, now=now).job
    repo.cancel_job(cancelled_created.job_id, now=now)
    cancelled_reused = repo.create_or_reuse_job(cancelled_request, now=now + timedelta(minutes=1))
    assert cancelled_reused.reused is True
    assert cancelled_reused.job.job_id == cancelled_created.job_id
    assert cancelled_reused.job.state is TaskState.CANCELLED

    failed_request = ResearchRequest(original_keyword="失败后缓存")
    failed_created = repo.create_or_reuse_job(failed_request, now=now).job
    repo.compare_and_set_job_state(
        failed_created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=failed_created.revision,
        target_state=TaskState.FAILED,
        now=now,
    )
    failed_reused = repo.create_or_reuse_job(failed_request, now=now + timedelta(minutes=1))
    assert failed_reused.reused is True
    assert failed_reused.job.job_id == failed_created.job_id
    assert failed_reused.job.state is TaskState.FAILED


def test_active_job_is_reused_after_cache_ttl(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    request = ResearchRequest(original_keyword="长时间活动任务")

    created = repo.create_or_reuse_job(request, now=created_at)
    repeated = repo.create_or_reuse_job(request, now=created_at + timedelta(days=2))

    assert repeated.reused is True
    assert repeated.job.job_id == created.job.job_id
    assert repeated.job.state is TaskState.QUEUED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1


def test_long_running_job_is_reused_for_ten_minutes_after_finishing(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    finished_at = created_at + timedelta(days=2)
    request = ResearchRequest(original_keyword="长任务刚完成")
    created = repo.create_or_reuse_job(request, now=created_at).job
    finished = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=finished_at,
    )

    repeated = repo.create_or_reuse_job(request, now=finished_at + timedelta(minutes=9))

    assert finished.finished_at == finished_at
    assert repeated.reused is True
    assert repeated.job.job_id == created.job_id
    assert repeated.job.state is TaskState.COMPLETED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1


def test_terminal_job_is_not_reused_after_finished_cache_ttl(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    finished_at = created_at + timedelta(days=2)
    request = ResearchRequest(original_keyword="已完成缓存过期")
    created = repo.create_or_reuse_job(request, now=created_at).job
    repo.cancel_job(created.job_id, now=finished_at)

    repeated = repo.create_or_reuse_job(request, now=finished_at + timedelta(minutes=11))

    assert repeated.reused is False
    assert repeated.job.job_id != created.job_id
    assert repeated.job.state is TaskState.QUEUED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2


def test_terminal_job_without_finished_at_is_not_reused(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    request = ResearchRequest(original_keyword="终态缺少完成时间")
    created = repo.create_or_reuse_job(request, now=created_at).job
    repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.FAILED,
        now=created_at + timedelta(minutes=1),
    )
    connection.execute(
        "UPDATE research_job SET finished_at = NULL WHERE job_id = ?",
        (created.job_id,),
    )
    connection.commit()

    repeated = repo.create_or_reuse_job(request, now=created_at + timedelta(minutes=2))

    assert repeated.reused is False
    assert repeated.job.job_id != created.job_id
    assert repeated.job.state is TaskState.QUEUED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2


def test_get_research_request_validates_identity_and_query_sequence(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    created = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7sPRO12+256",
            alias_keyword="小米 7S Pro 12+256",
            exclude_terms=("求购", "配件"),
        ),
        now=now,
    ).job

    restored = repo.get_research_request(created.job_id)
    assert restored.original_keyword == "小米7sPRO12+256"
    assert restored.query_keywords == ("小米7sPRO12+256", "小米 7S Pro 12+256")
    original_json = str(
        connection.execute(
            "SELECT requirement_json FROM research_job WHERE job_id = ?",
            (created.job_id,),
        ).fetchone()[0]
    )
    tampered = json.loads(original_json)
    tampered["exclude_terms"] = ["篡改"]
    connection.execute(
        "UPDATE research_job SET requirement_json = ? WHERE job_id = ?",
        (
            json.dumps(tampered, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            created.job_id,
        ),
    )

    with pytest.raises(RepositoryError, match="完整性"):
        repo.get_research_request(created.job_id)

    connection.execute(
        "UPDATE research_job SET requirement_json = ? WHERE job_id = ?",
        (original_json, created.job_id),
    )
    connection.execute(
        "DELETE FROM query_variant WHERE job_id = ? AND position = 2",
        (created.job_id,),
    )
    with pytest.raises(RepositoryError, match="查询关键词"):
        repo.get_research_request(created.job_id)


def test_concurrent_equal_requests_create_one_job(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initialize_database(config.paths.database_path).close()
    request = ResearchRequest(original_keyword="小米7sPRO12+256")
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)

    barrier = Barrier(8)

    def create_once(_: int) -> tuple[str, bool]:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            result = ResearchRepository(connection).create_or_reuse_job(request, now=now)
            return result.job.job_id, result.reused
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(create_once, range(8)))

    assert len({job_id for job_id, _ in results}) == 1
    assert [reused for _, reused in results].count(False) == 1
    assert [reused for _, reused in results].count(True) == 7


def test_job_and_candidate_cursors_traverse_complete_datasets(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    base_time = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job_ids: list[str] = []
    for index in range(55):
        result = repo.create_or_reuse_job(
            ResearchRequest(original_keyword=f"测试商品 {index:02d}"),
            now=base_time + timedelta(seconds=index),
        )
        job_ids.append(result.job.job_id)

    first_job_page = repo.list_jobs(limit=17)
    added_after_first_page = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="分页后回填旧任务"),
        now=base_time - timedelta(days=1),
    ).job
    seen_jobs = [job.job_id for job in first_job_page.items]
    cursor = first_job_page.next_cursor
    while True:
        page = repo.list_jobs(cursor=cursor, limit=17)
        seen_jobs.extend(job.job_id for job in page.items)
        cursor = page.next_cursor
        if cursor is None:
            assert page.has_more is False
            break
    assert len(seen_jobs) == len(set(seen_jobs)) == 55
    assert set(seen_jobs) == set(job_ids)
    assert added_after_first_page.job_id not in seen_jobs

    candidate_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="候选分页测试"),
        now=base_time + timedelta(hours=1),
    ).job
    candidate_job = repo.compare_and_set_job_state(
        candidate_job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=candidate_job.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=base_time + timedelta(hours=1),
    )
    query_id = repo.get_query_checkpoints(candidate_job.job_id)[0].query_id
    for index in range(123):
        item_id = f"item-{index:03d}"
        timestamp = (base_time + timedelta(microseconds=index)).isoformat(timespec="milliseconds")
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                candidate_job.job_id,
                item_id,
                query_id,
                "relevant" if index % 2 == 0 else "uncertain",
                timestamp,
                timestamp,
            ),
        )

    first_candidate_page = repo.list_candidates(candidate_job.job_id, limit=50)
    assert first_candidate_page.next_cursor is not None
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('item-new', ?, ?)",
        (base_time.isoformat(), base_time.isoformat()),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, 'item-new', ?, 'relevant', ?, ?)
        """,
        (candidate_job.job_id, query_id, base_time.isoformat(), base_time.isoformat()),
    )

    seen_candidates = [candidate.item_id for candidate in first_candidate_page.items]
    candidate_cursor = first_candidate_page.next_cursor
    while True:
        page = repo.list_candidates(candidate_job.job_id, cursor=candidate_cursor, limit=50)
        seen_candidates.extend(candidate.item_id for candidate in page.items)
        candidate_cursor = page.next_cursor
        if candidate_cursor is None:
            assert page.total == 123
            break
    assert len(seen_candidates) == len(set(seen_candidates)) == 123
    assert seen_candidates == sorted(seen_candidates)
    assert "item-new" not in seen_candidates
    assert repo.list_candidates(candidate_job.job_id, relevance="relevant").total == 63

    other_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="另一个任务"),
        now=base_time + timedelta(hours=2),
    ).job
    other_job = repo.compare_and_set_job_state(
        other_job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=other_job.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=base_time + timedelta(hours=2),
    )
    first_page = repo.list_candidates(candidate_job.job_id, limit=1)
    assert first_page.next_cursor is not None
    with pytest.raises(RepositoryError, match="不属于"):
        repo.list_candidates(other_job.job_id, cursor=first_page.next_cursor)
    stale_cursor = first_page.next_cursor
    repo.compare_and_set_job_state(
        candidate_job.job_id,
        expected_state=TaskState.AWAITING_SHORTLIST,
        expected_revision=candidate_job.revision,
        target_state=TaskState.ENRICHING,
    )
    with pytest.raises(RepositoryError, match="数据已变化"):
        repo.list_candidates(candidate_job.job_id, cursor=stale_cursor)
    with pytest.raises(RepositoryError, match="游标"):
        repo.list_jobs(cursor="not-a-valid-cursor")


def test_candidate_scan_proof_persists_exact_fifty_item_cursor_chain(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 8, 0, tzinfo=UTC)
    created = repo.create_or_reuse_job(ResearchRequest(original_keyword="完整候选扫描"), now=now).job
    job = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=now,
    )
    query_id = repo.get_query_checkpoints(job.job_id)[0].query_id
    for index in range(55):
        item_id = "best-late" if index == 50 else f"scan-{index:02d}"
        timestamp = (now + timedelta(milliseconds=index)).isoformat(timespec="milliseconds")
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                score, rank_position, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, 'succeeded', ?, ?, ?, ?)
            """,
            (
                job.job_id,
                item_id,
                query_id,
                "uncertain" if index % 7 == 0 else "relevant",
                100.0 if item_id == "best-late" else float(index),
                1 if item_id == "best-late" else index + 2,
                timestamp,
                timestamp,
            ),
        )
    connection.execute(
        """
        UPDATE research_job
        SET analysis_version = ?, analysis_revision = revision
        WHERE job_id = ?
        """,
        (CURRENT_ANALYSIS_VERSION, job.job_id),
    )
    connection.commit()

    first = repo.list_candidates(job.job_id, limit=50, relevance="all", order_by="stable")
    assert first.has_more is True and first.next_cursor is not None
    assert "best-late" not in {candidate.item_id for candidate in first.items}
    first_proof = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=job.revision,
        expected_total=first.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in first.items),
        next_cursor=first.next_cursor,
        has_more=first.has_more,
        now=now,
    )
    assert first_proof.processed_unique == 50
    assert first_proof.page_count == 1
    assert first_proof.complete is False
    assert first_proof.next_cursor == first.next_cursor

    second = repo.list_candidates(
        job.job_id,
        cursor=first_proof.next_cursor,
        limit=50,
        relevance="all",
        order_by="stable",
    )
    assert len(second.items) == 5
    assert "best-late" in {candidate.item_id for candidate in second.items}
    final_proof = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=job.revision,
        expected_total=second.total,
        cursor=first_proof.next_cursor,
        item_ids=tuple(candidate.item_id for candidate in second.items),
        next_cursor=second.next_cursor,
        has_more=second.has_more,
        now=now + timedelta(seconds=1),
    )

    assert final_proof.complete is True
    assert final_proof.processed_unique == final_proof.expected_total == 55
    assert final_proof.page_count == 2
    assert final_proof.next_cursor is None
    assert final_proof.completed_at == now + timedelta(seconds=1)
    assert repo.get_candidate_scan(job.job_id) == final_proof
    stored_ids = [
        str(row["item_id"])
        for row in connection.execute(
            "SELECT item_id FROM candidate_scan_item WHERE job_id = ? ORDER BY ordinal",
            (job.job_id,),
        )
    ]
    assert stored_ids == [candidate.item_id for candidate in (*first.items, *second.items)]
    assert len(stored_ids) == len(set(stored_ids)) == 55

    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (
            "scan-new",
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
        ),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            score, rank_position, first_seen_at, last_seen_at
        ) VALUES (?, 'scan-new', ?, 'relevant', 'succeeded', 50.0, 56, ?, ?)
        """,
        (
            job.job_id,
            query_id,
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
        ),
    )
    connection.execute(
        """
        UPDATE research_job
        SET revision = revision + 1, analysis_version = ?, analysis_revision = revision + 1
        WHERE job_id = ?
        """,
        (CURRENT_ANALYSIS_VERSION, job.job_id),
    )
    connection.commit()
    changed_job = repo.get_job(job.job_id)
    assert changed_job is not None
    assert changed_job.revision == job.revision + 1
    changed_first = repo.list_candidates(job.job_id, limit=50, relevance="all", order_by="stable")
    assert changed_first.total == 56

    restarted = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=changed_job.revision,
        expected_total=changed_first.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in changed_first.items),
        next_cursor=changed_first.next_cursor,
        has_more=changed_first.has_more,
        now=now + timedelta(seconds=3),
    )
    assert restarted.complete is False
    assert restarted.processed_unique == 50
    assert restarted.page_count == 1
    assert restarted.snapshot_revision == changed_job.revision
    assert restarted.expected_total == 56
    assert restarted.started_at == now + timedelta(seconds=3)
    assert restarted.completed_at is None
    restarted_ids = [
        str(row["item_id"])
        for row in connection.execute(
            "SELECT item_id FROM candidate_scan_item WHERE job_id = ? ORDER BY ordinal",
            (job.job_id,),
        )
    ]
    assert restarted_ids == [candidate.item_id for candidate in changed_first.items]

    changed_second = repo.list_candidates(
        job.job_id,
        cursor=restarted.next_cursor,
        limit=50,
        relevance="all",
        order_by="stable",
    )
    assert len(changed_second.items) == 6
    assert "scan-new" in {candidate.item_id for candidate in changed_second.items}

    rebuilt = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=changed_job.revision,
        expected_total=changed_second.total,
        cursor=restarted.next_cursor,
        item_ids=tuple(candidate.item_id for candidate in changed_second.items),
        next_cursor=changed_second.next_cursor,
        has_more=changed_second.has_more,
        now=now + timedelta(seconds=4),
    )
    assert rebuilt.complete is True
    assert rebuilt.processed_unique == rebuilt.expected_total == 56
    connection.execute(
        "UPDATE candidate_scan SET shortlist_bound_at = ? WHERE job_id = ?",
        ((now + timedelta(seconds=5)).isoformat(timespec="milliseconds"), job.job_id),
    )
    connection.commit()
    with pytest.raises(RepositoryError, match="已绑定短名单"):
        repo.record_candidate_scan_page(
            job.job_id,
            snapshot_revision=changed_job.revision,
            expected_total=changed_first.total,
            cursor=None,
            item_ids=tuple(candidate.item_id for candidate in changed_first.items),
            next_cursor=changed_first.next_cursor,
            has_more=changed_first.has_more,
            now=now + timedelta(seconds=6),
        )

    with pytest.raises(CandidateSnapshotChangedError, match="数据已变化"):
        repo.list_candidates(job.job_id, cursor=first.next_cursor, limit=50)


def test_checkpoints_use_compare_and_set_and_risk_pause_cannot_self_resume(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(ResearchRequest(original_keyword="检查点"), now=now).job

    collecting = repo.compare_and_set_job_state(
        job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=job.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        now=now,
        coverage_state="collecting",
    )
    assert collecting.state is TaskState.COLLECTING_SEARCH
    with pytest.raises(RepositoryError, match="200 页"):
        repo.update_query_checkpoint(
            job.job_id,
            1,
            expected_job_revision=collecting.revision,
            expected_query_revision=0,
            state="partial",
            coverage_state="partial",
            page_count=201,
            raw_item_count=201,
            unique_item_count=201,
            relevant_item_count=0,
            stop_reason=StopReason.PAGE_CAP,
            now=now + timedelta(seconds=1),
        )
    with pytest.raises(RepositoryError, match="计数关系"):
        repo.update_query_checkpoint(
            job.job_id,
            1,
            expected_job_revision=collecting.revision,
            expected_query_revision=0,
            state="partial",
            coverage_state="partial",
            page_count=0,
            raw_item_count=1,
            unique_item_count=2,
            relevant_item_count=0,
            stop_reason=StopReason.PARSE_ERROR,
            now=now + timedelta(seconds=2),
        )
    with pytest.raises(RepositoryError, match="自然结束"):
        repo.update_query_checkpoint(
            job.job_id,
            1,
            expected_job_revision=collecting.revision,
            expected_query_revision=0,
            state="completed",
            coverage_state="not_started",
            page_count=0,
            raw_item_count=0,
            unique_item_count=0,
            relevant_item_count=0,
            now=now + timedelta(seconds=3),
        )
    query = repo.update_query_checkpoint(
        job.job_id,
        1,
        expected_job_revision=collecting.revision,
        expected_query_revision=0,
        state="partial",
        coverage_state="partial",
        page_count=0,
        raw_item_count=0,
        unique_item_count=0,
        relevant_item_count=0,
        stop_reason=StopReason.RISK_DETECTED,
        now=now + timedelta(minutes=1),
    )
    assert (query.page_count, query.unique_item_count, query.stop_reason) == (
        0,
        0,
        StopReason.RISK_DETECTED,
    )
    assert query.revision == 1

    with pytest.raises(RepositoryError, match="状态已变化"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=job.revision,
            target_state=TaskState.COLLECTING_DETAILS,
        )
    with pytest.raises(RepositoryError, match="安全闸门"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.COLLECTING_SEARCH,
            expected_revision=collecting.revision,
            target_state=TaskState.WAITING_BUDGET,
        )
    with pytest.raises(RepositoryError, match="安全闸门"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.COLLECTING_SEARCH,
            expected_revision=collecting.revision + 1,
            target_state=TaskState.PAUSED_RISK,
            pause_reason="检测到挑战页",
            now=now + timedelta(minutes=1),
        )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'paused_risk', blocked_from_state = 'collecting_search',
            pause_reason = '检测到挑战页', revision = revision + 1
        WHERE job_id = ?
        """,
        (job.job_id,),
    )
    paused = repo.get_job(job.job_id)
    assert paused is not None
    assert paused.state is TaskState.PAUSED_RISK
    with pytest.raises(RepositoryError, match="诊断流程"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.PAUSED_RISK,
            expected_revision=paused.revision,
            target_state=TaskState.COLLECTING_SEARCH,
        )
    cancelled = repo.cancel_job(job.job_id, now=now + timedelta(minutes=2))
    assert cancelled.state is TaskState.CANCELLED
    assert cancelled.cancel_requested is True


@pytest.mark.parametrize(
    ("state", "blocked_from_state", "resume_offset"),
    [
        (TaskState.WAITING_BUDGET, "collecting_search", timedelta(hours=1)),
        (TaskState.PAUSED_LOGIN, "queued", None),
        (TaskState.PAUSED_RISK, "queued", None),
        (TaskState.COLLECTING_DETAILS, None, None),
        (TaskState.FAILED, None, None),
        (TaskState.CANCELLED, None, None),
    ],
)
def test_candidates_remain_local_readable_during_safety_managed_states(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
    state: TaskState,
    blocked_from_state: str | None,
    resume_offset: timedelta | None,
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword=f"暂停本地读取-{state.value}"),
        now=now,
    ).job
    query_id = repo.get_query_checkpoints(job.job_id)[0].query_id
    timestamp = now.isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (f"item-{state.value}", timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', ?, ?)
        """,
        (job.job_id, f"item-{state.value}", query_id, timestamp, timestamp),
    )
    resume_at = None if resume_offset is None else (now + resume_offset).isoformat(timespec="milliseconds")
    connection.execute(
        """
        UPDATE research_job
        SET state = ?, blocked_from_state = ?, resume_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (state.value, blocked_from_state, resume_at, job.job_id),
    )
    budget_events_before = int(connection.execute("SELECT count(*) FROM budget_event").fetchone()[0])

    page = repo.list_candidates(job.job_id)

    assert page.total == 1
    assert [candidate.item_id for candidate in page.items] == [f"item-{state.value}"]
    assert int(connection.execute("SELECT count(*) FROM budget_event").fetchone()[0]) == budget_events_before


def test_two_connections_cannot_commit_the_same_revision(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initial_connection = initialize_database(config.paths.database_path)
    try:
        job = (
            ResearchRepository(initial_connection)
            .create_or_reuse_job(
                ResearchRequest(original_keyword="CAS 并发"),
                now=datetime(2026, 7, 11, 6, 0, tzinfo=UTC),
            )
            .job
        )
    finally:
        initial_connection.close()
    barrier = Barrier(2)

    def transition(target_state: TaskState) -> str:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            try:
                ResearchRepository(connection).compare_and_set_job_state(
                    job.job_id,
                    expected_state=TaskState.QUEUED,
                    expected_revision=job.revision,
                    target_state=target_state,
                )
                return "成功"
            except RepositoryError:
                return "冲突"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                transition,
                (TaskState.COLLECTING_SEARCH, TaskState.COLLECTING_DETAILS),
            )
        )
    assert sorted(results) == ["冲突", "成功"]
    final_connection = initialize_database(config.paths.database_path)
    try:
        final_job = ResearchRepository(final_connection).get_job(job.job_id)
        assert final_job is not None
        assert final_job.revision == 1
    finally:
        final_connection.close()


def test_two_connections_cannot_overwrite_the_same_query_checkpoint(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initial_connection = initialize_database(config.paths.database_path)
    try:
        initial_repo = ResearchRepository(initial_connection)
        job = initial_repo.create_or_reuse_job(
            ResearchRequest(original_keyword="查询 CAS"),
            now=datetime(2026, 7, 11, 6, 0, tzinfo=UTC),
        ).job
        job = initial_repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=job.revision,
            target_state=TaskState.COLLECTING_SEARCH,
        )
        query = initial_repo.get_query_checkpoints(job.job_id)[0]
    finally:
        initial_connection.close()
    barrier = Barrier(2)

    def update(_: int) -> str:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            try:
                ResearchRepository(connection).update_query_checkpoint(
                    job.job_id,
                    1,
                    expected_job_revision=job.revision,
                    expected_query_revision=query.revision,
                    state="partial",
                    coverage_state="partial",
                    page_count=0,
                    raw_item_count=0,
                    unique_item_count=0,
                    relevant_item_count=0,
                    stop_reason=StopReason.FETCH_ERROR,
                )
                return "成功"
            except RepositoryError:
                return "冲突"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(update, (1, 2)))
    assert sorted(results) == ["冲突", "成功"]

    final_connection = initialize_database(config.paths.database_path)
    try:
        final_repo = ResearchRepository(final_connection)
        final_query = final_repo.get_query_checkpoints(job.job_id)[0]
        final_job = final_repo.get_job(job.job_id)
        assert final_query.revision == 1
        assert final_query.page_count == 0
        assert final_job is not None
        assert final_job.revision == job.revision + 1
        before_rollback = final_query
        with pytest.raises(RepositoryError, match="终态|已变化"):
            final_repo.update_query_checkpoint(
                job.job_id,
                1,
                expected_job_revision=job.revision,
                expected_query_revision=final_query.revision,
                state="partial",
                coverage_state="partial",
                page_count=0,
                raw_item_count=0,
                unique_item_count=0,
                relevant_item_count=0,
                stop_reason=StopReason.FETCH_ERROR,
            )
        assert final_repo.get_query_checkpoints(job.job_id)[0] == before_rollback
        assert final_repo.get_job(job.job_id) == final_job
    finally:
        final_connection.close()


def test_recording_observations_never_marks_missing_items_as_sold(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    first_seen = datetime(2026, 7, 1, tzinfo=UTC)
    replayed_older = first_seen - timedelta(days=1)
    seen_again = first_seen + timedelta(days=1)

    assert repo.record_observed_items(("item-a", "item-b"), observed_at=first_seen) == 2
    assert repo.record_observed_items(("item-b",), observed_at=seen_again) == 1
    assert repo.record_observed_items(("item-a",), observed_at=replayed_older) == 1

    rows = {
        str(row["item_id"]): (str(row["first_seen_at"]), str(row["last_seen_at"]))
        for row in connection.execute("SELECT item_id, first_seen_at, last_seen_at FROM catalog_item")
    }
    assert rows["item-a"] == (
        replayed_older.isoformat(timespec="milliseconds"),
        first_seen.isoformat(timespec="milliseconds"),
    )
    assert rows["item-b"] == (
        first_seen.isoformat(timespec="milliseconds"),
        seen_again.isoformat(timespec="milliseconds"),
    )
    assert ITEM_NOT_REDISCOVERED_LABEL == "未再次发现"


def test_cleanup_removes_only_expired_terminal_data_and_never_marks_sold(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, encrypted_session_path = repository
    old_time = datetime(2026, 1, 1, tzinfo=UTC)
    cleanup_time = old_time + timedelta(days=45)

    def create_in_state(keyword: str, state: TaskState) -> str:
        job = repo.create_or_reuse_job(ResearchRequest(original_keyword=keyword), now=old_time).job
        if state is TaskState.CANCELLED:
            return repo.cancel_job(job.job_id, now=old_time).job_id
        if state in {TaskState.WAITING_BUDGET, TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK}:
            blocked_from_state = "collecting_search" if state is TaskState.WAITING_BUDGET else "queued"
            resume_at = (
                (old_time + timedelta(hours=1)).isoformat(timespec="milliseconds")
                if state is TaskState.WAITING_BUDGET
                else None
            )
            connection.execute(
                """
                UPDATE research_job
                SET state = ?, blocked_from_state = ?, resume_at = ?, started_at = ?,
                    updated_at = ?, pause_reason = '保留中的本地状态',
                    revision = revision + 1
                WHERE job_id = ?
                """,
                (
                    state.value,
                    blocked_from_state,
                    resume_at,
                    old_time.isoformat(timespec="milliseconds"),
                    old_time.isoformat(timespec="milliseconds"),
                    job.job_id,
                ),
            )
            return job.job_id
        return repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=job.revision,
            target_state=state,
            now=old_time,
            pause_reason="保留中的本地状态" if state in {TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK} else None,
            coverage_state="partial" if state in {TaskState.PARTIAL, TaskState.FAILED} else None,
        ).job_id

    expired_job_ids = {
        state: create_in_state(f"旧终态-{state.value}", state)
        for state in (TaskState.COMPLETED, TaskState.PARTIAL, TaskState.FAILED, TaskState.CANCELLED)
    }
    active_job_ids = {
        TaskState.QUEUED: repo.create_or_reuse_job(
            ResearchRequest(original_keyword="旧排队任务"),
            now=old_time,
        ).job.job_id,
        **{
            state: create_in_state(f"旧非终态-{state.value}", state)
            for state in (TaskState.WAITING_BUDGET, TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK)
        },
    }
    incomplete_terminal_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="缺少完成时间的异常终态"),
        now=old_time,
    ).job
    connection.execute(
        "UPDATE research_job SET state = 'failed', finished_at = NULL WHERE job_id = ?",
        (incomplete_terminal_job.job_id,),
    )
    recent_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="近期任务"),
        now=cleanup_time - timedelta(days=5),
    ).job
    repo.compare_and_set_job_state(
        recent_job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=recent_job.revision,
        target_state=TaskState.COMPLETED,
        now=cleanup_time - timedelta(days=5),
        coverage_state="complete",
    )
    expired_completed_id = expired_job_ids[TaskState.COMPLETED]
    query_id = repo.get_query_checkpoints(expired_completed_id)[0].query_id
    old_timestamp = old_time.isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('old-item', ?, ?)",
        (old_timestamp, old_timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, 'old-item', ?, 'relevant', ?, ?)
        """,
        (expired_completed_id, query_id, old_timestamp, old_timestamp),
    )
    connection.execute(
        """
        INSERT INTO budget_event(reservation_id, job_id, navigation_kind, reserved_at)
        VALUES ('old-budget', ?, 'search', ?)
        """,
        (expired_completed_id, old_timestamp),
    )
    connection.execute(
        "INSERT INTO risk_event(job_id, event_kind, detected_at) VALUES (?, 'challenge', ?)",
        (expired_completed_id, old_timestamp),
    )
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'http_429', detected_at = ?, cleared_at = NULL,
            clear_confirmation = '等待人工确认', updated_at = ?
        WHERE singleton_id = 1
        """,
        (old_timestamp, old_timestamp),
    )
    risk_columns = (
        "singleton_id",
        "paused",
        "reason_code",
        "detected_at",
        "cleared_at",
        "clear_confirmation",
        "updated_at",
    )
    risk_before_row = connection.execute(
        f"SELECT {', '.join(risk_columns)} FROM risk_state WHERE singleton_id = 1"
    ).fetchone()
    assert risk_before_row is not None
    risk_before = tuple(risk_before_row[column] for column in risk_columns)
    encrypted_session_path.write_bytes(b"encrypted-login-state")

    result = repo.cleanup_expired_data(now=cleanup_time)

    assert result.jobs_deleted == 4
    assert result.catalog_items_deleted == 1
    assert all(repo.get_job(job_id) is None for job_id in expired_job_ids.values())
    assert all(repo.get_job(job_id) is not None for job_id in active_job_ids.values())
    assert repo.get_job(incomplete_terminal_job.job_id) is not None
    assert repo.get_job(recent_job.job_id) is not None
    assert connection.execute("SELECT job_id FROM budget_event").fetchone()[0] is None
    assert connection.execute("SELECT job_id FROM risk_event").fetchone()[0] is None
    risk_after_row = connection.execute(
        f"SELECT {', '.join(risk_columns)} FROM risk_state WHERE singleton_id = 1"
    ).fetchone()
    assert risk_after_row is not None
    assert tuple(risk_after_row[column] for column in risk_columns) == risk_before
    assert encrypted_session_path.read_bytes() == b"encrypted-login-state"
    research_columns = {str(row[1]).lower() for row in connection.execute("PRAGMA table_info(research_item)")}
    assert not {"sold", "is_sold", "listing_status", "delisted"} & research_columns
    assert ITEM_NOT_REDISCOVERED_LABEL == "未再次发现"
