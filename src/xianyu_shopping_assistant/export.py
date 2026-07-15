from __future__ import annotations

import csv
import json
import math
import os
import sqlite3
import stat
import tempfile
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME, normalize_allowed_image_url
from xianyu_shopping_assistant.effective_values import JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE
from xianyu_shopping_assistant.repository import RepositoryError, ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.snapshot_evidence import JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE
from xianyu_shopping_assistant.text_matching import normalize_rich_title_text

_EXPORT_SCHEMA_VERSION: Final = 5
_JOB_ID_LENGTH: Final = 32
_DIGEST_LENGTH: Final = 64
_MAX_LIST_EXCERPT_LENGTH: Final = 300
_MAX_SAFE_IMAGE_URL_LENGTH: Final = 4096
_EXPORTABLE_STATES: Final = frozenset(
    {
        "waiting_budget",
        "collecting_details",
        "awaiting_shortlist",
        "enriching",
        "completed",
        "partial",
        "paused_login",
        "paused_risk",
        "failed",
        "cancelled",
    }
)
_CSV_COLUMNS: Final = (
    "record_type",
    "schema_version",
    "job_id",
    "job_revision",
    "job_state",
    "coverage_state",
    "coverage_conclusion",
    "original_keyword",
    "include_excluded",
    "candidate_record_count",
    "research_request",
    "selection_profile_hash",
    "selection_profile_revision",
    "selection_profile",
    "query_variants",
    "search_pages",
    "item_id",
    "relevance",
    "exclusion_reason",
    "detail_status",
    "detail_selected",
    "detail_selection_reason",
    "detail_priority",
    "selection_evidence",
    "detail_signals",
    "score",
    "rank_position",
    "first_seen_at",
    "last_seen_at",
    "title",
    "price_cents",
    "initial_title",
    "initial_price_cents",
    "original_price_cents",
    "region",
    "thumbnail_url",
    "list_excerpt",
    "description",
    "condition_text",
    "published_at",
    "detail_availability_status",
    "public_comments",
    "interaction_metrics",
    "query_occurrences",
    "list_evidence",
    "partial_detail",
    "detail_attempts",
    "seller_id",
    "detail_seller_display_name",
    "detail_seller_public_metrics",
    "seller_display_name",
    "seller_public_metrics",
    "seller_collected_at",
    "seller_attempts",
    "availability_requested",
    "availability_enrichment_status",
    "availability_refresh_attempts",
    "availability_refresh_status",
    "availability_refresh_checked_at",
    "availability_refresh_title",
    "availability_refresh_price_cents",
    "availability_refresh_source",
    "shortlist",
    "images",
)
_FORMULA_PREFIXES: Final = frozenset("=+-@")
_INTERACTION_METRIC_KEYS: Final = frozenset({"view_count", "want_count", "collect_count"})
_SELLER_TEXT_METRIC_KEYS: Final = frozenset(
    {
        "credit_level",
        "seller_credit_level",
        "buyer_credit_level",
        "publish_city",
        "xianyu_summary",
        "zhima_level",
    }
)
_SELLER_COUNT_METRIC_KEYS: Final = frozenset({"sold_count", "follower_count", "item_count", "rating_count"})
_SELLER_SCALAR_METRIC_KEYS: Final = frozenset({"reply_ratio_24h", "reply_interval", "user_reg_day"})
_MAX_PUBLIC_METRIC_TEXT_LENGTH: Final = 200


class ExportFormat(StrEnum):
    """允许写入固定目录的两种数据集格式。"""

    JSONL = "jsonl"
    CSV = "csv"


class ExportError(RuntimeError):
    """表示导出无法安全完成。"""


class ExportInputError(ExportError, ValueError):
    """表示导出参数或任务状态无效。"""


class ExportPathError(ExportError):
    """表示固定导出目录或目标文件不满足安全约束。"""


@dataclass(frozen=True, slots=True)
class ExportResult:
    """已经提交到固定目录并写入审计表的导出结果。"""

    export_id: int
    job_id: str
    format: ExportFormat
    path: Path
    relative_name: str
    record_count: int
    sha256: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class _DatasetSnapshot:
    job_id: str
    job_revision: int
    records: tuple[dict[str, object], ...]


@dataclass(frozen=True, slots=True)
class _TemporaryExport:
    path: Path
    record_count: int
    sha256: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class _FileIdentity:
    device: int
    inode: int
    byte_size: int
    modified_ns: int


@dataclass(frozen=True, slots=True)
class _PublishedExport:
    path: Path
    identity: _FileIdentity
    job_id: str
    export_format: ExportFormat
    relative_name: str
    sha256: str


class DatasetExporter:
    """从一个 SQLite 快照生成不可变、可审计的数据集文件。"""

    def __init__(self, connection: sqlite3.Connection, exports_dir: Path) -> None:
        self._connection = connection
        self._configured_root = _validate_configured_root(exports_dir)
        self._root = self._configured_root.resolve(strict=True)

    def export(
        self,
        job_id: str,
        export_format: ExportFormat | str,
        *,
        include_excluded: bool = True,
        now: datetime | None = None,
    ) -> ExportResult:
        """以固定文件名导出一次一致的数据库快照，且不接受任意路径。"""
        normalized_job_id = _validate_job_id(job_id)
        normalized_format = _validate_format(export_format)
        if type(include_excluded) is not bool:
            raise ExportInputError("是否包含排除项必须是布尔值。")
        created_at = _ensure_utc(now)
        if self._connection.in_transaction:
            raise ExportError("导出不能嵌套在未完成的数据库事务中。")

        temporary: _TemporaryExport | None = None
        published: _PublishedExport | None = None
        content_digest: str | None = None
        record_count = 0
        try:
            self._connection.execute("BEGIN")
            total_changes = self._connection.total_changes
            _validate_root_is_current(self._configured_root, self._root)
            snapshot = _load_dataset_snapshot(
                self._connection,
                normalized_job_id,
                include_excluded=include_excluded,
            )
            if self._connection.total_changes != total_changes:
                raise ExportError("研究数据在快照读取期间发生变化，请重新导出。")
            self._connection.commit()
            temporary = _write_temporary_export(
                self._root,
                snapshot.records,
                normalized_format,
            )
            temporary_identity = _validate_temporary_export(temporary, self._root)
            content_digest = temporary.sha256
            record_count = temporary.record_count
            scope = "all" if include_excluded else "screened"
            relative_name = _build_relative_name(
                job_id=normalized_job_id,
                revision=snapshot.job_revision,
                scope=scope,
                export_format=normalized_format,
                digest=content_digest,
            )
            target = _validate_target(self._root, relative_name)
            self._connection.execute("BEGIN IMMEDIATE")
            _validate_snapshot_is_current(
                self._connection,
                expected_snapshot=snapshot,
                include_excluded=include_excluded,
                expected_total_changes=total_changes,
            )
            existing_audit = self._connection.execute(
                """
                SELECT export_id, job_id, format, relative_name, record_count, sha256, created_at
                FROM export_record
                WHERE job_id = ? AND format = ? AND relative_name = ?
                """,
                (normalized_job_id, normalized_format.value, relative_name),
            ).fetchone()
            _validate_existing_identity(temporary.path, self._root, temporary_identity)

            if target.exists():
                _validate_existing_target(target, self._root, content_digest)
                temporary.path.unlink()
                temporary = None
            else:
                _validate_root_is_current(self._configured_root, self._root)
                _validate_target(self._root, relative_name)
                if target.exists():
                    raise ExportError("导出目标被并发创建，请重新导出。")
                os.replace(temporary.path, target)
                temporary = None
                published_identity = _validate_existing_target(target, self._root, content_digest)
                published = _PublishedExport(
                    path=target,
                    identity=published_identity,
                    job_id=normalized_job_id,
                    export_format=normalized_format,
                    relative_name=relative_name,
                    sha256=content_digest,
                )

            if existing_audit is None:
                timestamp = created_at.isoformat(timespec="milliseconds")
                cursor = self._connection.execute(
                    """
                    INSERT INTO export_record(
                        job_id, format, relative_name, record_count, sha256, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        normalized_job_id,
                        normalized_format.value,
                        relative_name,
                        record_count,
                        content_digest,
                        timestamp,
                    ),
                )
                if cursor.lastrowid is None:
                    raise ExportError("导出审计记录未返回有效编号。")
                export_id = int(cursor.lastrowid)
                digest = content_digest
                result_created_at = created_at
            else:
                _validate_audit_row(
                    existing_audit,
                    expected_job_id=normalized_job_id,
                    expected_format=normalized_format,
                    expected_name=relative_name,
                    expected_count=record_count,
                    expected_digest=content_digest,
                )
                export_id = int(existing_audit["export_id"])
                digest = str(existing_audit["sha256"])
                result_created_at = _parse_time(str(existing_audit["created_at"]))

            _validate_published_target(target, self._root)
            self._connection.commit()
            return ExportResult(
                export_id=export_id,
                job_id=normalized_job_id,
                format=normalized_format,
                path=target,
                relative_name=relative_name,
                record_count=record_count,
                sha256=digest,
                created_at=result_created_at,
            )
        except ExportError:
            self._rollback()
            _cleanup_temporary(temporary, self._root)
            _cleanup_uncommitted_publish(self._connection, self._root, published)
            raise
        except (OSError, sqlite3.Error, UnicodeError, ValueError, TypeError):
            self._rollback()
            _cleanup_temporary(temporary, self._root)
            _cleanup_uncommitted_publish(self._connection, self._root, published)
            raise ExportError("数据集导出写入、替换或审计提交失败。") from None
        except BaseException:
            self._rollback()
            _cleanup_temporary(temporary, self._root)
            _cleanup_uncommitted_publish(self._connection, self._root, published)
            raise

    def _rollback(self) -> None:
        if self._connection.in_transaction:
            self._connection.rollback()


def _load_dataset_snapshot(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    include_excluded: bool,
) -> _DatasetSnapshot:
    job = connection.execute(
        """
        SELECT job_id, original_keyword, state, coverage_state, coverage_conclusion,
               created_at, started_at, finished_at, revision
        FROM research_job WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    if job is None:
        raise ExportInputError("研究任务不存在，无法导出数据集。")
    state = str(job["state"])
    if state not in _EXPORTABLE_STATES:
        raise ExportInputError("列表采集尚未冻结，当前任务状态不能导出。")
    try:
        request = ResearchRepository(connection).get_research_request(job_id)
    except RepositoryError:
        raise ExportError("研究任务筛选条件完整性校验失败。") from None
    request_payload = _research_request_payload(request)

    query_variants = tuple(
        {
            "position": int(row["position"]),
            "keyword": str(row["keyword"]),
            "state": str(row["state"]),
            "coverage_state": str(row["coverage_state"]),
            "page_count": int(row["page_count"]),
            "raw_item_count": int(row["raw_item_count"]),
            "unique_item_count": int(row["unique_item_count"]),
            "relevant_item_count": int(row["relevant_item_count"]),
            "stop_reason": _optional_text(row["stop_reason"]),
            "started_at": _optional_text(row["started_at"]),
            "finished_at": _optional_text(row["finished_at"]),
        }
        for row in connection.execute(
            "SELECT * FROM query_variant WHERE job_id = ? ORDER BY position",
            (job_id,),
        )
    )
    search_pages = tuple(
        {
            "query_position": int(row["query_position"]),
            "page_number": int(row["page_number"]),
            "content_fingerprint": str(row["content_fingerprint"]),
            "raw_item_count": int(row["raw_item_count"]),
            "new_item_count": int(row["new_item_count"]),
            "platform_item_count": _optional_integer(row["platform_item_count"]),
            "source": str(row["source"]),
            "fetched_at": str(row["fetched_at"]),
        }
        for row in connection.execute(
            """
            SELECT q.position AS query_position, page.page_number,
                   page.content_fingerprint, page.raw_item_count, page.new_item_count,
                   page.platform_item_count, page.source, page.fetched_at
            FROM search_page page
            JOIN query_variant q ON q.query_id = page.query_id
            WHERE q.job_id = ?
            ORDER BY q.position, page.page_number
            """,
            (job_id,),
        )
    )
    selection_profile_row = connection.execute(
        "SELECT * FROM selection_profile WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    selection_profile = _selection_profile_payload(selection_profile_row)
    occurrences = _load_occurrences(connection, job_id)
    list_evidence = {
        str(row["item_id"]): _row_mapping(row)
        for row in connection.execute(
            f"""
            WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE}
            SELECT * FROM latest_item_snapshot_evidence WHERE job_id = ?1 ORDER BY item_id
            """,
            (job_id,),
        )
    }
    details = _rows_by_key(
        connection.execute("SELECT * FROM item_detail WHERE job_id = ? ORDER BY item_id", (job_id,)),
        "item_id",
    )
    detail_attempts = _group_rows(
        connection.execute(
            "SELECT * FROM detail_attempt WHERE job_id = ? ORDER BY item_id, attempt_number",
            (job_id,),
        ),
        "item_id",
    )
    enrichments = _rows_by_key(
        connection.execute(
            "SELECT * FROM candidate_enrichment WHERE job_id = ? ORDER BY item_id",
            (job_id,),
        ),
        "item_id",
    )
    seller_profiles = _rows_by_key(
        connection.execute(
            "SELECT * FROM seller_snapshot WHERE job_id = ? ORDER BY seller_id",
            (job_id,),
        ),
        "seller_id",
    )
    seller_attempts = _group_rows(
        connection.execute(
            "SELECT * FROM seller_attempt WHERE job_id = ? ORDER BY seller_id, attempt_number",
            (job_id,),
        ),
        "seller_id",
    )
    images = _group_rows(
        connection.execute(
            "SELECT * FROM item_image WHERE job_id = ? ORDER BY item_id, position",
            (job_id,),
        ),
        "item_id",
    )
    refresh_attempts = _group_rows(
        connection.execute(
            """
            SELECT * FROM shortlist_refresh_attempt
            WHERE job_id = ? ORDER BY item_id, attempt_number
            """,
            (job_id,),
        ),
        "item_id",
    )
    effective_values = _rows_by_key(
        connection.execute(
            f"""
            WITH {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT * FROM effective_item_values ORDER BY item_id
            """,
            (job_id,),
        ),
        "item_id",
    )
    refresh_snapshots = _rows_by_key(
        connection.execute(
            f"""
            WITH {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT refresh.*
            FROM effective_item_values effective
            JOIN shortlist_refresh_snapshot refresh
              ON refresh.refresh_attempt_id = effective.refresh_attempt_id
            ORDER BY refresh.item_id
            """,
            (job_id,),
        ),
        "item_id",
    )

    metadata: dict[str, object] = {
        "record_type": "research_metadata",
        "schema_version": _EXPORT_SCHEMA_VERSION,
        "job_id": job_id,
        "job_revision": int(job["revision"]),
        "job_state": state,
        "coverage_state": str(job["coverage_state"]),
        "coverage_conclusion": _optional_text(job["coverage_conclusion"]),
        "original_keyword": str(job["original_keyword"]),
        "include_excluded": include_excluded,
        "candidate_record_count": 0,
        "research_request": request_payload,
        "selection_profile": selection_profile,
        "job_created_at": str(job["created_at"]),
        "job_started_at": _optional_text(job["started_at"]),
        "job_finished_at": _optional_text(job["finished_at"]),
        "query_variants": list(query_variants),
        "search_pages": list(search_pages),
    }
    where = "WHERE job_id = ?" if include_excluded else "WHERE job_id = ? AND relevance != 'excluded'"
    records: list[dict[str, object]] = [metadata]
    for item in connection.execute(
        f"SELECT * FROM research_item {where} ORDER BY first_seen_at, item_id",
        (job_id,),
    ):
        item_id = str(item["item_id"])
        item_occurrences = occurrences.get(item_id, ())
        latest_list = list_evidence.get(item_id)
        thumbnail_url = _safe_thumbnail_url(_snapshot_optional_text(latest_list, "thumbnail_url"))
        detail_row = details.get(item_id)
        detail = _detail_payload(detail_row)
        attempt_payloads = [_attempt_payload(row) for row in detail_attempts.get(item_id, ())]
        partial_detail = _latest_partial_detail(attempt_payloads)
        partial_seller = None if partial_detail is None else _mapping(partial_detail.get("seller"))
        effective = effective_values.get(item_id)
        list_title = _snapshot_text(latest_list, "title")
        initial_title = (
            str(detail_row["title"])
            if detail_row is not None
            else list_title
            if list_title is not None
            else _mapping_optional_text(partial_detail, "title")
        )
        title = (
            str(effective["effective_title"])
            if effective is not None and effective["effective_title"] is not None
            else initial_title
        )
        list_price = _snapshot_integer(latest_list, "price_cents")
        initial_price_cents = (
            int(detail_row["price_cents"])
            if detail_row is not None
            else list_price
            if list_price is not None
            else _mapping_optional_integer(partial_detail, "price_cents")
        )
        price_cents = (
            int(effective["effective_price_cents"])
            if effective is not None and effective["effective_price_cents"] is not None
            else initial_price_cents
        )
        list_original_price = _snapshot_optional_integer(latest_list, "original_price_cents")
        original_price_cents = (
            _optional_integer(detail_row["original_price_cents"])
            if detail_row is not None
            else list_original_price
            if list_original_price is not None
            else _mapping_optional_integer(partial_detail, "original_price_cents")
        )
        seller_id = (
            _optional_text(detail_row["seller_id"])
            if detail_row is not None
            else None
            if partial_seller is None
            else _optional_text(partial_seller.get("seller_id"))
        )
        detail_seller = _detail_seller_payload(detail_row) or partial_seller
        seller_profile = None if seller_id is None else _seller_payload(seller_profiles.get(seller_id))
        enrichment = enrichments.get(item_id)
        records.append(
            {
                "record_type": "candidate",
                "schema_version": _EXPORT_SCHEMA_VERSION,
                "job_id": job_id,
                "item_id": item_id,
                "relevance": str(item["relevance"]),
                "exclusion_reason": _optional_text(item["exclusion_reason"]),
                "detail_status": str(item["detail_status"]),
                "detail_selected": bool(item["detail_selected"]),
                "detail_selection_reason": str(item["detail_selection_reason"]),
                "detail_priority": int(item["detail_priority"]),
                "selection_evidence": _selection_evidence(str(item["selection_evidence_json"])),
                "detail_signals": _detail_signals(str(item["detail_signals_json"])),
                "score": _optional_float(item["score"]),
                "rank_position": _optional_integer(item["rank_position"]),
                "first_seen_at": str(item["first_seen_at"]),
                "last_seen_at": str(item["last_seen_at"]),
                "title": title,
                "price_cents": price_cents,
                "initial_title": initial_title,
                "initial_price_cents": initial_price_cents,
                "original_price_cents": original_price_cents,
                "region": _snapshot_optional_text(latest_list, "region"),
                "thumbnail_url": thumbnail_url,
                "list_excerpt": _list_excerpt_from_snapshot(latest_list),
                "description": (
                    str(detail_row["description"])
                    if detail_row is not None
                    else _mapping_optional_text(partial_detail, "description")
                ),
                "condition_text": (
                    _optional_text(detail_row["condition_text"])
                    if detail_row is not None
                    else _mapping_optional_text(partial_detail, "condition_text")
                ),
                "published_at": (
                    _optional_text(detail_row["published_at"])
                    if detail_row is not None
                    else _mapping_optional_text(partial_detail, "published_at")
                ),
                "interaction_metrics": (
                    _interaction_metrics(str(detail_row["interaction_metrics_json"]))
                    if detail_row is not None
                    else _mapping_object(partial_detail, "interaction_metrics")
                ),
                "query_occurrences": list(item_occurrences),
                "list_evidence": _list_evidence_payload(latest_list),
                "detail": detail,
                "partial_detail": partial_detail,
                "detail_attempts": attempt_payloads,
                "seller_id": seller_id,
                "seller": {
                    "detail": detail_seller,
                    "profile": seller_profile,
                },
                "seller_attempts": (
                    [] if seller_id is None else [_attempt_payload(row) for row in seller_attempts.get(seller_id, ())]
                ),
                "shortlist": _enrichment_payload(enrichment),
                "availability_refresh": _availability_refresh_payload(
                    refresh_attempts.get(item_id, ()),
                    refresh_snapshots.get(item_id),
                ),
                "images": [_image_payload(row) for row in images.get(item_id, ())],
            }
        )
    metadata["candidate_record_count"] = len(records) - 1
    return _DatasetSnapshot(job_id=job_id, job_revision=int(job["revision"]), records=tuple(records))


def _load_occurrences(
    connection: sqlite3.Connection,
    job_id: str,
) -> dict[str, tuple[dict[str, object], ...]]:
    rows = tuple(
        connection.execute(
            """
            SELECT
                qi.item_id, qi.query_id, q.position AS query_position, q.keyword,
                qi.first_position, qi.discovered_at, qi.last_seen_at,
                first_page.page_number AS first_page_number,
                snapshot.snapshot_id, snapshot.captured_at, snapshot.list_position,
                snapshot.title, snapshot.price_cents, snapshot.original_price_cents,
                snapshot.region, snapshot.thumbnail_url, snapshot.content_hash,
                snapshot.list_snapshot_json,
                page.page_number, page.source AS page_source, page.fetched_at AS page_fetched_at
            FROM query_item qi
            JOIN query_variant q ON q.query_id = qi.query_id AND q.job_id = qi.job_id
            JOIN search_page first_page
              ON first_page.page_id = qi.first_page_id AND first_page.query_id = qi.query_id
            LEFT JOIN item_snapshot snapshot
              ON snapshot.job_id = qi.job_id AND snapshot.query_id = qi.query_id
             AND snapshot.item_id = qi.item_id
            LEFT JOIN search_page page
              ON page.page_id = snapshot.page_id AND page.query_id = snapshot.query_id
            WHERE qi.job_id = ?
            ORDER BY qi.item_id, q.position, snapshot.snapshot_id
            """,
            (job_id,),
        )
    )
    grouped: dict[str, tuple[dict[str, object], ...]] = {}
    for item_id, item_rows_iter in groupby(rows, key=lambda row: str(row["item_id"])):
        item_rows = tuple(item_rows_iter)
        payloads: list[dict[str, object]] = []
        for _, query_rows_iter in groupby(item_rows, key=lambda row: int(row["query_id"])):
            query_rows = tuple(query_rows_iter)
            first = query_rows[0]
            snapshots = [
                {
                    "snapshot_id": int(row["snapshot_id"]),
                    "page_number": int(row["page_number"]),
                    "page_source": str(row["page_source"]),
                    "page_fetched_at": str(row["page_fetched_at"]),
                    "captured_at": str(row["captured_at"]),
                    "list_position": int(row["list_position"]),
                    "title": None if row["title"] is None else str(row["title"]),
                    "price_cents": None if row["price_cents"] is None else int(row["price_cents"]),
                    "original_price_cents": _optional_integer(row["original_price_cents"]),
                    "region": _optional_text(row["region"]),
                    "thumbnail_url": _safe_thumbnail_url(_optional_text(row["thumbnail_url"])),
                    "list_excerpt": _list_excerpt_from_json(row["list_snapshot_json"]),
                    "content_hash": str(row["content_hash"]),
                }
                for row in query_rows
                if row["snapshot_id"] is not None
            ]
            payloads.append(
                {
                    "query_position": int(first["query_position"]),
                    "keyword": str(first["keyword"]),
                    "first_page_number": int(first["first_page_number"]),
                    "first_position": int(first["first_position"]),
                    "discovered_at": str(first["discovered_at"]),
                    "last_seen_at": str(first["last_seen_at"]),
                    "snapshots": snapshots,
                }
            )
        grouped[item_id] = tuple(payloads)
    return grouped


def _detail_payload(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "collected_at": str(row["collected_at"]),
        "title": str(row["title"]),
        "price_cents": int(row["price_cents"]),
        "original_price_cents": _optional_integer(row["original_price_cents"]),
        "description": str(row["description"]),
        "condition_text": _optional_text(row["condition_text"]),
        "published_at": _optional_text(row["published_at"]),
        "availability_status": str(row["availability_status"]),
        "public_comments": _public_comments(str(row["public_comments_json"])),
        "interaction_metrics": _interaction_metrics(str(row["interaction_metrics_json"])),
        "seller_id": _optional_text(row["seller_id"]),
    }


def _selection_profile_payload(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    profile = _mapping(_parse_json(str(row["profile_json"])))
    if profile is None:
        raise ExportError("筛选档案不是有效的 JSON 对象。")
    return {
        "hash": str(row["profile_hash"]),
        "revision": int(row["revision"]),
        "profile": _selection_profile_fields(profile),
        "source": str(row["source"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _selection_profile_fields(profile: Mapping[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    version = profile.get("version")
    if type(version) is int:
        result["version"] = version
    for key in ("min_price_cents", "max_price_cents"):
        value = profile.get(key)
        if value is None or (type(value) is int and value >= 0):
            result[key] = value
    for key in (
        "condition_terms",
        "defect_terms",
        "accepted_credit_levels",
        "gift_terms",
    ):
        value = profile.get(key)
        if isinstance(value, list):
            result[key] = _bounded_text_list(
                cast(list[object], value),
                maximum_count=30,
                maximum_length=200,
            )
    return result


def _selection_evidence(payload_json: str) -> dict[str, object]:
    payload = _mapping(_parse_json(payload_json))
    if payload is None:
        return {}
    evidence: dict[str, object] = {}
    profile_hash = payload.get("profile_hash")
    if isinstance(profile_hash, str) and len(profile_hash) == _DIGEST_LENGTH:
        evidence["profile_hash"] = profile_hash
    selected = payload.get("selected")
    if isinstance(selected, bool):
        evidence["selected"] = selected
    priority = payload.get("priority")
    if type(priority) is int and 0 <= priority <= 1000:
        evidence["priority"] = priority
    reason = payload.get("reason")
    if isinstance(reason, str) and 1 <= len(reason) <= 80:
        evidence["reason"] = reason
    values = payload.get("evidence")
    if isinstance(values, list):
        evidence["evidence"] = _bounded_text_list(
            cast(list[object], values),
            maximum_count=10,
            maximum_length=200,
        )
    return evidence


def _detail_signals(payload_json: str) -> dict[str, object]:
    payload = _mapping(_parse_json(payload_json))
    if payload is None:
        return {}
    signals: dict[str, object] = {}
    for key in (
        "near_new_flags",
        "condition_flags",
        "defect_flags",
        "accessory_defect_flags",
        "uncertain_defect_flags",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            signals[key] = _text_signal_payloads(cast(list[object], value))
    credit_level = payload.get("credit_level")
    if "credit_level" in payload and (credit_level is None or isinstance(credit_level, str)):
        signals["credit_level"] = credit_level
    credit_accepted = payload.get("credit_accepted")
    if "credit_accepted" in payload and (credit_accepted is None or isinstance(credit_accepted, bool)):
        signals["credit_accepted"] = credit_accepted
    credit_evidence = payload.get("credit_evidence")
    if "credit_evidence" in payload and (credit_evidence is None or isinstance(credit_evidence, str)):
        signals["credit_evidence"] = credit_evidence
    credit_conflict = payload.get("credit_conflict")
    if isinstance(credit_conflict, bool):
        signals["credit_conflict"] = credit_conflict
    gift_claims = payload.get("gift_claims")
    if isinstance(gift_claims, list):
        signals["gift_claims"] = _gift_claim_payloads(cast(list[object], gift_claims))
    return signals


def _text_signal_payloads(values: list[object]) -> list[dict[str, str]]:
    signals: list[dict[str, str]] = []
    for value in values[:30]:
        payload = _mapping(value)
        if payload is None:
            continue
        term = payload.get("term")
        evidence = payload.get("evidence")
        if isinstance(term, str) and isinstance(evidence, str):
            signals.append({"term": term[:200], "evidence": evidence[:300]})
    return signals


def _gift_claim_payloads(values: list[object]) -> list[dict[str, str]]:
    claims: list[dict[str, str]] = []
    for value in values[:20]:
        payload = _mapping(value)
        if payload is None:
            continue
        term = payload.get("term")
        disposition = payload.get("disposition")
        evidence = payload.get("evidence")
        if isinstance(term, str) and isinstance(disposition, str) and isinstance(evidence, str):
            claims.append(
                {
                    "term": term[:200],
                    "disposition": disposition[:40],
                    "evidence": evidence[:300],
                }
            )
    return claims


def _public_comments(payload_json: str) -> list[str]:
    payload = _parse_json(payload_json)
    if not isinstance(payload, list):
        return []
    return _bounded_text_list(
        cast(list[object], payload),
        maximum_count=10,
        maximum_length=300,
    )


def _bounded_text_list(
    values: list[object],
    *,
    maximum_count: int,
    maximum_length: int,
) -> list[str]:
    return [value[:maximum_length] for value in values if isinstance(value, str)][:maximum_count]


def _detail_seller_payload(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    snapshot = _mapping(_parse_json(str(row["detail_snapshot_json"])))
    return _seller_from_detail_snapshot(snapshot)


def _seller_from_detail_snapshot(snapshot: Mapping[str, object] | None) -> dict[str, object] | None:
    seller = None if snapshot is None else _mapping(snapshot.get("seller"))
    if seller is None:
        return None
    return {
        "seller_id": _optional_text(seller.get("seller_id")),
        "display_name": _optional_text(seller.get("display_name")),
        "public_metrics": _seller_public_metrics(seller.get("public_metrics")),
    }


def _attempt_payload(row: sqlite3.Row) -> dict[str, object]:
    return {
        "attempt_number": int(row["attempt_number"]),
        "status": str(row["status"]),
        "reserved_at": str(row["reserved_at"]),
        "started_at": _optional_text(row["started_at"]),
        "finished_at": _optional_text(row["finished_at"]),
        "error_code": _optional_text(row["error_code"]),
        "diagnostics": _attempt_diagnostics(str(row["safe_details_json"])),
    }


def _attempt_diagnostics(payload_json: str) -> dict[str, object]:
    payload = _mapping(_parse_json(payload_json))
    if payload is None:
        return {}
    diagnostics: dict[str, object] = {}
    source = payload.get("source")
    if isinstance(source, str):
        diagnostics["source"] = source
    is_partial = payload.get("is_partial")
    if isinstance(is_partial, bool):
        diagnostics["is_partial"] = is_partial
    issues = payload.get("issues")
    if isinstance(issues, list):
        safe_issues = [value for value in cast(list[object], issues) if isinstance(value, str)]
        diagnostics["issues"] = safe_issues
    partial_detail = _partial_detail_payload(payload.get("detail_snapshot"))
    if partial_detail is not None:
        diagnostics["partial_detail"] = partial_detail
    return diagnostics


def _partial_detail_payload(value: object | None) -> dict[str, object] | None:
    payload = _mapping(value)
    if payload is None:
        return None
    issues = payload.get("issues")
    safe_issues = (
        [item for item in cast(list[object], issues) if isinstance(item, str)] if isinstance(issues, list) else []
    )
    source = payload.get("source")
    item_id = payload.get("item_id")
    title = payload.get("title")
    description = payload.get("description")
    condition_text = payload.get("condition_text")
    published_at = payload.get("published_at")
    is_partial = payload.get("is_partial")
    return {
        "source": source if isinstance(source, str) else None,
        "item_id": item_id if isinstance(item_id, str) else None,
        "title": title if isinstance(title, str) else None,
        "price_cents": _nonnegative_integer(payload.get("price_cents")),
        "original_price_cents": _nonnegative_integer(payload.get("original_price_cents")),
        "description": description if isinstance(description, str) else None,
        "condition_text": condition_text if isinstance(condition_text, str) else None,
        "published_at": published_at if isinstance(published_at, str) else None,
        "interaction_metrics": _interaction_metrics_value(payload.get("interaction_metrics")),
        "seller": _seller_from_detail_snapshot(payload),
        "is_partial": is_partial if isinstance(is_partial, bool) else None,
        "issues": safe_issues,
    }


def _latest_partial_detail(attempts: Sequence[dict[str, object]]) -> dict[str, object] | None:
    for attempt in reversed(attempts):
        diagnostics = _mapping(attempt.get("diagnostics"))
        partial_detail = None if diagnostics is None else _mapping(diagnostics.get("partial_detail"))
        if partial_detail is not None:
            return dict(partial_detail)
    return None


def _seller_payload(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "seller_id": str(row["seller_id"]),
        "display_name": _optional_text(row["display_name"]),
        "public_metrics": _seller_public_metrics(_parse_json(str(row["public_metrics_json"]))),
        "collected_at": str(row["collected_at"]),
    }


def _enrichment_payload(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "shortlist_rank": int(row["shortlist_rank"]),
        "seller_requested": bool(row["seller_requested"]),
        "image_requested": bool(row["image_requested"]),
        "seller_status": str(row["seller_status"]),
        "image_status": str(row["image_status"]),
        "availability_requested": bool(row["availability_requested"]),
        "availability_status": str(row["availability_status"]),
        "requested_at": str(row["requested_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _availability_refresh_payload(
    attempts: Sequence[sqlite3.Row],
    snapshot: sqlite3.Row | None,
) -> dict[str, object] | None:
    if not attempts and snapshot is None:
        return None
    return {
        "attempts": [_attempt_payload(row) for row in attempts],
        "snapshot": _refresh_snapshot_payload(snapshot),
    }


def _refresh_snapshot_payload(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "availability_status": str(row["availability_status"]),
        "checked_at": str(row["checked_at"]),
        "title": _optional_text(row["title"]),
        "price_cents": _optional_integer(row["price_cents"]),
        "source": str(row["source"]),
    }


def _image_payload(row: sqlite3.Row) -> dict[str, object]:
    return {
        "position": int(row["position"]),
        "source_host": str(row["source_host"]),
        "status": str(row["status"]),
        "mime_type": _optional_text(row["mime_type"]),
        "byte_size": _optional_integer(row["byte_size"]),
        "width": _optional_integer(row["width"]),
        "height": _optional_integer(row["height"]),
        "sha256": _optional_text(row["sha256"]),
        "rejection_reason": _optional_text(row["rejection_reason"]),
        "collected_at": _optional_text(row["collected_at"]),
    }


def _write_temporary_export(
    root: Path,
    records: Sequence[dict[str, object]],
    export_format: ExportFormat,
) -> _TemporaryExport:
    descriptor = -1
    temporary_path: Path | None = None
    digest = sha256()
    byte_size = 0
    try:
        descriptor, raw_path = tempfile.mkstemp(prefix=".xianyu-export-", suffix=".tmp", dir=root)
        temporary_path = Path(raw_path)
        _validate_temporary_path(temporary_path, root)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            if export_format is ExportFormat.CSV:
                header = _csv_line(_CSV_COLUMNS)
                if stream.write(header) != len(header):
                    raise OSError("导出表头未完整写入。")
                digest.update(header)
                byte_size += len(header)
            for record in records:
                if export_format is ExportFormat.JSONL:
                    payload = (_canonical_json(record) + "\n").encode("utf-8")
                else:
                    payload = _csv_line(_csv_record(record))
                if stream.write(payload) != len(payload):
                    raise OSError("导出记录未完整写入。")
                digest.update(payload)
                byte_size += len(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if temporary_path.stat().st_size != byte_size:
            raise OSError("导出临时文件大小与写入内容不一致。")
        return _TemporaryExport(
            path=temporary_path,
            record_count=sum(record.get("record_type") == "candidate" for record in records),
            sha256=digest.hexdigest(),
            byte_size=byte_size,
        )
    except BaseException:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        if temporary_path is not None:
            _cleanup_path(temporary_path, root)
        raise


def _csv_line(values: Iterable[object]) -> bytes:
    from io import StringIO

    buffer = StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n", quoting=csv.QUOTE_ALL)
    writer.writerow([_protect_csv_cell(_csv_text(value)) for value in values])
    return buffer.getvalue().encode("utf-8")


def _csv_record(record: Mapping[str, object]) -> tuple[object, ...]:
    seller = _mapping(record.get("seller"))
    detail_seller = None if seller is None else _mapping(seller.get("detail"))
    seller_profile = None if seller is None else _mapping(seller.get("profile"))
    selection_profile = _mapping(record.get("selection_profile"))
    detail = _mapping(record.get("detail"))
    shortlist = _mapping(record.get("shortlist"))
    availability_refresh = _mapping(record.get("availability_refresh"))
    refresh_snapshot = None if availability_refresh is None else _mapping(availability_refresh.get("snapshot"))
    return (
        record.get("record_type"),
        record.get("schema_version"),
        record.get("job_id"),
        record.get("job_revision"),
        record.get("job_state"),
        record.get("coverage_state"),
        record.get("coverage_conclusion"),
        record.get("original_keyword"),
        record.get("include_excluded"),
        record.get("candidate_record_count"),
        record.get("research_request"),
        None if selection_profile is None else selection_profile.get("hash"),
        None if selection_profile is None else selection_profile.get("revision"),
        None if selection_profile is None else selection_profile.get("profile"),
        record.get("query_variants"),
        record.get("search_pages"),
        record.get("item_id"),
        record.get("relevance"),
        record.get("exclusion_reason"),
        record.get("detail_status"),
        record.get("detail_selected"),
        record.get("detail_selection_reason"),
        record.get("detail_priority"),
        record.get("selection_evidence"),
        record.get("detail_signals"),
        record.get("score"),
        record.get("rank_position"),
        record.get("first_seen_at"),
        record.get("last_seen_at"),
        record.get("title"),
        record.get("price_cents"),
        record.get("initial_title"),
        record.get("initial_price_cents"),
        record.get("original_price_cents"),
        record.get("region"),
        record.get("thumbnail_url"),
        record.get("list_excerpt"),
        record.get("description"),
        record.get("condition_text"),
        record.get("published_at"),
        None if detail is None else detail.get("availability_status"),
        None if detail is None else detail.get("public_comments"),
        record.get("interaction_metrics"),
        record.get("query_occurrences"),
        record.get("list_evidence"),
        record.get("partial_detail"),
        record.get("detail_attempts"),
        record.get("seller_id"),
        None if detail_seller is None else detail_seller.get("display_name"),
        None if detail_seller is None else detail_seller.get("public_metrics"),
        None if seller_profile is None else seller_profile.get("display_name"),
        None if seller_profile is None else seller_profile.get("public_metrics"),
        None if seller_profile is None else seller_profile.get("collected_at"),
        record.get("seller_attempts"),
        None if shortlist is None else shortlist.get("availability_requested"),
        None if shortlist is None else shortlist.get("availability_status"),
        None if availability_refresh is None else availability_refresh.get("attempts"),
        None if refresh_snapshot is None else refresh_snapshot.get("availability_status"),
        None if refresh_snapshot is None else refresh_snapshot.get("checked_at"),
        None if refresh_snapshot is None else refresh_snapshot.get("title"),
        None if refresh_snapshot is None else refresh_snapshot.get("price_cents"),
        None if refresh_snapshot is None else refresh_snapshot.get("source"),
        record.get("shortlist"),
        record.get("images"),
    )


def _csv_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool | int | float):
        return _canonical_json(value)
    return _canonical_json(value)


def _protect_csv_cell(value: str) -> str:
    if not value:
        return value
    first_effective = next(
        (
            character
            for character in value
            if not character.isspace() and unicodedata.category(character)[0] not in {"C", "Z"}
        ),
        "",
    )
    if value[0] in "\t\r\n" or first_effective in _FORMULA_PREFIXES:
        return "'" + value
    return value


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _parse_json(value: str) -> object:
    return json.loads(value)


def _interaction_metrics(payload_json: str) -> dict[str, int]:
    return _interaction_metrics_value(_parse_json(payload_json))


def _interaction_metrics_value(value: object | None) -> dict[str, int]:
    payload = _mapping(value)
    if payload is None:
        return {}
    metrics: dict[str, int] = {}
    for key in _INTERACTION_METRIC_KEYS:
        value = payload.get(key)
        if type(value) is int and value >= 0:
            metrics[key] = value
    return metrics


def _seller_public_metrics(value: object | None) -> dict[str, object]:
    payload = _mapping(value)
    if payload is None:
        return {}
    metrics: dict[str, object] = {}
    for key in _SELLER_TEXT_METRIC_KEYS:
        raw = payload.get(key)
        if isinstance(raw, str):
            normalized = raw.strip()
            if normalized and len(normalized) <= _MAX_PUBLIC_METRIC_TEXT_LENGTH:
                metrics[key] = normalized
    for key in _SELLER_COUNT_METRIC_KEYS:
        raw = payload.get(key)
        if type(raw) is int and raw >= 0:
            metrics[key] = raw
    verified = payload.get("verified")
    if isinstance(verified, bool):
        metrics["verified"] = verified
    for key in _SELLER_SCALAR_METRIC_KEYS:
        raw = payload.get(key)
        if isinstance(raw, str):
            normalized = raw.strip()
            if normalized and len(normalized) <= _MAX_PUBLIC_METRIC_TEXT_LENGTH:
                metrics[key] = normalized
        elif (type(raw) is int and raw >= 0) or (type(raw) is float and math.isfinite(raw) and raw >= 0):
            metrics[key] = raw
    return metrics


def _research_request_payload(request: ResearchRequest) -> dict[str, object]:
    return {
        "version": 1,
        "original_keyword": request.original_keyword,
        "alias_keyword": request.alias_keyword,
        "requirement": request.requirement,
        "min_price_cents": request.min_price_cents,
        "max_price_cents": request.max_price_cents,
        "region": request.region,
        "condition_terms": list(request.condition_terms),
        "include_terms": list(request.include_terms),
        "exclude_terms": list(request.exclude_terms),
    }


def _rows_by_key(rows: Iterable[sqlite3.Row], key: str) -> dict[str, sqlite3.Row]:
    result: dict[str, sqlite3.Row] = {}
    for row in rows:
        result[str(row[key])] = row
    return result


def _row_mapping(row: sqlite3.Row) -> dict[str, object]:
    column_names = row.keys()
    return {key: row[key] for key in column_names}


def _group_rows(rows: Iterable[sqlite3.Row], key: str) -> dict[str, tuple[sqlite3.Row, ...]]:
    grouped: defaultdict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[str(row[key])].append(row)
    return {item_key: tuple(values) for item_key, values in grouped.items()}


def _list_evidence_payload(snapshot: Mapping[str, object] | None) -> dict[str, object] | None:
    if snapshot is None:
        return None
    return {
        "title": _list_field_evidence(snapshot, "title", _snapshot_optional_text(snapshot, "title")),
        "price_cents": _list_field_evidence(
            snapshot,
            "price",
            _snapshot_optional_integer(snapshot, "price_cents"),
        ),
        "original_price_cents": _list_field_evidence(
            snapshot,
            "original_price",
            _snapshot_optional_integer(snapshot, "original_price_cents"),
        ),
        "region": _list_field_evidence(snapshot, "region", _snapshot_optional_text(snapshot, "region")),
        "thumbnail_url": _list_field_evidence(
            snapshot,
            "thumbnail",
            _safe_thumbnail_url(_snapshot_optional_text(snapshot, "thumbnail_url")),
        ),
        "list_excerpt": {
            "value": _list_excerpt_from_snapshot(snapshot),
            "snapshot_id": _snapshot_optional_integer(snapshot, "list_snapshot_id"),
            "captured_at": _snapshot_optional_text(snapshot, "list_snapshot_captured_at"),
        },
        "context_snapshot": {
            "snapshot_id": _snapshot_optional_integer(snapshot, "list_snapshot_id"),
            "captured_at": _snapshot_optional_text(snapshot, "list_snapshot_captured_at"),
            "list_position": _snapshot_optional_integer(snapshot, "list_position"),
        },
    }


def _list_excerpt_from_snapshot(snapshot: Mapping[str, object] | None) -> str | None:
    if snapshot is None:
        return None
    return _list_excerpt_from_json(snapshot.get("list_snapshot_json"))


def _list_excerpt_from_json(value: object) -> str | None:
    payload = _safe_json_object(value)
    container_paths = (
        ("data", "item", "main", "exContent"),
        ("item", "main", "exContent"),
        (),
    )
    for path in container_paths:
        container_value = _mapping_path(payload, path)
        if not isinstance(container_value, dict):
            continue
        container = cast(dict[object, object], container_value)
        for key in ("subtitle", "desc", "description"):
            candidate = container.get(key)
            if not isinstance(candidate, str):
                continue
            normalized = " ".join(candidate.split())
            if normalized:
                return normalized[:_MAX_LIST_EXCERPT_LENGTH]
        for key in ("richTitle", "rich_title"):
            normalized = normalize_rich_title_text(
                container.get(key),
                maximum_length=_MAX_LIST_EXCERPT_LENGTH,
            )
            if normalized is not None:
                return normalized
    return None


def _safe_json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        parsed = cast(dict[object, object], value)
    elif isinstance(value, str):
        try:
            decoded = cast(object, json.loads(value))
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        if not isinstance(decoded, dict):
            return {}
        parsed = cast(dict[object, object], decoded)
    else:
        return {}
    if any(not isinstance(key, str) for key in parsed):
        return {}
    return cast(dict[str, object], parsed)


def _mapping_path(root: Mapping[str, object], path: Sequence[str]) -> object | None:
    current: object = root
    for key in path:
        if not isinstance(current, dict):
            return None
        current = cast(dict[object, object], current).get(key)
        if current is None:
            return None
    return current


def _list_field_evidence(
    snapshot: Mapping[str, object],
    source_prefix: str,
    value: object | None,
) -> dict[str, object | None]:
    return {
        "value": value,
        "snapshot_id": _snapshot_optional_integer(snapshot, f"{source_prefix}_snapshot_id"),
        "captured_at": _snapshot_optional_text(snapshot, f"{source_prefix}_captured_at"),
    }


def _safe_thumbnail_url(value: str | None) -> str | None:
    if value is None or not 1 <= len(value) <= _MAX_SAFE_IMAGE_URL_LENGTH:
        return None
    normalized = normalize_allowed_image_url(value)
    if normalized is None or urlsplit(normalized).path == "/":
        return None
    return normalized


def _snapshot_text(snapshot: Mapping[str, object] | None, key: str) -> str | None:
    if snapshot is None:
        return None
    value = snapshot.get(key)
    return None if value is None else str(value)


def _snapshot_optional_text(snapshot: Mapping[str, object] | None, key: str) -> str | None:
    if snapshot is None:
        return None
    return _optional_text(snapshot.get(key))


def _snapshot_integer(snapshot: Mapping[str, object] | None, key: str) -> int | None:
    if snapshot is None:
        return None
    value = snapshot.get(key)
    return None if value is None else int(cast(int, value))


def _snapshot_optional_integer(snapshot: Mapping[str, object] | None, key: str) -> int | None:
    if snapshot is None:
        return None
    return _optional_integer(snapshot.get(key))


def _mapping(value: object | None) -> Mapping[str, object] | None:
    return cast(Mapping[str, object], value) if isinstance(value, dict) else None


def _mapping_optional_text(value: Mapping[str, object] | None, key: str) -> str | None:
    return None if value is None else _optional_text(value.get(key))


def _mapping_optional_integer(value: Mapping[str, object] | None, key: str) -> int | None:
    return None if value is None else _nonnegative_integer(value.get(key))


def _mapping_object(value: Mapping[str, object] | None, key: str) -> dict[str, object]:
    if value is None:
        return {}
    nested = _mapping(value.get(key))
    return {} if nested is None else dict(nested)


def _optional_text(value: object | None) -> str | None:
    return None if value is None else str(value)


def _optional_integer(value: object | None) -> int | None:
    return None if value is None else int(cast(int, value))


def _nonnegative_integer(value: object | None) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _optional_float(value: object | None) -> float | None:
    if value is None:
        return None
    number = float(cast(float, value))
    if not math.isfinite(number):
        raise ExportError("候选评分包含非有限数值，已拒绝导出。")
    return number


def _validate_job_id(job_id: str) -> str:
    if len(job_id) != _JOB_ID_LENGTH or any(character not in "0123456789abcdef" for character in job_id):
        raise ExportInputError("研究任务 ID 格式无效。")
    return job_id


def _validate_format(export_format: ExportFormat | str) -> ExportFormat:
    try:
        return ExportFormat(export_format)
    except (TypeError, ValueError):
        raise ExportInputError("导出格式只允许 jsonl 或 csv。") from None


def _validate_configured_root(exports_dir: Path) -> Path:
    configured = Path(exports_dir)
    if not configured.is_absolute():
        raise ExportPathError("固定导出目录必须是绝对路径。")
    if configured.name.lower() != "exports" or configured.parent.name.lower() != APP_DIRECTORY_NAME.lower():
        raise ExportPathError("固定导出目录必须是 XianyuShoppingAssistant 下的 exports。")
    if not configured.exists() or not configured.is_dir() or _is_reparse_point(configured):
        raise ExportPathError("固定导出目录不存在、不是普通目录或包含重解析点。")
    resolved = configured.resolve(strict=True)
    if resolved.name.lower() != "exports" or resolved.parent.name.lower() != APP_DIRECTORY_NAME.lower():
        raise ExportPathError("固定导出目录解析后越过应用目录。")
    return configured.absolute()


def _validate_root_is_current(configured: Path, expected_root: Path) -> None:
    if (
        not configured.exists()
        or not configured.is_dir()
        or _is_reparse_point(configured)
        or configured.resolve(strict=True) != expected_root
    ):
        raise ExportPathError("固定导出目录在运行期间发生变化，已拒绝写入。")


def _validate_target(root: Path, relative_name: str) -> Path:
    if (
        not relative_name.isascii()
        or len(relative_name) > 255
        or any(character in relative_name for character in '<>:"/\\|?*')
        or ".." in relative_name
    ):
        raise ExportPathError("程序生成的导出文件名无效。")
    target = root / relative_name
    if target.parent != root or not target.resolve(strict=False).is_relative_to(root):
        raise ExportPathError("导出目标越过固定导出目录。")
    if target.exists() and (not target.is_file() or _is_reparse_point(target)):
        raise ExportPathError("导出目标不是固定目录内的普通文件。")
    return target


def _validate_temporary_path(path: Path, root: Path) -> None:
    if path.parent.resolve(strict=True) != root or not path.is_file() or _is_reparse_point(path):
        raise ExportPathError("导出临时文件不在固定导出目录内。")


def _validate_temporary_export(temporary: _TemporaryExport, root: Path) -> _FileIdentity:
    _validate_temporary_path(temporary.path, root)
    identity, digest = _inspect_file(temporary.path)
    if identity.byte_size != temporary.byte_size or digest != temporary.sha256:
        raise ExportPathError("导出临时文件内容与生成摘要不一致。")
    if _file_identity(temporary.path) != identity:
        raise ExportPathError("导出临时文件在摘要校验后发生变化。")
    return identity


def _validate_existing_target(path: Path, root: Path, expected_digest: str) -> _FileIdentity:
    _validate_published_target(path, root)
    identity, digest = _inspect_file(path)
    if digest != expected_digest:
        raise ExportPathError("导出文件摘要与生成内容不一致。")
    if _file_identity(path) != identity:
        raise ExportPathError("导出文件在摘要校验后发生变化。")
    return identity


def _validate_existing_identity(path: Path, root: Path, expected: _FileIdentity) -> None:
    _validate_published_target(path, root)
    if _file_identity(path) != expected:
        raise ExportPathError("导出文件在摘要校验后发生变化。")


def _validate_published_target(path: Path, root: Path) -> None:
    if not path.exists() or not path.is_file() or _is_reparse_point(path) or path.resolve(strict=True).parent != root:
        raise ExportPathError("导出文件发布后不再位于固定导出目录。")


def _validate_audit_row(
    row: sqlite3.Row,
    *,
    expected_job_id: str,
    expected_format: ExportFormat,
    expected_name: str,
    expected_count: int,
    expected_digest: str,
) -> None:
    actual = (
        str(row["job_id"]),
        str(row["format"]),
        str(row["relative_name"]),
        int(row["record_count"]),
        str(row["sha256"]),
    )
    expected = (
        expected_job_id,
        expected_format.value,
        expected_name,
        expected_count,
        expected_digest,
    )
    if actual != expected:
        raise ExportError("既有导出审计记录与实际文件不一致。")


def _validate_snapshot_is_current(
    connection: sqlite3.Connection,
    *,
    expected_snapshot: _DatasetSnapshot,
    include_excluded: bool,
    expected_total_changes: int,
) -> None:
    if connection.total_changes != expected_total_changes:
        raise ExportError("研究数据在导出期间发生变化，请重新导出。")
    current_snapshot = _load_dataset_snapshot(
        connection,
        expected_snapshot.job_id,
        include_excluded=include_excluded,
    )
    if current_snapshot != expected_snapshot or connection.total_changes != expected_total_changes:
        raise ExportError("研究数据在导出期间发生变化，请重新导出。")


def _build_relative_name(
    *,
    job_id: str,
    revision: int,
    scope: str,
    export_format: ExportFormat,
    digest: str,
) -> str:
    if revision < 0 or scope not in {"all", "screened"} or len(digest) != _DIGEST_LENGTH:
        raise ExportError("导出快照标识无效。")
    return f"xianyu-{job_id}-r{revision}-{scope}-v{_EXPORT_SCHEMA_VERSION}-{digest}.{export_format.value}"


def _inspect_file(path: Path) -> tuple[_FileIdentity, str]:
    digest = sha256()
    with path.open("rb") as stream:
        identity_before = _identity_from_stat(os.fstat(stream.fileno()))
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        identity_after = _identity_from_stat(os.fstat(stream.fileno()))
    if identity_before != identity_after:
        raise ExportPathError("导出文件在摘要计算期间发生变化。")
    return identity_after, digest.hexdigest()


def _file_identity(path: Path) -> _FileIdentity:
    return _identity_from_stat(path.stat())


def _identity_from_stat(metadata: os.stat_result) -> _FileIdentity:
    return _FileIdentity(
        device=int(metadata.st_dev),
        inode=int(metadata.st_ino),
        byte_size=int(metadata.st_size),
        modified_ns=int(metadata.st_mtime_ns),
    )


def _is_reparse_point(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if callable(is_junction) and bool(is_junction(path)):
            return True
        attributes = int(getattr(path.lstat(), "st_file_attributes", 0))
        return bool(attributes & int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)))
    except OSError:
        return True


def _cleanup_temporary(temporary: _TemporaryExport | None, root: Path) -> None:
    if temporary is not None:
        _cleanup_path(temporary.path, root)


def _cleanup_uncommitted_publish(
    connection: sqlite3.Connection,
    root: Path,
    published: _PublishedExport | None,
) -> None:
    if published is None:
        return
    try:
        audit = connection.execute(
            """
            SELECT 1 FROM export_record
            WHERE job_id = ? AND format = ? AND relative_name = ? AND sha256 = ?
            """,
            (
                published.job_id,
                published.export_format.value,
                published.relative_name,
                published.sha256,
            ),
        ).fetchone()
        if audit is not None:
            return
        _validate_existing_identity(published.path, root, published.identity)
        if _validate_existing_target(published.path, root, published.sha256) != published.identity:
            return
        _cleanup_path(published.path, root)
    except (ExportError, OSError, sqlite3.Error):
        return


def _cleanup_path(path: Path, root: Path) -> None:
    try:
        if path.parent.resolve(strict=True) == root and not _is_reparse_point(path):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _ensure_utc(value: datetime | None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise ExportInputError("导出时间必须包含时区。")
    return current.astimezone(UTC)


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExportError("导出审计时间缺少时区。")
    return parsed.astimezone(UTC)
