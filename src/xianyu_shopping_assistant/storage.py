from __future__ import annotations

import json
import sqlite3
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import sleep
from types import CodeType
from typing import Final, TypedDict, cast

from xianyu_shopping_assistant.snapshot_evidence import LATEST_ITEM_SNAPSHOT_EVIDENCE_VIEW_SQL

LATEST_SCHEMA_VERSION: Final = 15


class StorageError(RuntimeError):
    """表示数据库配置或迁移无法安全完成。"""


@dataclass(frozen=True, slots=True)
class Migration:
    """一个按版本顺序执行的不可变数据库迁移。"""

    version: int
    name: str
    statements: tuple[str, ...]
    data_step: str | None = None
    data_step_version: int | None = None
    data_step_material: str | None = None


_BACKFILL_SELECTION_PROFILES_V1_MATERIAL: Final = (
    '{"algorithm":"selection_profile_backfill","conformance_cases":['
    "{}"
    ',{"condition_terms":["  九五Ｓ新  ","九五s新","近乎全新"],'
    '"max_price_cents":250000,"min_price_cents":200000}'
    ',{"condition_terms":[],"max_price_cents":100000000000,"min_price_cents":0}'
    ',{"min_price_cents":true}'
    ',{"max_price_cents":1,"min_price_cents":2}'
    ',{"condition_terms":"九五新"}'
    ',{"condition_terms":["---"]}'
    ',{"condition_terms":["1","2","3","4","5","6","7","8","9","10","11"]}'
    '],"max_condition_terms":10,"max_price_cents":100000000000,"max_term_length":40,'
    '"normalization":["NFKC","strip","casefold","collapse_whitespace",'
    '"require_alnum","sorted_unique"],"profile_version":1}'
)


class _SelectionProfileBackfillSpecification(TypedDict):
    algorithm: str
    conformance_cases: list[object]
    max_condition_terms: int
    max_price_cents: int
    max_term_length: int
    normalization: list[str]
    profile_version: int


_MIGRATIONS: Final = (
    Migration(
        version=1,
        name="initial_research_schema",
        statements=(
            """
            CREATE TABLE research_job (
                job_id TEXT PRIMARY KEY CHECK (length(job_id) = 32),
                normalized_request_hash TEXT NOT NULL CHECK (length(normalized_request_hash) = 64),
                original_keyword TEXT NOT NULL CHECK (length(trim(original_keyword)) > 0),
                requirement_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(requirement_json)),
                state TEXT NOT NULL CHECK (state IN (
                    'queued', 'collecting_search', 'collecting_details', 'waiting_budget',
                    'awaiting_shortlist', 'enriching', 'completed', 'partial',
                    'paused_login', 'paused_risk', 'failed', 'cancelled'
                )),
                coverage_state TEXT NOT NULL DEFAULT 'not_started'
                    CHECK (coverage_state IN ('not_started', 'collecting', 'complete', 'partial')),
                cache_reused INTEGER NOT NULL DEFAULT 0 CHECK (cache_reused IN (0, 1)),
                cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                resume_at TEXT,
                pause_reason TEXT,
                coverage_conclusion TEXT
            ) STRICT
            """,
            """
            CREATE INDEX research_job_cache_lookup
            ON research_job(normalized_request_hash, created_at DESC)
            """,
            """
            CREATE INDEX research_job_stable_page
            ON research_job(created_at DESC, job_id DESC)
            """,
            """
            CREATE INDEX research_job_active_state
            ON research_job(state, updated_at)
            WHERE state NOT IN ('completed', 'partial', 'failed', 'cancelled')
            """,
            """
            CREATE TABLE query_variant (
                query_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 2),
                keyword TEXT NOT NULL CHECK (length(trim(keyword)) > 0),
                state TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending', 'collecting', 'completed', 'partial')),
                coverage_state TEXT NOT NULL DEFAULT 'not_started'
                    CHECK (coverage_state IN ('not_started', 'collecting', 'complete', 'partial')),
                page_count INTEGER NOT NULL DEFAULT 0 CHECK (page_count >= 0),
                raw_item_count INTEGER NOT NULL DEFAULT 0 CHECK (raw_item_count >= 0),
                unique_item_count INTEGER NOT NULL DEFAULT 0 CHECK (unique_item_count >= 0),
                relevant_item_count INTEGER NOT NULL DEFAULT 0 CHECK (relevant_item_count >= 0),
                stop_reason TEXT CHECK (stop_reason IS NULL OR stop_reason IN (
                    'natural_end', 'duplicate_page', 'two_pages_without_new_items', 'page_cap',
                    'budget_wait', 'cancelled', 'login_required', 'risk_detected',
                    'fetch_error', 'parse_error'
                )),
                started_at TEXT,
                finished_at TEXT,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                UNIQUE (job_id, position),
                UNIQUE (job_id, keyword),
                UNIQUE (query_id, job_id)
            ) STRICT
            """,
            """
            CREATE INDEX query_variant_job_state
            ON query_variant(job_id, state, position)
            """,
            """
            CREATE TABLE search_page (
                page_id INTEGER PRIMARY KEY,
                query_id INTEGER NOT NULL,
                page_number INTEGER NOT NULL CHECK (page_number BETWEEN 1 AND 200),
                cursor_in TEXT,
                cursor_out TEXT,
                content_fingerprint TEXT NOT NULL CHECK (length(content_fingerprint) = 64),
                raw_item_count INTEGER NOT NULL CHECK (raw_item_count >= 0),
                new_item_count INTEGER NOT NULL CHECK (new_item_count >= 0),
                platform_item_count INTEGER CHECK (platform_item_count IS NULL OR platform_item_count >= 0),
                source TEXT NOT NULL CHECK (source IN ('network_response', 'dom_fallback')),
                parsed_snapshot_json TEXT NOT NULL CHECK (json_valid(parsed_snapshot_json)),
                fetched_at TEXT NOT NULL,
                FOREIGN KEY (query_id) REFERENCES query_variant(query_id) ON DELETE CASCADE,
                UNIQUE (query_id, page_number),
                UNIQUE (page_id, query_id)
            ) STRICT
            """,
            """
            CREATE INDEX search_page_fingerprint
            ON search_page(query_id, content_fingerprint)
            """,
            """
            CREATE TABLE catalog_item (
                item_id TEXT PRIMARY KEY CHECK (length(item_id) BETWEEN 1 AND 128),
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            ) STRICT
            """,
            """
            CREATE TABLE item_snapshot (
                snapshot_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                query_id INTEGER NOT NULL,
                page_id INTEGER NOT NULL,
                item_id TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                list_position INTEGER NOT NULL CHECK (list_position >= 1),
                title TEXT NOT NULL,
                price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
                original_price_cents INTEGER CHECK (original_price_cents IS NULL OR original_price_cents >= 0),
                region TEXT,
                thumbnail_url TEXT,
                content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
                list_snapshot_json TEXT NOT NULL CHECK (json_valid(list_snapshot_json)),
                FOREIGN KEY (query_id, job_id) REFERENCES query_variant(query_id, job_id) ON DELETE CASCADE,
                FOREIGN KEY (page_id, query_id) REFERENCES search_page(page_id, query_id) ON DELETE CASCADE,
                FOREIGN KEY (item_id) REFERENCES catalog_item(item_id) ON DELETE RESTRICT,
                UNIQUE (page_id, list_position)
            ) STRICT
            """,
            """
            CREATE INDEX item_snapshot_item_time
            ON item_snapshot(item_id, captured_at DESC)
            """,
            """
            CREATE INDEX item_snapshot_page_position
            ON item_snapshot(page_id, list_position)
            """,
            """
            CREATE TABLE query_item (
                query_id INTEGER NOT NULL,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                first_page_id INTEGER NOT NULL,
                first_position INTEGER NOT NULL CHECK (first_position >= 1),
                discovered_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (query_id, item_id),
                FOREIGN KEY (query_id, job_id) REFERENCES query_variant(query_id, job_id) ON DELETE CASCADE,
                FOREIGN KEY (first_page_id, query_id) REFERENCES search_page(page_id, query_id) ON DELETE CASCADE,
                FOREIGN KEY (item_id) REFERENCES catalog_item(item_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE INDEX query_item_job_item
            ON query_item(job_id, item_id)
            """,
            """
            CREATE TABLE research_item (
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                first_query_id INTEGER NOT NULL,
                relevance TEXT NOT NULL DEFAULT 'uncertain'
                    CHECK (relevance IN ('relevant', 'uncertain', 'excluded')),
                exclusion_reason TEXT,
                detail_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (detail_status IN ('pending', 'succeeded', 'failed', 'not_applicable')),
                score REAL,
                rank_position INTEGER CHECK (rank_position IS NULL OR rank_position >= 1),
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (job_id, item_id),
                FOREIGN KEY (first_query_id, job_id) REFERENCES query_variant(query_id, job_id) ON DELETE CASCADE,
                FOREIGN KEY (item_id) REFERENCES catalog_item(item_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE INDEX research_item_review_queue
            ON research_item(job_id, relevance, detail_status, score DESC)
            """,
            """
            CREATE INDEX research_item_stable_score
            ON research_item(job_id, score DESC, item_id)
            """,
            """
            CREATE TABLE candidate_enrichment (
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                shortlist_rank INTEGER NOT NULL CHECK (shortlist_rank >= 1),
                seller_requested INTEGER NOT NULL DEFAULT 0 CHECK (seller_requested IN (0, 1)),
                image_requested INTEGER NOT NULL DEFAULT 0 CHECK (image_requested IN (0, 1)),
                seller_status TEXT NOT NULL DEFAULT 'not_requested' CHECK (seller_status IN (
                    'not_requested', 'pending', 'collecting', 'succeeded', 'failed', 'skipped'
                )),
                image_status TEXT NOT NULL DEFAULT 'not_requested' CHECK (image_status IN (
                    'not_requested', 'pending', 'collecting', 'succeeded', 'failed', 'skipped'
                )),
                requested_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (job_id, item_id),
                FOREIGN KEY (job_id, item_id) REFERENCES research_item(job_id, item_id) ON DELETE CASCADE,
                UNIQUE (job_id, shortlist_rank),
                CHECK (seller_requested = 1 OR image_requested = 1),
                CHECK (image_requested = 0 OR seller_requested = 1),
                CHECK (
                    (seller_requested = 0 AND seller_status = 'not_requested')
                    OR (seller_requested = 1 AND seller_status != 'not_requested')
                ),
                CHECK (
                    (image_requested = 0 AND image_status = 'not_requested')
                    OR (image_requested = 1 AND image_status != 'not_requested')
                )
            ) STRICT
            """,
            """
            CREATE INDEX candidate_enrichment_pending
            ON candidate_enrichment(job_id, seller_status, image_status, shortlist_rank)
            """,
            """
            CREATE TABLE seller (
                seller_id TEXT PRIMARY KEY CHECK (length(seller_id) BETWEEN 1 AND 128),
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            ) STRICT
            """,
            """
            CREATE TABLE seller_attempt (
                seller_attempt_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                seller_id TEXT NOT NULL,
                budget_event_id INTEGER NOT NULL UNIQUE,
                attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                status TEXT NOT NULL CHECK (status IN (
                    'reserved', 'started', 'succeeded', 'transient_failure',
                    'permanent_failure', 'paused_login', 'paused_risk', 'cancelled'
                )),
                reserved_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                error_code TEXT,
                safe_details_json TEXT NOT NULL DEFAULT '{}'
                    CHECK (json_valid(safe_details_json) AND json_type(safe_details_json) = 'object'),
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                FOREIGN KEY (seller_id) REFERENCES seller(seller_id) ON DELETE RESTRICT,
                FOREIGN KEY (budget_event_id, job_id)
                    REFERENCES budget_event(budget_event_id, job_id) ON DELETE RESTRICT,
                UNIQUE (job_id, seller_id, attempt_number),
                UNIQUE (seller_attempt_id, job_id, seller_id),
                CHECK (status = 'reserved' OR started_at IS NOT NULL),
                CHECK (status IN ('reserved', 'started') OR finished_at IS NOT NULL)
            ) STRICT
            """,
            """
            CREATE INDEX seller_attempt_resume
            ON seller_attempt(job_id, status, reserved_at)
            """,
            """
            CREATE TABLE seller_snapshot (
                seller_snapshot_id INTEGER PRIMARY KEY,
                seller_attempt_id INTEGER NOT NULL UNIQUE,
                job_id TEXT NOT NULL,
                seller_id TEXT NOT NULL,
                display_name TEXT,
                public_metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(public_metrics_json)),
                collected_at TEXT NOT NULL,
                FOREIGN KEY (seller_attempt_id, job_id, seller_id)
                    REFERENCES seller_attempt(seller_attempt_id, job_id, seller_id) ON DELETE CASCADE,
                UNIQUE (job_id, seller_id)
            ) STRICT
            """,
            """
            CREATE INDEX seller_snapshot_job_outcome
            ON seller_snapshot(job_id, collected_at)
            """,
            """
            CREATE TABLE detail_attempt (
                attempt_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                budget_event_id INTEGER NOT NULL UNIQUE,
                attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                status TEXT NOT NULL CHECK (status IN (
                    'reserved', 'started', 'succeeded', 'transient_failure', 'permanent_failure',
                    'paused_login', 'paused_risk', 'cancelled'
                )),
                reserved_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                error_code TEXT,
                safe_details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(safe_details_json)),
                FOREIGN KEY (job_id, item_id) REFERENCES research_item(job_id, item_id) ON DELETE CASCADE,
                FOREIGN KEY (budget_event_id, job_id)
                    REFERENCES budget_event(budget_event_id, job_id) ON DELETE RESTRICT,
                UNIQUE (job_id, item_id, attempt_number),
                UNIQUE (attempt_id, job_id, item_id),
                CHECK (status = 'reserved' OR started_at IS NOT NULL),
                CHECK (status IN ('reserved', 'started') OR finished_at IS NOT NULL)
            ) STRICT
            """,
            """
            CREATE INDEX detail_attempt_resume
            ON detail_attempt(job_id, status, reserved_at)
            """,
            """
            CREATE TABLE item_detail (
                detail_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                attempt_id INTEGER NOT NULL UNIQUE,
                seller_id TEXT,
                collected_at TEXT NOT NULL,
                title TEXT NOT NULL,
                price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
                original_price_cents INTEGER CHECK (original_price_cents IS NULL OR original_price_cents >= 0),
                description TEXT NOT NULL,
                condition_text TEXT,
                published_at TEXT,
                interaction_metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(interaction_metrics_json)),
                detail_snapshot_json TEXT NOT NULL CHECK (json_valid(detail_snapshot_json)),
                FOREIGN KEY (job_id, item_id) REFERENCES research_item(job_id, item_id) ON DELETE CASCADE,
                FOREIGN KEY (attempt_id, job_id, item_id)
                    REFERENCES detail_attempt(attempt_id, job_id, item_id) ON DELETE CASCADE,
                FOREIGN KEY (seller_id) REFERENCES seller(seller_id) ON DELETE RESTRICT,
                UNIQUE (job_id, item_id),
                UNIQUE (detail_id, job_id, item_id)
            ) STRICT
            """,
            """
            CREATE INDEX item_detail_seller
            ON item_detail(job_id, seller_id)
            """,
            """
            CREATE INDEX item_detail_price
            ON item_detail(job_id, price_cents, item_id)
            """,
            """
            CREATE TABLE item_image (
                image_id INTEGER PRIMARY KEY,
                detail_id INTEGER NOT NULL,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                position INTEGER NOT NULL CHECK (position >= 1),
                source_url TEXT NOT NULL,
                source_host TEXT NOT NULL CHECK (source_host IN (
                    'gw.alicdn.com', 'img.alicdn.com', 'g-search1.alicdn.com'
                )),
                status TEXT NOT NULL CHECK (status IN ('metadata_only', 'cached', 'rejected', 'failed')),
                mime_type TEXT CHECK (mime_type IS NULL OR mime_type IN ('image/jpeg', 'image/png', 'image/webp')),
                byte_size INTEGER CHECK (byte_size IS NULL OR byte_size >= 0),
                width INTEGER CHECK (width IS NULL OR width >= 1),
                height INTEGER CHECK (height IS NULL OR height >= 1),
                sha256 TEXT CHECK (sha256 IS NULL OR length(sha256) = 64),
                cached_name TEXT CHECK (
                    cached_name IS NULL OR (
                        length(cached_name) BETWEEN 1 AND 255
                        AND instr(cached_name, '..') = 0
                        AND instr(cached_name, ':') = 0
                        AND instr(cached_name, '/') = 0
                        AND instr(cached_name, char(92)) = 0
                    )
                ),
                rejection_reason TEXT,
                collected_at TEXT,
                FOREIGN KEY (detail_id, job_id, item_id)
                    REFERENCES item_detail(detail_id, job_id, item_id) ON DELETE CASCADE,
                UNIQUE (job_id, item_id, position),
                CHECK (
                    status != 'cached' OR (
                        byte_size BETWEEN 1 AND 5242880
                        AND width BETWEEN 1 AND 1600
                        AND height BETWEEN 1 AND 1600
                        AND mime_type IS NOT NULL
                        AND sha256 IS NOT NULL
                        AND cached_name IS NOT NULL
                    )
                )
            ) STRICT
            """,
            """
            CREATE INDEX item_image_job_status
            ON item_image(job_id, status, item_id)
            """,
            """
            CREATE TABLE budget_event (
                budget_event_id INTEGER PRIMARY KEY,
                reservation_id TEXT NOT NULL UNIQUE CHECK (length(reservation_id) BETWEEN 1 AND 128),
                job_id TEXT,
                navigation_kind TEXT NOT NULL CHECK (navigation_kind IN ('search', 'detail', 'seller')),
                units INTEGER NOT NULL DEFAULT 1 CHECK (units >= 1),
                reserved_at TEXT NOT NULL,
                platform_called_at TEXT,
                outcome TEXT NOT NULL DEFAULT 'reserved' CHECK (outcome IN (
                    'reserved', 'platform_called', 'completed', 'failed', 'cancelled_without_call'
                )),
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE SET NULL,
                UNIQUE (budget_event_id, job_id)
            ) STRICT
            """,
            """
            CREATE INDEX budget_event_window
            ON budget_event(navigation_kind, reserved_at)
            """,
            """
            CREATE INDEX budget_event_job
            ON budget_event(job_id, navigation_kind, reserved_at)
            """,
            """
            CREATE TABLE risk_state (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
                reason_code TEXT,
                detected_at TEXT,
                cleared_at TEXT,
                clear_confirmation TEXT,
                updated_at TEXT NOT NULL,
                CHECK (paused = 0 OR (reason_code IS NOT NULL AND detected_at IS NOT NULL))
            ) STRICT
            """,
            """
            INSERT INTO risk_state(singleton_id, paused, updated_at)
            VALUES (1, 0, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            """,
            """
            CREATE TABLE risk_event (
                risk_event_id INTEGER PRIMARY KEY,
                job_id TEXT,
                event_kind TEXT NOT NULL CHECK (event_kind IN (
                    'challenge', 'http_403', 'http_429', 'login_required', 'business_risk'
                )),
                detected_at TEXT NOT NULL,
                safe_details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(safe_details_json)),
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE SET NULL
            ) STRICT
            """,
            """
            CREATE INDEX risk_event_time
            ON risk_event(detected_at DESC)
            """,
            """
            CREATE TABLE worker_lease (
                lease_name TEXT PRIMARY KEY CHECK (lease_name = 'platform'),
                owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 128),
                acquired_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                fencing_token INTEGER NOT NULL CHECK (fencing_token >= 1)
            ) STRICT
            """,
            """
            CREATE INDEX worker_lease_expiry
            ON worker_lease(expires_at)
            """,
            """
            CREATE TABLE export_record (
                export_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                format TEXT NOT NULL CHECK (format IN ('jsonl', 'csv')),
                relative_name TEXT NOT NULL CHECK (
                    length(relative_name) BETWEEN 1 AND 255
                    AND instr(relative_name, '..') = 0
                    AND instr(relative_name, ':') = 0
                    AND instr(relative_name, '/') = 0
                    AND instr(relative_name, char(92)) = 0
                ),
                record_count INTEGER NOT NULL CHECK (record_count >= 0),
                sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
                created_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                UNIQUE (job_id, format, relative_name)
            ) STRICT
            """,
            """
            CREATE INDEX export_record_job_time
            ON export_record(job_id, created_at DESC)
            """,
        ),
    ),
    Migration(
        version=2,
        name="add_job_revision",
        statements=(
            """
            ALTER TABLE research_job
            ADD COLUMN revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
            """,
            """
            ALTER TABLE query_variant
            ADD COLUMN revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
            """,
        ),
    ),
    Migration(
        version=3,
        name="add_persistent_safety_gates",
        statements=(
            """
            ALTER TABLE budget_event
            ADD COLUMN job_revision INTEGER NOT NULL DEFAULT 0 CHECK (job_revision >= 0)
            """,
            """
            CREATE TABLE platform_gate (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                login_paused INTEGER NOT NULL DEFAULT 0 CHECK (login_paused IN (0, 1)),
                reason_code TEXT,
                detected_at TEXT,
                cleared_at TEXT,
                clear_confirmation TEXT,
                active_operation_id TEXT,
                active_operation_kind TEXT,
                active_operation_phase TEXT,
                active_job_id TEXT,
                active_acquired_at TEXT,
                active_called_at TEXT,
                updated_at TEXT NOT NULL,
                CHECK (login_paused = 0 OR (reason_code IS NOT NULL AND detected_at IS NOT NULL)),
                CHECK (
                    CASE
                        WHEN active_operation_id IS NULL THEN
                            active_operation_kind IS NULL
                            AND active_operation_phase IS NULL
                            AND active_job_id IS NULL
                            AND active_acquired_at IS NULL
                            AND active_called_at IS NULL
                        ELSE
                            length(active_operation_id) BETWEEN 1 AND 128
                            AND active_operation_kind IS NOT NULL
                            AND active_operation_kind IN ('login', 'search', 'detail', 'seller')
                            AND active_operation_phase IS NOT NULL
                            AND active_operation_phase IN ('reserved', 'platform_called')
                            AND active_acquired_at IS NOT NULL
                            AND (
                                (active_operation_kind = 'login' AND active_job_id IS NULL)
                                OR (
                                    active_operation_kind IN ('search', 'detail', 'seller')
                                    AND active_job_id IS NOT NULL
                                )
                            )
                            AND (
                                (
                                    active_operation_phase = 'reserved'
                                    AND active_called_at IS NULL
                                )
                                OR (
                                    active_operation_phase = 'platform_called'
                                    AND active_called_at IS NOT NULL
                                )
                            )
                    END
                ),
                FOREIGN KEY (active_job_id) REFERENCES research_job(job_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            INSERT INTO platform_gate(singleton_id, login_paused, updated_at)
            VALUES (1, 0, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            """,
            """
            UPDATE platform_gate
            SET login_paused = 1, reason_code = 'legacy_paused_login',
                detected_at = COALESCE(
                    (SELECT min(updated_at) FROM research_job WHERE state = 'paused_login'),
                    updated_at
                ),
                cleared_at = NULL, clear_confirmation = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE singleton_id = 1
              AND EXISTS (SELECT 1 FROM research_job WHERE state = 'paused_login')
            """,
            """
            UPDATE risk_state
            SET paused = 1, reason_code = 'legacy_paused_risk',
                detected_at = COALESCE(
                    (SELECT min(updated_at) FROM research_job WHERE state = 'paused_risk'),
                    updated_at
                ),
                cleared_at = NULL, clear_confirmation = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE singleton_id = 1 AND paused = 0
              AND EXISTS (SELECT 1 FROM research_job WHERE state = 'paused_risk')
            """,
            """
            UPDATE research_job
            SET state = CASE
                    WHEN coverage_state = 'not_started' THEN 'failed'
                    ELSE 'partial'
                END,
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN 'not_started'
                    ELSE 'partial'
                END,
                resume_at = NULL,
                pause_reason = NULL,
                coverage_conclusion = '安全架构升级前的暂停任务缺少可验证恢复检查点，已保守结束；已有数据仅作部分覆盖。',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                finished_at = COALESCE(finished_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                revision = revision + 1
            WHERE state IN ('waiting_budget', 'paused_login', 'paused_risk')
            """,
            """
            UPDATE research_job
            SET resume_at = NULL
            WHERE state NOT IN ('waiting_budget', 'paused_login', 'paused_risk')
              AND resume_at IS NOT NULL
            """,
            """
            ALTER TABLE research_job
            ADD COLUMN blocked_from_state TEXT CHECK (
                CASE
                    WHEN state = 'waiting_budget' THEN
                        blocked_from_state IS NOT NULL AND blocked_from_state IN (
                            'collecting_search', 'collecting_details', 'enriching'
                        ) AND resume_at IS NOT NULL
                    WHEN state IN ('paused_login', 'paused_risk') THEN
                        blocked_from_state IS NOT NULL AND blocked_from_state IN (
                            'queued', 'collecting_search', 'collecting_details',
                            'awaiting_shortlist', 'enriching'
                        ) AND (
                            resume_at IS NULL OR blocked_from_state IN (
                                'collecting_search', 'collecting_details', 'enriching'
                            )
                        )
                    ELSE blocked_from_state IS NULL AND resume_at IS NULL
                END
            )
            """,
            """
            UPDATE budget_event
            SET outcome = 'cancelled_without_call'
            WHERE outcome = 'reserved'
            """,
            """
            UPDATE budget_event
            SET outcome = 'failed'
            WHERE outcome = 'platform_called'
            """,
            """
            CREATE UNIQUE INDEX budget_event_single_inflight
            ON budget_event((1))
            WHERE outcome IN ('reserved', 'platform_called')
            """,
            """
            CREATE INDEX budget_event_called_window
            ON budget_event(navigation_kind, platform_called_at)
            WHERE platform_called_at IS NOT NULL
            """,
        ),
    ),
    Migration(
        version=4,
        name="add_worker_fencing_and_recovery_quarantine",
        statements=(
            """
            ALTER TABLE budget_event
            ADD COLUMN worker_owner_id TEXT CHECK (
                worker_owner_id IS NULL OR length(worker_owner_id) BETWEEN 1 AND 128
            )
            """,
            """
            ALTER TABLE budget_event
            ADD COLUMN worker_fencing_token INTEGER CHECK (
                (worker_owner_id IS NULL AND worker_fencing_token IS NULL)
                OR (
                    worker_owner_id IS NOT NULL
                    AND worker_fencing_token IS NOT NULL
                    AND worker_fencing_token >= 1
                )
            )
            """,
            """
            ALTER TABLE platform_gate
            ADD COLUMN active_worker_owner_id TEXT CHECK (
                active_worker_owner_id IS NULL
                OR length(active_worker_owner_id) BETWEEN 1 AND 128
            )
            """,
            """
            ALTER TABLE platform_gate
            ADD COLUMN active_fencing_token INTEGER CHECK (
                (active_worker_owner_id IS NULL AND active_fencing_token IS NULL)
                OR (
                    active_worker_owner_id IS NOT NULL
                    AND active_fencing_token IS NOT NULL
                    AND active_fencing_token >= 1
                )
            )
            """,
            """
            ALTER TABLE platform_gate
            ADD COLUMN quarantine_until TEXT
            """,
            """
            ALTER TABLE platform_gate
            ADD COLUMN quarantine_reason TEXT CHECK (
                (quarantine_until IS NULL AND quarantine_reason IS NULL)
                OR (quarantine_until IS NOT NULL AND quarantine_reason IS NOT NULL)
            )
            """,
            """
            UPDATE budget_event
            SET outcome = 'completed'
            WHERE outcome = 'platform_called'
              AND navigation_kind = 'detail'
              AND EXISTS (
                    SELECT 1
                    FROM detail_attempt a
                    JOIN item_detail d ON d.attempt_id = a.attempt_id
                    WHERE a.budget_event_id = budget_event.budget_event_id
                      AND a.status = 'succeeded'
                )
            """,
            """
            UPDATE research_item
            SET detail_status = 'succeeded'
            WHERE EXISTS (
                SELECT 1
                FROM detail_attempt a
                JOIN item_detail d ON d.attempt_id = a.attempt_id
                JOIN budget_event b ON b.budget_event_id = a.budget_event_id
                WHERE a.job_id = research_item.job_id
                  AND a.item_id = research_item.item_id
                  AND a.status = 'succeeded'
                  AND b.outcome = 'completed'
            )
            """,
            """
            UPDATE budget_event
            SET outcome = 'completed'
            WHERE outcome = 'platform_called'
              AND navigation_kind = 'seller'
              AND EXISTS (
                    SELECT 1
                    FROM seller_attempt a
                    JOIN seller_snapshot s ON s.seller_attempt_id = a.seller_attempt_id
                    WHERE a.budget_event_id = budget_event.budget_event_id
                      AND a.status = 'succeeded'
                )
            """,
            """
            UPDATE candidate_enrichment
            SET seller_status = 'succeeded',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE seller_requested = 1
              AND EXISTS (
                    SELECT 1
                    FROM item_detail d
                    JOIN seller_attempt a
                      ON a.job_id = d.job_id AND a.seller_id = d.seller_id
                    JOIN seller_snapshot s ON s.seller_attempt_id = a.seller_attempt_id
                    JOIN budget_event b ON b.budget_event_id = a.budget_event_id
                    WHERE d.job_id = candidate_enrichment.job_id
                      AND d.item_id = candidate_enrichment.item_id
                      AND a.status = 'succeeded'
                      AND b.outcome = 'completed'
                )
            """,
            """
            UPDATE platform_gate
            SET quarantine_until = strftime(
                    '%Y-%m-%dT%H:%M:%fZ', 'now', '+240 seconds'
                ),
                quarantine_reason = 'legacy_inflight_recovery',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE singleton_id = 1
              AND (
                  active_operation_kind = 'login'
                  OR EXISTS (
                      SELECT 1 FROM budget_event
                      WHERE reservation_id = platform_gate.active_operation_id
                        AND outcome = 'platform_called'
                  )
                  OR EXISTS (
                      SELECT 1 FROM budget_event WHERE outcome = 'platform_called'
                  )
              )
            """,
            """
            UPDATE detail_attempt
            SET status = CASE
                    WHEN (
                        SELECT outcome FROM budget_event
                        WHERE budget_event_id = detail_attempt.budget_event_id
                    ) = 'platform_called' THEN 'permanent_failure'
                    ELSE 'cancelled'
                END,
                started_at = COALESCE(started_at, reserved_at),
                finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                error_code = CASE
                    WHEN (
                        SELECT outcome FROM budget_event
                        WHERE budget_event_id = detail_attempt.budget_event_id
                    ) = 'platform_called' THEN 'worker_crash_after_platform_call'
                    ELSE 'worker_crash_before_platform_call'
                END
            WHERE budget_event_id IN (
                    SELECT budget_event_id FROM budget_event
                    WHERE navigation_kind = 'detail'
                      AND outcome IN ('reserved', 'platform_called')
                )
              AND status IN ('reserved', 'started', 'succeeded')
            """,
            """
            UPDATE research_item
            SET detail_status = CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM detail_attempt a
                        WHERE a.job_id = research_item.job_id
                          AND a.item_id = research_item.item_id
                          AND a.status = 'permanent_failure'
                    ) THEN 'failed'
                    ELSE 'pending'
                END
            WHERE EXISTS (
                SELECT 1
                FROM detail_attempt a
                JOIN budget_event b ON b.budget_event_id = a.budget_event_id
                WHERE a.job_id = research_item.job_id
                  AND a.item_id = research_item.item_id
                  AND b.outcome IN ('reserved', 'platform_called')
            )
              AND detail_status != 'not_applicable'
            """,
            """
            UPDATE seller_attempt
            SET status = CASE
                    WHEN (
                        SELECT outcome FROM budget_event
                        WHERE budget_event_id = seller_attempt.budget_event_id
                    ) = 'platform_called' THEN 'permanent_failure'
                    ELSE 'cancelled'
                END,
                started_at = COALESCE(started_at, reserved_at),
                finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                error_code = CASE
                    WHEN (
                        SELECT outcome FROM budget_event
                        WHERE budget_event_id = seller_attempt.budget_event_id
                    ) = 'platform_called' THEN 'worker_crash_after_platform_call'
                    ELSE 'worker_crash_before_platform_call'
                END
            WHERE budget_event_id IN (
                    SELECT budget_event_id FROM budget_event
                    WHERE navigation_kind = 'seller'
                      AND outcome IN ('reserved', 'platform_called')
                )
              AND status IN ('reserved', 'started', 'succeeded')
            """,
            """
            UPDATE candidate_enrichment
            SET seller_status = CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM item_detail d
                        JOIN seller_attempt a
                          ON a.job_id = d.job_id AND a.seller_id = d.seller_id
                        WHERE d.job_id = candidate_enrichment.job_id
                          AND d.item_id = candidate_enrichment.item_id
                          AND a.status = 'permanent_failure'
                    ) THEN 'failed'
                    ELSE 'pending'
                END,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE seller_requested = 1
              AND seller_status IN ('pending', 'collecting')
              AND EXISTS (
                    SELECT 1
                    FROM item_detail d
                    JOIN seller_attempt a
                      ON a.job_id = d.job_id AND a.seller_id = d.seller_id
                    JOIN budget_event b ON b.budget_event_id = a.budget_event_id
                    WHERE d.job_id = candidate_enrichment.job_id
                      AND d.item_id = candidate_enrichment.item_id
                      AND b.outcome IN ('reserved', 'platform_called')
                )
            """,
            """
            UPDATE query_variant
            SET state = 'partial',
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                END,
                stop_reason = 'fetch_error',
                finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE job_id IN (
                    SELECT DISTINCT job_id FROM budget_event
                    WHERE navigation_kind = 'search'
                      AND outcome = 'platform_called'
                      AND job_id IS NOT NULL
                )
              AND state IN ('pending', 'collecting')
            """,
            """
            UPDATE research_job
            SET state = 'partial',
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                END,
                blocked_from_state = NULL, resume_at = NULL,
                pause_reason = NULL,
                coverage_conclusion = '旧进程在平台调用后中断，结果未知且禁止自动重放。',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE job_id = (
                    SELECT active_job_id FROM platform_gate
                    WHERE singleton_id = 1
                      AND active_operation_kind IN ('search', 'detail', 'seller')
                      AND active_operation_phase = 'platform_called'
                      AND EXISTS (
                          SELECT 1 FROM budget_event
                          WHERE reservation_id = platform_gate.active_operation_id
                            AND outcome = 'platform_called'
                      )
                )
              AND state NOT IN ('completed', 'partial', 'failed', 'cancelled')
            """,
            """
            UPDATE research_job
            SET state = CASE
                    WHEN coverage_state = 'not_started' THEN 'failed' ELSE 'partial'
                END,
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN 'not_started' ELSE 'partial'
                END,
                blocked_from_state = NULL, resume_at = NULL,
                pause_reason = NULL,
                coverage_conclusion = '旧进程存在无法归属的已调用账本，结果未知且禁止自动重放。',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE job_id IN (
                    SELECT DISTINCT job_id FROM budget_event
                    WHERE outcome = 'platform_called' AND job_id IS NOT NULL
                )
              AND state NOT IN ('completed', 'partial', 'failed', 'cancelled')
            """,
            """
            UPDATE platform_gate
            SET login_paused = 1,
                reason_code = 'login_operation_interrupted',
                detected_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                cleared_at = NULL, clear_confirmation = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE singleton_id = 1 AND active_operation_kind = 'login'
            """,
            """
            UPDATE research_job
            SET blocked_from_state = CASE
                    WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                END,
                state = 'paused_login',
                pause_reason = '扫码登录进程中断，需要重新明确扫码。',
                resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                END,
                coverage_conclusion = '登录流程中断导致当前覆盖不完整。',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                started_at = COALESCE(
                    started_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                ),
                revision = revision + 1
            WHERE (
                    SELECT active_operation_kind FROM platform_gate WHERE singleton_id = 1
                ) = 'login'
              AND state IN (
                  'queued', 'collecting_search', 'collecting_details',
                  'waiting_budget', 'awaiting_shortlist', 'enriching'
              )
            """,
            """
            UPDATE budget_event
            SET outcome = 'cancelled_without_call'
            WHERE outcome = 'reserved'
            """,
            """
            UPDATE budget_event
            SET outcome = 'failed'
            WHERE outcome = 'platform_called'
            """,
            """
            UPDATE platform_gate
            SET active_operation_id = NULL, active_operation_kind = NULL,
                active_operation_phase = NULL, active_job_id = NULL,
                active_acquired_at = NULL, active_called_at = NULL,
                active_worker_owner_id = NULL, active_fencing_token = NULL,
                quarantine_until = CASE
                    WHEN quarantine_reason = 'legacy_inflight_recovery' THEN strftime(
                        '%Y-%m-%dT%H:%M:%fZ', 'now', '+240 seconds'
                    )
                    ELSE quarantine_until
                END,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE singleton_id = 1
              AND (
                  active_operation_id IS NOT NULL
                  OR quarantine_reason = 'legacy_inflight_recovery'
              )
            """,
            """
            CREATE TRIGGER platform_gate_fencing_shape_insert
            BEFORE INSERT ON platform_gate
            WHEN (
                NEW.active_operation_id IS NULL
                AND (NEW.active_worker_owner_id IS NOT NULL OR NEW.active_fencing_token IS NOT NULL)
            ) OR (
                NEW.active_operation_kind IN ('search', 'detail', 'seller')
                AND EXISTS (SELECT 1 FROM worker_lease WHERE lease_name = 'platform')
                AND (NEW.active_worker_owner_id IS NULL OR NEW.active_fencing_token IS NULL)
            )
            BEGIN
                SELECT RAISE(ABORT, '平台活动槽的 worker fencing 形态无效');
            END
            """,
            """
            CREATE TRIGGER platform_gate_fencing_shape_update
            BEFORE UPDATE ON platform_gate
            WHEN (
                NEW.active_operation_id IS NULL
                AND (NEW.active_worker_owner_id IS NOT NULL OR NEW.active_fencing_token IS NOT NULL)
            ) OR (
                NEW.active_operation_kind IN ('search', 'detail', 'seller')
                AND EXISTS (SELECT 1 FROM worker_lease WHERE lease_name = 'platform')
                AND (NEW.active_worker_owner_id IS NULL OR NEW.active_fencing_token IS NULL)
            )
            BEGIN
                SELECT RAISE(ABORT, '平台活动槽的 worker fencing 形态无效');
            END
            """,
            """
            CREATE TRIGGER platform_gate_ledger_match_update
            BEFORE UPDATE OF active_operation_id, active_operation_kind,
                active_operation_phase, active_job_id,
                active_worker_owner_id, active_fencing_token
            ON platform_gate
            WHEN NEW.active_operation_kind IN ('search', 'detail', 'seller')
              AND NEW.active_worker_owner_id IS NOT NULL
              AND NOT EXISTS (
                    SELECT 1 FROM budget_event b
                    WHERE b.reservation_id = NEW.active_operation_id
                      AND b.job_id = NEW.active_job_id
                      AND b.navigation_kind = NEW.active_operation_kind
                      AND b.outcome = NEW.active_operation_phase
                      AND b.worker_owner_id = NEW.active_worker_owner_id
                      AND b.worker_fencing_token = NEW.active_fencing_token
                )
            BEGIN
                SELECT RAISE(ABORT, '平台活动槽与预算账本 fencing 不一致');
            END
            """,
            """
            CREATE TRIGGER budget_event_fencing_shape_insert
            BEFORE INSERT ON budget_event
            WHEN NEW.outcome IN ('reserved', 'platform_called')
              AND EXISTS (SELECT 1 FROM worker_lease WHERE lease_name = 'platform')
              AND (NEW.worker_owner_id IS NULL OR NEW.worker_fencing_token IS NULL)
            BEGIN
                SELECT RAISE(ABORT, '活动预算事件缺少 worker fencing');
            END
            """,
            """
            CREATE TRIGGER budget_event_fencing_shape_update
            BEFORE UPDATE ON budget_event
            WHEN NEW.outcome IN ('reserved', 'platform_called')
              AND EXISTS (SELECT 1 FROM worker_lease WHERE lease_name = 'platform')
              AND (NEW.worker_owner_id IS NULL OR NEW.worker_fencing_token IS NULL)
            BEGIN
                SELECT RAISE(ABORT, '活动预算事件缺少 worker fencing');
            END
            """,
            """
            CREATE TRIGGER budget_event_authorization_match
            BEFORE UPDATE OF outcome ON budget_event
            WHEN NEW.outcome = 'platform_called'
              AND OLD.outcome = 'reserved'
              AND NOT EXISTS (
                    SELECT 1 FROM platform_gate g
                    WHERE g.singleton_id = 1
                      AND g.active_operation_id = NEW.reservation_id
                      AND g.active_operation_phase = 'reserved'
                      AND g.active_job_id = NEW.job_id
                      AND g.active_operation_kind = NEW.navigation_kind
                      AND (
                            (
                                NEW.worker_owner_id IS NULL
                                AND NEW.worker_fencing_token IS NULL
                                AND g.active_worker_owner_id IS NULL
                                AND g.active_fencing_token IS NULL
                            )
                            OR (
                                g.active_worker_owner_id = NEW.worker_owner_id
                                AND g.active_fencing_token = NEW.worker_fencing_token
                            )
                          )
                )
            BEGIN
                SELECT RAISE(ABORT, '平台调用授权与活动槽 fencing 不一致');
            END
            """,
        ),
    ),
    Migration(
        version=5,
        name="add_analysis_revision_marker",
        statements=(
            """
            ALTER TABLE research_job
            ADD COLUMN analysis_version INTEGER NOT NULL DEFAULT 0 CHECK (analysis_version >= 0)
            """,
            """
            ALTER TABLE research_job
            ADD COLUMN analysis_revision INTEGER NOT NULL DEFAULT 0 CHECK (
                analysis_revision >= 0
                AND analysis_revision <= revision
                AND (
                    (analysis_version = 0 AND analysis_revision = 0)
                    OR (analysis_version > 0 AND analysis_revision > 0)
                )
            )
            """,
        ),
    ),
    Migration(
        version=6,
        name="add_retention_cleanup_indexes",
        statements=(
            """
            CREATE INDEX research_job_retention
            ON research_job(finished_at, job_id)
            WHERE state IN ('completed', 'partial', 'failed', 'cancelled')
              AND finished_at IS NOT NULL
            """,
            """
            CREATE INDEX catalog_item_retention
            ON catalog_item(last_seen_at, item_id)
            """,
            """
            CREATE INDEX seller_retention
            ON seller(last_seen_at, seller_id)
            """,
            """
            CREATE INDEX export_record_relative_name
            ON export_record(relative_name)
            """,
            """
            CREATE INDEX item_image_cached_name
            ON item_image(cached_name)
            WHERE cached_name IS NOT NULL
            """,
            """
            CREATE INDEX query_item_item_lookup
            ON query_item(item_id)
            """,
            """
            CREATE INDEX research_item_item_lookup
            ON research_item(item_id)
            """,
            """
            CREATE INDEX item_detail_seller_lookup
            ON item_detail(seller_id)
            WHERE seller_id IS NOT NULL
            """,
            """
            CREATE INDEX seller_attempt_seller_lookup
            ON seller_attempt(seller_id)
            """,
        ),
    ),
    Migration(
        version=7,
        name="add_candidate_scan_proof",
        statements=(
            """
            CREATE TABLE candidate_scan (
                job_id TEXT PRIMARY KEY,
                snapshot_revision INTEGER NOT NULL CHECK (snapshot_revision >= 0),
                expected_total INTEGER NOT NULL CHECK (expected_total >= 0),
                processed_unique INTEGER NOT NULL DEFAULT 0 CHECK (
                    processed_unique >= 0 AND processed_unique <= expected_total
                ),
                page_count INTEGER NOT NULL DEFAULT 0 CHECK (page_count >= 0),
                next_cursor TEXT CHECK (
                    next_cursor IS NULL OR length(next_cursor) BETWEEN 1 AND 512
                ),
                complete INTEGER NOT NULL DEFAULT 0 CHECK (complete IN (0, 1)),
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                shortlist_bound_at TEXT,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                CHECK (
                    (complete = 0 AND completed_at IS NULL)
                    OR (
                        complete = 1
                        AND completed_at IS NOT NULL
                        AND next_cursor IS NULL
                        AND processed_unique = expected_total
                    )
                ),
                CHECK (shortlist_bound_at IS NULL OR complete = 1)
            ) STRICT
            """,
            """
            CREATE TABLE candidate_scan_item (
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
                returned_at TEXT NOT NULL,
                PRIMARY KEY (job_id, item_id),
                UNIQUE (job_id, ordinal),
                FOREIGN KEY (job_id) REFERENCES candidate_scan(job_id) ON DELETE CASCADE,
                FOREIGN KEY (job_id, item_id)
                    REFERENCES research_item(job_id, item_id) ON DELETE CASCADE
            ) STRICT
            """,
            """
            CREATE INDEX candidate_scan_completion
            ON candidate_scan(complete, shortlist_bound_at, updated_at)
            """,
            """
            CREATE INDEX candidate_scan_item_order
            ON candidate_scan_item(job_id, ordinal)
            """,
        ),
    ),
    Migration(
        version=8,
        name="requeue_legacy_detail_parse_errors",
        statements=(
            """
            UPDATE research_job
            SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE cancel_requested = 0
              AND analysis_version = 0
              AND analysis_revision = 0
              AND (
                    state = 'collecting_details'
                    OR (
                        state IN ('waiting_budget', 'paused_login', 'paused_risk')
                        AND blocked_from_state = 'collecting_details'
                    )
                  )
              AND EXISTS (
                    SELECT 1
                    FROM research_item item
                    JOIN detail_attempt attempt
                      ON attempt.job_id = item.job_id AND attempt.item_id = item.item_id
                    JOIN budget_event event
                      ON event.budget_event_id = attempt.budget_event_id
                     AND event.job_id = attempt.job_id
                    WHERE item.job_id = research_job.job_id
                      AND item.relevance IN ('relevant', 'uncertain')
                      AND item.detail_status = 'failed'
                      AND attempt.status = 'permanent_failure'
                      AND attempt.error_code = 'detail_parse_error'
                      AND attempt.attempt_number = (
                            SELECT max(latest.attempt_number)
                            FROM detail_attempt latest
                            WHERE latest.job_id = attempt.job_id
                              AND latest.item_id = attempt.item_id
                        )
                      AND event.navigation_kind = 'detail'
                      AND event.outcome = 'completed'
                      AND event.platform_called_at IS NOT NULL
                      AND NOT EXISTS (
                            SELECT 1 FROM item_detail detail
                            WHERE detail.job_id = item.job_id
                              AND detail.item_id = item.item_id
                        )
                )
            """,
            """
            UPDATE research_item
            SET detail_status = 'pending'
            WHERE relevance IN ('relevant', 'uncertain')
              AND detail_status = 'failed'
              AND EXISTS (
                    SELECT 1
                    FROM research_job job
                    WHERE job.job_id = research_item.job_id
                      AND job.cancel_requested = 0
                      AND job.analysis_version = 0
                      AND job.analysis_revision = 0
                      AND (
                            job.state = 'collecting_details'
                            OR (
                                job.state IN ('waiting_budget', 'paused_login', 'paused_risk')
                                AND job.blocked_from_state = 'collecting_details'
                            )
                          )
                )
              AND EXISTS (
                    SELECT 1
                    FROM detail_attempt attempt
                    JOIN budget_event event
                      ON event.budget_event_id = attempt.budget_event_id
                     AND event.job_id = attempt.job_id
                    WHERE attempt.job_id = research_item.job_id
                      AND attempt.item_id = research_item.item_id
                      AND attempt.status = 'permanent_failure'
                      AND attempt.error_code = 'detail_parse_error'
                      AND attempt.attempt_number = (
                            SELECT max(latest.attempt_number)
                            FROM detail_attempt latest
                            WHERE latest.job_id = attempt.job_id
                              AND latest.item_id = attempt.item_id
                        )
                      AND event.navigation_kind = 'detail'
                      AND event.outcome = 'completed'
                      AND event.platform_called_at IS NOT NULL
                )
              AND NOT EXISTS (
                    SELECT 1 FROM item_detail detail
                    WHERE detail.job_id = research_item.job_id
                      AND detail.item_id = research_item.item_id
                )
            """,
        ),
    ),
    Migration(
        version=9,
        name="add_two_stage_selection_and_shortlist_refresh",
        statements=(
            """
            CREATE TABLE item_snapshot_v9 (
                snapshot_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                query_id INTEGER NOT NULL,
                page_id INTEGER NOT NULL,
                item_id TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                list_position INTEGER NOT NULL CHECK (list_position >= 1),
                title TEXT,
                price_cents INTEGER CHECK (price_cents IS NULL OR price_cents >= 0),
                original_price_cents INTEGER CHECK (
                    original_price_cents IS NULL OR original_price_cents >= 0
                ),
                region TEXT,
                thumbnail_url TEXT,
                content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
                list_snapshot_json TEXT NOT NULL CHECK (json_valid(list_snapshot_json)),
                FOREIGN KEY (query_id, job_id)
                    REFERENCES query_variant(query_id, job_id) ON DELETE CASCADE,
                FOREIGN KEY (page_id, query_id)
                    REFERENCES search_page(page_id, query_id) ON DELETE CASCADE,
                FOREIGN KEY (item_id) REFERENCES catalog_item(item_id) ON DELETE RESTRICT,
                UNIQUE (page_id, list_position)
            ) STRICT
            """,
            """
            INSERT INTO item_snapshot_v9(
                snapshot_id, job_id, query_id, page_id, item_id, captured_at,
                list_position, title, price_cents, original_price_cents, region,
                thumbnail_url, content_hash, list_snapshot_json
            )
            SELECT
                snapshot_id, job_id, query_id, page_id, item_id, captured_at,
                list_position, title, price_cents, original_price_cents, region,
                thumbnail_url, content_hash, list_snapshot_json
            FROM item_snapshot
            """,
            """
            DROP TABLE item_snapshot
            """,
            """
            ALTER TABLE item_snapshot_v9 RENAME TO item_snapshot
            """,
            """
            CREATE INDEX item_snapshot_item_time
            ON item_snapshot(item_id, captured_at DESC)
            """,
            """
            CREATE INDEX item_snapshot_page_position
            ON item_snapshot(page_id, list_position)
            """,
            """
            CREATE TABLE selection_profile (
                job_id TEXT PRIMARY KEY,
                revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
                profile_hash TEXT NOT NULL CHECK (length(profile_hash) = 64),
                profile_json TEXT NOT NULL CHECK (
                    json_valid(profile_json) AND json_type(profile_json) = 'object'
                ),
                source TEXT NOT NULL CHECK (source IN ('initial', 'refined', 'migrated')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE
            ) STRICT
            """,
            """
            CREATE INDEX selection_profile_updated
            ON selection_profile(updated_at, job_id)
            """,
            """
            ALTER TABLE research_item
            ADD COLUMN detail_selected INTEGER NOT NULL DEFAULT 1
                CHECK (detail_selected IN (0, 1))
            """,
            """
            ALTER TABLE research_item
            ADD COLUMN detail_selection_reason TEXT NOT NULL DEFAULT 'legacy_unfiltered'
                CHECK (length(detail_selection_reason) BETWEEN 1 AND 80)
            """,
            """
            ALTER TABLE research_item
            ADD COLUMN detail_priority INTEGER NOT NULL DEFAULT 0
                CHECK (detail_priority BETWEEN 0 AND 1000)
            """,
            """
            ALTER TABLE research_item
            ADD COLUMN selection_evidence_json TEXT NOT NULL DEFAULT '{}'
                CHECK (
                    json_valid(selection_evidence_json)
                    AND json_type(selection_evidence_json) = 'object'
                )
            """,
            """
            ALTER TABLE research_item
            ADD COLUMN detail_signals_json TEXT NOT NULL DEFAULT '{}'
                CHECK (
                    json_valid(detail_signals_json)
                    AND json_type(detail_signals_json) = 'object'
                )
            """,
            """
            UPDATE research_item
            SET detail_selected = CASE WHEN relevance = 'excluded' THEN 0 ELSE 1 END,
                detail_selection_reason = CASE
                    WHEN relevance = 'excluded' THEN 'relevance_excluded'
                    ELSE 'legacy_unfiltered'
                END,
                detail_priority = CASE
                    WHEN relevance = 'relevant' THEN 0
                    WHEN relevance = 'uncertain' THEN 1
                    ELSE 100
                END
            """,
            """
            CREATE INDEX research_item_detail_funnel
            ON research_item(
                job_id, detail_selected, detail_status, detail_priority,
                first_seen_at, item_id
            )
            """,
            """
            ALTER TABLE item_detail
            ADD COLUMN availability_status TEXT NOT NULL DEFAULT 'unknown'
                CHECK (availability_status IN ('available', 'unavailable', 'unknown'))
            """,
            """
            ALTER TABLE item_detail
            ADD COLUMN public_comments_json TEXT NOT NULL DEFAULT '[]'
                CHECK (
                    json_valid(public_comments_json)
                    AND json_type(public_comments_json) = 'array'
                )
            """,
            """
            ALTER TABLE candidate_enrichment
            ADD COLUMN availability_requested INTEGER NOT NULL DEFAULT 0
                CHECK (availability_requested IN (0, 1))
            """,
            """
            ALTER TABLE candidate_enrichment
            ADD COLUMN availability_status TEXT NOT NULL DEFAULT 'not_requested'
                CHECK (availability_status IN (
                    'not_requested', 'pending', 'collecting', 'succeeded', 'failed', 'skipped'
                ))
            """,
            """
            CREATE TABLE shortlist_refresh_attempt (
                refresh_attempt_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                budget_event_id INTEGER NOT NULL UNIQUE,
                attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                status TEXT NOT NULL CHECK (status IN (
                    'reserved', 'started', 'succeeded', 'transient_failure',
                    'permanent_failure', 'paused_login', 'paused_risk', 'cancelled'
                )),
                reserved_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                error_code TEXT,
                safe_details_json TEXT NOT NULL DEFAULT '{}' CHECK (
                    json_valid(safe_details_json) AND json_type(safe_details_json) = 'object'
                ),
                FOREIGN KEY (job_id, item_id)
                    REFERENCES candidate_enrichment(job_id, item_id) ON DELETE CASCADE,
                FOREIGN KEY (budget_event_id, job_id)
                    REFERENCES budget_event(budget_event_id, job_id) ON DELETE RESTRICT,
                UNIQUE (job_id, item_id, attempt_number),
                UNIQUE (refresh_attempt_id, job_id, item_id),
                CHECK (status = 'reserved' OR started_at IS NOT NULL),
                CHECK (status IN ('reserved', 'started') OR finished_at IS NOT NULL)
            ) STRICT
            """,
            """
            CREATE INDEX shortlist_refresh_attempt_resume
            ON shortlist_refresh_attempt(job_id, status, reserved_at)
            """,
            """
            CREATE TABLE shortlist_refresh_snapshot (
                refresh_snapshot_id INTEGER PRIMARY KEY,
                refresh_attempt_id INTEGER NOT NULL UNIQUE,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                availability_status TEXT NOT NULL CHECK (
                    availability_status IN ('available', 'unavailable', 'unknown')
                ),
                checked_at TEXT NOT NULL,
                title TEXT,
                price_cents INTEGER CHECK (price_cents IS NULL OR price_cents >= 0),
                source TEXT NOT NULL CHECK (source IN ('network_response', 'dom_fallback')),
                refresh_snapshot_json TEXT NOT NULL CHECK (
                    json_valid(refresh_snapshot_json)
                    AND json_type(refresh_snapshot_json) = 'object'
                ),
                FOREIGN KEY (refresh_attempt_id, job_id, item_id)
                    REFERENCES shortlist_refresh_attempt(
                        refresh_attempt_id, job_id, item_id
                    ) ON DELETE CASCADE,
                UNIQUE (job_id, item_id)
            ) STRICT
            """,
            """
            CREATE INDEX shortlist_refresh_snapshot_job_time
            ON shortlist_refresh_snapshot(job_id, checked_at, item_id)
            """,
        ),
    ),
    Migration(
        version=10,
        name="backfill_selection_profiles_and_restore_candidate_scan",
        statements=(
            """
            CREATE INDEX item_snapshot_job_item_latest
            ON item_snapshot(job_id, item_id, snapshot_id DESC)
            """,
            f"""
            CREATE VIEW latest_item_snapshot_evidence AS
            {LATEST_ITEM_SNAPSHOT_EVIDENCE_VIEW_SQL}
            """,
            """
            UPDATE research_job
            SET state = 'awaiting_shortlist', blocked_from_state = NULL,
                resume_at = NULL, pause_reason = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE state = 'enriching' AND cancel_requested = 0 AND finished_at IS NULL
              AND EXISTS (
                    SELECT 1 FROM research_item item
                    WHERE item.job_id = research_job.job_id
                )
              AND NOT EXISTS (
                    SELECT 1 FROM candidate_enrichment enrichment
                    WHERE enrichment.job_id = research_job.job_id
                )
              AND NOT EXISTS (
                    SELECT 1 FROM candidate_scan scan
                    WHERE scan.job_id = research_job.job_id
                      AND scan.complete = 1 AND scan.shortlist_bound_at IS NOT NULL
                )
            """,
            """
            UPDATE research_job
            SET state = 'awaiting_shortlist', blocked_from_state = NULL,
                resume_at = NULL, pause_reason = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE state = 'waiting_budget' AND blocked_from_state = 'enriching'
              AND cancel_requested = 0 AND finished_at IS NULL
              AND EXISTS (
                    SELECT 1 FROM research_item item
                    WHERE item.job_id = research_job.job_id
                )
              AND NOT EXISTS (
                    SELECT 1 FROM candidate_enrichment enrichment
                    WHERE enrichment.job_id = research_job.job_id
                )
              AND NOT EXISTS (
                    SELECT 1 FROM candidate_scan scan
                    WHERE scan.job_id = research_job.job_id
                      AND scan.complete = 1 AND scan.shortlist_bound_at IS NOT NULL
                )
            """,
            """
            UPDATE research_job
            SET blocked_from_state = 'awaiting_shortlist',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                revision = revision + 1
            WHERE state IN ('paused_login', 'paused_risk')
              AND blocked_from_state = 'enriching'
              AND cancel_requested = 0 AND finished_at IS NULL
              AND EXISTS (
                    SELECT 1 FROM research_item item
                    WHERE item.job_id = research_job.job_id
                )
              AND NOT EXISTS (
                    SELECT 1 FROM candidate_enrichment enrichment
                    WHERE enrichment.job_id = research_job.job_id
                )
              AND NOT EXISTS (
                    SELECT 1 FROM candidate_scan scan
                    WHERE scan.job_id = research_job.job_id
                      AND scan.complete = 1 AND scan.shortlist_bound_at IS NOT NULL
                )
            """,
        ),
        data_step="backfill_selection_profiles_v1",
        data_step_version=1,
        data_step_material=_BACKFILL_SELECTION_PROFILES_V1_MATERIAL,
    ),
    Migration(
        version=11,
        name="add_terminal_enrichment_repair_ledger",
        statements=(
            """
            CREATE TABLE shortlist_refresh_snapshot_v11 (
                refresh_snapshot_id INTEGER PRIMARY KEY,
                refresh_attempt_id INTEGER NOT NULL UNIQUE,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                availability_status TEXT NOT NULL CHECK (
                    availability_status IN ('available', 'unavailable', 'unknown')
                ),
                checked_at TEXT NOT NULL,
                title TEXT,
                price_cents INTEGER CHECK (price_cents IS NULL OR price_cents >= 0),
                source TEXT NOT NULL CHECK (source IN ('network_response', 'dom_fallback')),
                refresh_snapshot_json TEXT NOT NULL CHECK (
                    json_valid(refresh_snapshot_json)
                    AND json_type(refresh_snapshot_json) = 'object'
                ),
                FOREIGN KEY (refresh_attempt_id, job_id, item_id)
                    REFERENCES shortlist_refresh_attempt(
                        refresh_attempt_id, job_id, item_id
                    ) ON DELETE CASCADE
            ) STRICT
            """,
            """
            INSERT INTO shortlist_refresh_snapshot_v11(
                refresh_snapshot_id, refresh_attempt_id, job_id, item_id,
                availability_status, checked_at, title, price_cents, source,
                refresh_snapshot_json
            )
            SELECT refresh_snapshot_id, refresh_attempt_id, job_id, item_id,
                   availability_status, checked_at, title, price_cents, source,
                   refresh_snapshot_json
            FROM shortlist_refresh_snapshot
            """,
            """
            DROP TABLE shortlist_refresh_snapshot
            """,
            """
            ALTER TABLE shortlist_refresh_snapshot_v11 RENAME TO shortlist_refresh_snapshot
            """,
            """
            CREATE INDEX shortlist_refresh_snapshot_job_time
            ON shortlist_refresh_snapshot(job_id, checked_at, item_id)
            """,
            """
            CREATE INDEX shortlist_refresh_snapshot_latest
            ON shortlist_refresh_snapshot(job_id, item_id, refresh_attempt_id DESC)
            """,
            """
            CREATE VIEW latest_shortlist_refresh_snapshot AS
            SELECT snapshot.*
            FROM shortlist_refresh_snapshot snapshot
            WHERE NOT EXISTS (
                SELECT 1 FROM shortlist_refresh_snapshot newer
                WHERE newer.job_id = snapshot.job_id
                  AND newer.item_id = snapshot.item_id
                  AND newer.refresh_attempt_id > snapshot.refresh_attempt_id
            )
            """,
            """
            CREATE UNIQUE INDEX item_image_identity
            ON item_image(image_id, job_id, item_id)
            """,
            """
            CREATE TABLE terminal_enrichment_repair (
                job_id TEXT NOT NULL,
                repair_key TEXT NOT NULL CHECK (length(repair_key) BETWEEN 1 AND 80),
                source_state TEXT NOT NULL CHECK (source_state IN ('completed', 'partial')),
                source_finished_at TEXT NOT NULL,
                source_coverage_state TEXT NOT NULL CHECK (
                    source_coverage_state IN ('complete', 'partial')
                ),
                source_coverage_conclusion TEXT NOT NULL,
                source_revision INTEGER NOT NULL CHECK (source_revision >= 0),
                source_analysis_version INTEGER NOT NULL CHECK (source_analysis_version >= 0),
                started_at TEXT NOT NULL,
                outcome TEXT NOT NULL DEFAULT 'active' CHECK (
                    outcome IN ('active', 'completed', 'cancelled')
                ),
                closed_at TEXT,
                PRIMARY KEY (job_id, repair_key),
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                CHECK (
                    (outcome = 'active' AND closed_at IS NULL)
                    OR (outcome IN ('completed', 'cancelled') AND closed_at IS NOT NULL)
                )
            ) STRICT
            """,
            """
            CREATE UNIQUE INDEX terminal_enrichment_repair_once
            ON terminal_enrichment_repair(job_id, repair_key)
            """,
            """
            CREATE TABLE terminal_enrichment_repair_target (
                repair_target_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                repair_key TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('availability', 'image')),
                item_id TEXT NOT NULL,
                image_id INTEGER,
                original_status TEXT NOT NULL CHECK (length(original_status) BETWEEN 1 AND 40),
                original_reason_code TEXT CHECK (
                    original_reason_code IS NULL
                    OR length(original_reason_code) BETWEEN 1 AND 80
                ),
                source_url_sha256 TEXT CHECK (
                    source_url_sha256 IS NULL OR length(source_url_sha256) = 64
                ),
                FOREIGN KEY (job_id, repair_key)
                    REFERENCES terminal_enrichment_repair(job_id, repair_key) ON DELETE CASCADE,
                FOREIGN KEY (job_id, item_id)
                    REFERENCES candidate_enrichment(job_id, item_id) ON DELETE CASCADE,
                FOREIGN KEY (image_id, job_id, item_id)
                    REFERENCES item_image(image_id, job_id, item_id) ON DELETE CASCADE,
                UNIQUE (job_id, repair_key, kind, item_id, image_id),
                CHECK (
                    (
                        kind = 'availability'
                        AND image_id IS NULL
                        AND original_status = 'unknown'
                        AND original_reason_code = 'availability_status_invalid'
                        AND source_url_sha256 IS NULL
                    )
                    OR (
                        kind = 'image'
                        AND image_id IS NOT NULL
                        AND original_status = 'rejected'
                        AND original_reason_code = 'image_policy_rejected'
                        AND source_url_sha256 IS NOT NULL
                    )
                )
            ) STRICT
            """,
            """
            CREATE UNIQUE INDEX terminal_enrichment_repair_availability_target
            ON terminal_enrichment_repair_target(job_id, repair_key, item_id)
            WHERE kind = 'availability'
            """,
            """
            CREATE INDEX terminal_enrichment_repair_target_queue
            ON terminal_enrichment_repair_target(job_id, repair_key, kind, item_id, image_id)
            """,
        ),
    ),
    Migration(
        version=12,
        name="add_device_profiles_and_purchase_goals",
        statements=(
            """
            ALTER TABLE research_job
            ADD COLUMN workflow_version INTEGER NOT NULL DEFAULT 1
                CHECK (workflow_version IN (1, 2))
            """,
            """
            CREATE TABLE device_profile (
                profile_id TEXT PRIMARY KEY CHECK (
                    length(profile_id) BETWEEN 1 AND 64
                    AND profile_id NOT GLOB '*[^a-z0-9_-]*'
                ),
                revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
                profile_hash TEXT NOT NULL CHECK (length(profile_hash) = 64),
                display_name TEXT NOT NULL CHECK (length(trim(display_name)) BETWEEN 1 AND 160),
                device_model TEXT NOT NULL CHECK (length(trim(device_model)) BETWEEN 1 AND 160),
                component_type TEXT NOT NULL CHECK (
                    component_type IN ('memory', 'storage', 'network_card')
                ),
                profile_json TEXT NOT NULL CHECK (
                    json_valid(profile_json) AND json_type(profile_json) = 'object'
                ),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            ) STRICT
            """,
            """
            CREATE INDEX device_profile_component_updated
            ON device_profile(component_type, updated_at DESC, profile_id)
            """,
            """
            CREATE TABLE purchase_goal (
                job_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL DEFAULT 1 CHECK (schema_version = 1),
                goal_hash TEXT NOT NULL CHECK (length(goal_hash) = 64),
                goal_json TEXT NOT NULL CHECK (
                    json_valid(goal_json) AND json_type(goal_json) = 'object'
                ),
                source TEXT NOT NULL CHECK (source IN ('legacy', 'explicit', 'draft')),
                device_profile_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                FOREIGN KEY (device_profile_id) REFERENCES device_profile(profile_id) ON DELETE SET NULL
            ) STRICT
            """,
            """
            CREATE INDEX purchase_goal_profile
            ON purchase_goal(device_profile_id, updated_at DESC)
            """,
        ),
    ),
    Migration(
        version=13,
        name="add_research_drafts_and_query_probes",
        statements=(
            """
            CREATE TABLE research_draft (
                draft_id TEXT PRIMARY KEY CHECK (length(draft_id) = 32),
                request_text TEXT NOT NULL CHECK (length(trim(request_text)) BETWEEN 1 AND 2000),
                explicit_keyword TEXT CHECK (
                    explicit_keyword IS NULL OR length(trim(explicit_keyword)) BETWEEN 1 AND 120
                ),
                component_type TEXT NOT NULL CHECK (
                    component_type IN ('memory', 'storage', 'network_card')
                ),
                purchase_goal_json TEXT NOT NULL CHECK (
                    json_valid(purchase_goal_json) AND json_type(purchase_goal_json) = 'object'
                ),
                device_profile_id TEXT,
                state TEXT NOT NULL DEFAULT 'draft' CHECK (
                    state IN (
                        'draft', 'calibrating', 'ready', 'needs_user_input',
                        'started', 'expired'
                    )
                ),
                attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count BETWEEN 0 AND 3),
                accepted_count INTEGER NOT NULL DEFAULT 0 CHECK (accepted_count BETWEEN 0 AND 2),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                job_id TEXT UNIQUE,
                FOREIGN KEY (device_profile_id) REFERENCES device_profile(profile_id) ON DELETE SET NULL,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE SET NULL,
                CHECK (state != 'started' OR job_id IS NOT NULL)
            ) STRICT
            """,
            """
            CREATE INDEX research_draft_state_expiry
            ON research_draft(state, expires_at, created_at)
            """,
            """
            CREATE TABLE query_probe (
                probe_id INTEGER PRIMARY KEY,
                draft_id TEXT NOT NULL,
                attempt_number INTEGER NOT NULL CHECK (attempt_number BETWEEN 1 AND 3),
                keyword TEXT NOT NULL CHECK (length(trim(keyword)) BETWEEN 1 AND 120),
                status TEXT NOT NULL DEFAULT 'pending' CHECK (
                    status IN (
                        'pending', 'collecting', 'accepted', 'rejected', 'partial',
                        'paused_login', 'paused_risk', 'failed'
                    )
                ),
                budget_event_id INTEGER UNIQUE,
                content_fingerprint TEXT CHECK (
                    content_fingerprint IS NULL OR length(content_fingerprint) = 64
                ),
                raw_item_count INTEGER NOT NULL DEFAULT 0 CHECK (raw_item_count >= 0),
                strong_match_count INTEGER NOT NULL DEFAULT 0 CHECK (strong_match_count >= 0),
                uncertain_count INTEGER NOT NULL DEFAULT 0 CHECK (uncertain_count >= 0),
                conflict_count INTEGER NOT NULL DEFAULT 0 CHECK (conflict_count >= 0),
                decision_reason TEXT CHECK (
                    decision_reason IS NULL OR length(decision_reason) BETWEEN 1 AND 160
                ),
                source TEXT CHECK (
                    source IS NULL OR source IN ('network_response', 'dom_fallback')
                ),
                parsed_snapshot_json TEXT CHECK (
                    parsed_snapshot_json IS NULL
                    OR (json_valid(parsed_snapshot_json) AND json_type(parsed_snapshot_json) = 'object')
                ),
                started_at TEXT,
                fetched_at TEXT,
                finished_at TEXT,
                promoted_query_id INTEGER,
                promoted_page_id INTEGER,
                FOREIGN KEY (draft_id) REFERENCES research_draft(draft_id) ON DELETE CASCADE,
                FOREIGN KEY (budget_event_id) REFERENCES budget_event(budget_event_id) ON DELETE RESTRICT,
                FOREIGN KEY (promoted_page_id, promoted_query_id)
                    REFERENCES search_page(page_id, query_id) ON DELETE SET NULL,
                UNIQUE (draft_id, attempt_number),
                UNIQUE (draft_id, keyword),
                CHECK (
                    (promoted_query_id IS NULL AND promoted_page_id IS NULL)
                    OR (promoted_query_id IS NOT NULL AND promoted_page_id IS NOT NULL)
                ),
                CHECK (
                    status IN ('pending', 'collecting')
                    OR (finished_at IS NOT NULL AND decision_reason IS NOT NULL)
                )
            ) STRICT
            """,
            """
            CREATE INDEX query_probe_draft_status
            ON query_probe(draft_id, status, attempt_number)
            """,
        ),
    ),
    Migration(
        version=14,
        name="add_normalized_offers_and_purchase_options",
        statements=(
            """
            CREATE TABLE normalized_offer (
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                analysis_version INTEGER NOT NULL CHECK (analysis_version >= 1),
                offer_kind TEXT NOT NULL CHECK (
                    offer_kind IN (
                        'explicit_bundle', 'single_unit', 'multi_quantity',
                        'variant_starting_price', 'random_fulfillment', 'unknown'
                    )
                ),
                included_quantity_min INTEGER CHECK (
                    included_quantity_min IS NULL OR included_quantity_min BETWEEN 1 AND 100
                ),
                included_quantity_max INTEGER CHECK (
                    included_quantity_max IS NULL OR included_quantity_max BETWEEN 1 AND 100
                ),
                available_quantity INTEGER CHECK (
                    available_quantity IS NULL OR available_quantity BETWEEN 0 AND 10000
                ),
                unit_price_cents INTEGER CHECK (unit_price_cents IS NULL OR unit_price_cents >= 0),
                shipping_cents INTEGER CHECK (shipping_cents IS NULL OR shipping_cents >= 0),
                add_on_cents INTEGER CHECK (add_on_cents IS NULL OR add_on_cents >= 0),
                total_price_min_cents INTEGER CHECK (
                    total_price_min_cents IS NULL OR total_price_min_cents >= 0
                ),
                total_price_max_cents INTEGER CHECK (
                    total_price_max_cents IS NULL OR total_price_max_cents >= 0
                ),
                price_confidence TEXT NOT NULL CHECK (
                    price_confidence IN ('explicit', 'derived', 'uncertain')
                ),
                seller_id TEXT,
                part_number TEXT CHECK (part_number IS NULL OR length(part_number) BETWEEN 1 AND 160),
                evidence_json TEXT NOT NULL CHECK (
                    json_valid(evidence_json) AND json_type(evidence_json) = 'object'
                ),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (job_id, item_id),
                FOREIGN KEY (job_id, item_id)
                    REFERENCES research_item(job_id, item_id) ON DELETE CASCADE,
                CHECK (
                    included_quantity_min IS NULL OR included_quantity_max IS NULL
                    OR included_quantity_max >= included_quantity_min
                ),
                CHECK (
                    total_price_min_cents IS NULL OR total_price_max_cents IS NULL
                    OR total_price_max_cents >= total_price_min_cents
                )
            ) STRICT
            """,
            """
            CREATE INDEX normalized_offer_grouping
            ON normalized_offer(job_id, seller_id, part_number, offer_kind)
            """,
            """
            CREATE TABLE compatibility_evidence (
                evidence_id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                attribute_key TEXT NOT NULL CHECK (length(attribute_key) BETWEEN 1 AND 80),
                value_json TEXT NOT NULL CHECK (json_valid(value_json)),
                source TEXT NOT NULL CHECK (
                    source IN ('list', 'detail', 'seller', 'image', 'user')
                ),
                confidence TEXT NOT NULL CHECK (
                    confidence IN ('explicit', 'inferred', 'unknown')
                ),
                conflict INTEGER NOT NULL DEFAULT 0 CHECK (conflict IN (0, 1)),
                evidence_text TEXT NOT NULL CHECK (length(evidence_text) BETWEEN 1 AND 500),
                collected_at TEXT NOT NULL,
                FOREIGN KEY (job_id, item_id)
                    REFERENCES research_item(job_id, item_id) ON DELETE CASCADE
            ) STRICT
            """,
            """
            CREATE INDEX compatibility_evidence_lookup
            ON compatibility_evidence(job_id, item_id, attribute_key, collected_at)
            """,
            """
            CREATE TABLE purchase_option (
                option_id TEXT PRIMARY KEY CHECK (length(option_id) = 32),
                job_id TEXT NOT NULL,
                rank_position INTEGER CHECK (rank_position IS NULL OR rank_position >= 1),
                option_kind TEXT NOT NULL CHECK (
                    option_kind IN (
                        'explicit_bundle', 'same_listing_quantity',
                        'same_seller_multiple', 'cross_seller_match'
                    )
                ),
                status TEXT NOT NULL CHECK (status IN ('complete', 'conditional', 'rejected')),
                target_quantity INTEGER NOT NULL CHECK (target_quantity BETWEEN 1 AND 8),
                total_price_min_cents INTEGER CHECK (
                    total_price_min_cents IS NULL OR total_price_min_cents >= 0
                ),
                total_price_max_cents INTEGER CHECK (
                    total_price_max_cents IS NULL OR total_price_max_cents >= 0
                ),
                compatibility_status TEXT NOT NULL CHECK (
                    compatibility_status IN ('pass', 'unknown', 'fail')
                ),
                pairing_confidence TEXT NOT NULL CHECK (
                    pairing_confidence IN ('exact', 'likely', 'unknown')
                ),
                score REAL,
                analysis_revision INTEGER NOT NULL CHECK (analysis_revision >= 0),
                evidence_json TEXT NOT NULL CHECK (
                    json_valid(evidence_json) AND json_type(evidence_json) = 'object'
                ),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES research_job(job_id) ON DELETE CASCADE,
                UNIQUE (job_id, rank_position),
                CHECK (
                    total_price_min_cents IS NULL OR total_price_max_cents IS NULL
                    OR total_price_max_cents >= total_price_min_cents
                )
            ) STRICT
            """,
            """
            CREATE INDEX purchase_option_job_score
            ON purchase_option(job_id, status, score DESC, option_id)
            """,
            """
            CREATE TABLE purchase_option_item (
                option_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 8),
                quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 8),
                PRIMARY KEY (option_id, item_id),
                UNIQUE (option_id, position),
                FOREIGN KEY (option_id) REFERENCES purchase_option(option_id) ON DELETE CASCADE,
                FOREIGN KEY (job_id, item_id)
                    REFERENCES research_item(job_id, item_id) ON DELETE CASCADE
            ) STRICT
            """,
            """
            CREATE INDEX purchase_option_item_job
            ON purchase_option_item(job_id, item_id, option_id)
            """,
        ),
    ),
    Migration(
        version=15,
        name="allow_query_probe_search_gate_binding",
        statements=(
            "DROP TRIGGER IF EXISTS platform_gate_fencing_shape_insert",
            "DROP TRIGGER IF EXISTS platform_gate_fencing_shape_update",
            "DROP TRIGGER IF EXISTS platform_gate_ledger_match_update",
            "DROP TRIGGER IF EXISTS budget_event_authorization_match",
            """
            CREATE TABLE platform_gate_v15 (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                login_paused INTEGER NOT NULL DEFAULT 0 CHECK (login_paused IN (0, 1)),
                reason_code TEXT,
                detected_at TEXT,
                cleared_at TEXT,
                clear_confirmation TEXT,
                active_operation_id TEXT,
                active_operation_kind TEXT,
                active_operation_phase TEXT,
                active_job_id TEXT,
                active_acquired_at TEXT,
                active_called_at TEXT,
                updated_at TEXT NOT NULL,
                active_worker_owner_id TEXT CHECK (
                    active_worker_owner_id IS NULL
                    OR length(active_worker_owner_id) BETWEEN 1 AND 128
                ),
                active_fencing_token INTEGER CHECK (
                    (active_worker_owner_id IS NULL AND active_fencing_token IS NULL)
                    OR (
                        active_worker_owner_id IS NOT NULL
                        AND active_fencing_token IS NOT NULL
                        AND active_fencing_token >= 1
                    )
                ),
                quarantine_until TEXT,
                quarantine_reason TEXT CHECK (
                    (quarantine_until IS NULL AND quarantine_reason IS NULL)
                    OR (quarantine_until IS NOT NULL AND quarantine_reason IS NOT NULL)
                ),
                CHECK (login_paused = 0 OR (reason_code IS NOT NULL AND detected_at IS NOT NULL)),
                CHECK (
                    CASE
                        WHEN active_operation_id IS NULL THEN
                            active_operation_kind IS NULL
                            AND active_operation_phase IS NULL
                            AND active_job_id IS NULL
                            AND active_acquired_at IS NULL
                            AND active_called_at IS NULL
                            AND active_worker_owner_id IS NULL
                            AND active_fencing_token IS NULL
                        ELSE
                            length(active_operation_id) BETWEEN 1 AND 128
                            AND active_operation_kind IN ('login', 'search', 'detail', 'seller')
                            AND active_operation_phase IN ('reserved', 'platform_called')
                            AND active_acquired_at IS NOT NULL
                            AND (
                                (active_operation_kind = 'login' AND active_job_id IS NULL)
                                OR active_operation_kind = 'search'
                                OR (
                                    active_operation_kind IN ('detail', 'seller')
                                    AND active_job_id IS NOT NULL
                                )
                            )
                            AND (
                                (
                                    active_operation_phase = 'reserved'
                                    AND active_called_at IS NULL
                                )
                                OR (
                                    active_operation_phase = 'platform_called'
                                    AND active_called_at IS NOT NULL
                                )
                            )
                    END
                ),
                FOREIGN KEY (active_job_id) REFERENCES research_job(job_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            INSERT INTO platform_gate_v15(
                singleton_id, login_paused, reason_code, detected_at, cleared_at,
                clear_confirmation, active_operation_id, active_operation_kind,
                active_operation_phase, active_job_id, active_acquired_at,
                active_called_at, updated_at, active_worker_owner_id,
                active_fencing_token, quarantine_until, quarantine_reason
            )
            SELECT
                singleton_id, login_paused, reason_code, detected_at, cleared_at,
                clear_confirmation, active_operation_id, active_operation_kind,
                active_operation_phase, active_job_id, active_acquired_at,
                active_called_at, updated_at, active_worker_owner_id,
                active_fencing_token, quarantine_until, quarantine_reason
            FROM platform_gate
            """,
            "DROP TABLE platform_gate",
            "ALTER TABLE platform_gate_v15 RENAME TO platform_gate",
            """
            CREATE TRIGGER platform_gate_fencing_shape_insert
            BEFORE INSERT ON platform_gate
            WHEN (
                NEW.active_operation_id IS NULL
                AND (NEW.active_worker_owner_id IS NOT NULL OR NEW.active_fencing_token IS NOT NULL)
            ) OR (
                NEW.active_operation_kind IN ('search', 'detail', 'seller')
                AND EXISTS (SELECT 1 FROM worker_lease WHERE lease_name = 'platform')
                AND (NEW.active_worker_owner_id IS NULL OR NEW.active_fencing_token IS NULL)
            )
            BEGIN
                SELECT RAISE(ABORT, '平台活动槽的 worker fencing 形态无效');
            END
            """,
            """
            CREATE TRIGGER platform_gate_fencing_shape_update
            BEFORE UPDATE ON platform_gate
            WHEN (
                NEW.active_operation_id IS NULL
                AND (NEW.active_worker_owner_id IS NOT NULL OR NEW.active_fencing_token IS NOT NULL)
            ) OR (
                NEW.active_operation_kind IN ('search', 'detail', 'seller')
                AND EXISTS (SELECT 1 FROM worker_lease WHERE lease_name = 'platform')
                AND (NEW.active_worker_owner_id IS NULL OR NEW.active_fencing_token IS NULL)
            )
            BEGIN
                SELECT RAISE(ABORT, '平台活动槽的 worker fencing 形态无效');
            END
            """,
            """
            CREATE TRIGGER platform_gate_ledger_match_update
            BEFORE UPDATE OF active_operation_id, active_operation_kind,
                active_operation_phase, active_job_id,
                active_worker_owner_id, active_fencing_token
            ON platform_gate
            WHEN NEW.active_operation_kind IN ('search', 'detail', 'seller')
              AND NEW.active_worker_owner_id IS NOT NULL
              AND NOT EXISTS (
                    SELECT 1 FROM budget_event b
                    WHERE b.reservation_id = NEW.active_operation_id
                      AND b.job_id IS NEW.active_job_id
                      AND b.navigation_kind = NEW.active_operation_kind
                      AND b.outcome = NEW.active_operation_phase
                      AND b.worker_owner_id = NEW.active_worker_owner_id
                      AND b.worker_fencing_token = NEW.active_fencing_token
                )
            BEGIN
                SELECT RAISE(ABORT, '平台活动槽与预算账本 fencing 不一致');
            END
            """,
            """
            CREATE TRIGGER budget_event_authorization_match
            BEFORE UPDATE OF outcome ON budget_event
            WHEN NEW.outcome = 'platform_called'
              AND OLD.outcome = 'reserved'
              AND NOT EXISTS (
                    SELECT 1 FROM platform_gate g
                    WHERE g.singleton_id = 1
                      AND g.active_operation_id = NEW.reservation_id
                      AND g.active_operation_phase = 'reserved'
                      AND g.active_job_id IS NEW.job_id
                      AND g.active_operation_kind = NEW.navigation_kind
                      AND (
                            (
                                NEW.worker_owner_id IS NULL
                                AND NEW.worker_fencing_token IS NULL
                                AND g.active_worker_owner_id IS NULL
                                AND g.active_fencing_token IS NULL
                            )
                            OR (
                                g.active_worker_owner_id = NEW.worker_owner_id
                                AND g.active_fencing_token = NEW.worker_fencing_token
                            )
                          )
                )
            BEGIN
                SELECT RAISE(ABORT, '平台调用授权与活动槽 fencing 不一致');
            END
            """,
        ),
    ),
)


def open_database(database_path: Path) -> sqlite3.Connection:
    """打开一个固定文件数据库并启用安全连接选项。"""
    if not database_path.parent.is_dir():
        raise StorageError("数据库目录不存在，请先创建固定运行目录。")
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        _enable_wal(connection)
        connection.execute("PRAGMA synchronous = FULL")
        return connection
    except StorageError:
        if connection is not None:
            connection.close()
        raise
    except sqlite3.Error:
        if connection is not None:
            with suppress(sqlite3.Error):
                connection.close()
        raise StorageError("数据库连接初始化失败。") from None


def initialize_database(database_path: Path) -> sqlite3.Connection:
    """打开数据库、应用全部迁移并返回可用连接。"""
    connection = open_database(database_path)
    try:
        apply_migrations(connection)
    except Exception:
        connection.close()
        raise
    return connection


def apply_migrations(connection: sqlite3.Connection) -> None:
    """在单个立即事务中幂等应用所有未执行迁移。"""
    if connection.in_transaction:
        raise StorageError("迁移开始前数据库不能处于事务中。")
    _validate_migration_plan()
    try:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_migration_table(connection)
        applied = {
            int(row["version"]): (str(row["name"]), str(row["checksum"]))
            for row in connection.execute("SELECT version, name, checksum FROM schema_migration")
        }
        known = {migration.version: migration for migration in _MIGRATIONS}
        unknown_versions = sorted(set(applied) - set(known))
        user_version = get_schema_version(connection)
        if unknown_versions or user_version > LATEST_SCHEMA_VERSION:
            raise StorageError("数据库版本高于当前程序支持范围。")
        applied_version = max(applied, default=0)
        if user_version != applied_version:
            raise StorageError("数据库版本号与迁移记录不一致。")

        for migration in _MIGRATIONS:
            applied_record = applied.get(migration.version)
            checksum = _migration_checksum(migration)
            if applied_record is not None:
                applied_name, applied_checksum = applied_record
                if applied_name != migration.name:
                    raise StorageError("已应用迁移的名称与当前程序不一致。")
                if applied_checksum != checksum:
                    raise StorageError("已应用迁移的校验值与当前程序不一致。")
                continue
            for statement in migration.statements:
                connection.execute(statement)
            if migration.data_step is not None:
                if migration.data_step_version is None or migration.data_step_material is None:
                    raise StorageError("数据回填迁移缺少算法版本或不可变材料。")
                _run_data_migration(
                    connection,
                    migration.data_step,
                    migration.data_step_version,
                    migration.data_step_material,
                )
            connection.execute(
                "INSERT INTO schema_migration(version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, checksum, _utc_now()),
            )

        connection.execute(f"PRAGMA user_version = {LATEST_SCHEMA_VERSION}")
        connection.commit()
    except StorageError:
        connection.rollback()
        raise
    except sqlite3.Error:
        connection.rollback()
        raise StorageError("数据库迁移失败，所有变更已回滚。") from None
    except Exception:
        connection.rollback()
        raise StorageError("数据库迁移执行异常，所有变更已回滚。") from None


def get_schema_version(connection: sqlite3.Connection) -> int:
    """返回当前 SQLite user_version。"""
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _ensure_migration_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migration (
            version INTEGER PRIMARY KEY CHECK (version >= 1),
            name TEXT NOT NULL UNIQUE,
            checksum TEXT NOT NULL CHECK (length(checksum) = 64),
            applied_at TEXT NOT NULL
        ) STRICT
        """
    )


def _enable_wal(connection: sqlite3.Connection) -> None:
    for attempt in range(20):
        try:
            journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(journal_mode).lower() == "wal":
                return
        except sqlite3.OperationalError:
            pass
        if attempt < 19:
            sleep(0.05)
    raise StorageError("数据库无法启用 WAL 模式。")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _migration_checksum(migration: Migration) -> str:
    payload = f"{migration.version}\n{migration.name}\n" + "\n-- statement --\n".join(migration.statements)
    if migration.data_step is not None:
        if migration.data_step_version is None or migration.data_step_material is None:
            raise StorageError("数据回填迁移缺少算法版本或不可变材料。")
        semantic_digest = _data_migration_semantic_digest(
            migration.data_step,
            migration.data_step_version,
            migration.data_step_material,
        )
        payload += (
            f"\n-- data step --\n{migration.data_step}\nversion={migration.data_step_version}"
            f"\nmaterial={migration.data_step_material}\nsemantic={semantic_digest}"
        )
    elif migration.data_step_version is not None or migration.data_step_material is not None:
        raise StorageError("没有数据回填步骤的迁移不能声明算法版本或材料。")
    return sha256(payload.encode("utf-8")).hexdigest()


def _validate_migration_plan() -> None:
    versions = tuple(migration.version for migration in _MIGRATIONS)
    names = tuple(migration.name for migration in _MIGRATIONS)
    if versions != tuple(range(1, LATEST_SCHEMA_VERSION + 1)):
        raise StorageError("迁移版本必须连续并与最新版本一致。")
    if len(set(names)) != len(names):
        raise StorageError("迁移名称不能重复。")
    unknown_data_steps = sorted(
        migration.data_step
        for migration in _MIGRATIONS
        if migration.data_step is not None and migration.data_step not in _DATA_MIGRATION_VERSIONS
    )
    if unknown_data_steps:
        raise StorageError("迁移包含未知的数据回填步骤。")
    invalid_data_step_versions = [
        migration.name
        for migration in _MIGRATIONS
        if (
            migration.data_step is None
            and migration.data_step_version is not None
            or migration.data_step is not None
            and migration.data_step_version != _DATA_MIGRATION_VERSIONS.get(migration.data_step)
        )
    ]
    if invalid_data_step_versions:
        raise StorageError("迁移的数据回填算法版本与注册表不一致。")
    invalid_data_step_materials = [
        migration.name
        for migration in _MIGRATIONS
        if (
            migration.data_step is None
            and migration.data_step_material is not None
            or migration.data_step is not None
            and migration.data_step_material is None
        )
    ]
    if invalid_data_step_materials:
        raise StorageError("迁移的数据回填步骤与不可变材料不一致。")
    for migration in _MIGRATIONS:
        if migration.data_step is not None:
            _migration_checksum(migration)


_DATA_MIGRATION_VERSIONS: Final = {"backfill_selection_profiles_v1": 1}


def _run_data_migration(connection: sqlite3.Connection, name: str, version: int, material: str) -> None:
    if name != "backfill_selection_profiles_v1" or version != 1:
        raise StorageError("迁移包含未知的数据回填步骤。")
    _backfill_selection_profiles_v1(connection, material)


# 冻结数据迁移函数禁止使用 docstring，避免 -OO 改写其代码对象指纹。
def _backfill_selection_profiles_v1(connection: sqlite3.Connection, material: str) -> None:
    rows = tuple(
        connection.execute(
            """
            SELECT job.job_id, job.requirement_json, job.created_at
            FROM research_job job
            LEFT JOIN selection_profile profile ON profile.job_id = job.job_id
            WHERE profile.job_id IS NULL
            ORDER BY job.created_at, job.job_id
            """
        )
    )
    migrated_at = _utc_now()
    for row in rows:
        profile_hash, profile_json = _selection_profile_v1_from_requirement_json(
            str(row["requirement_json"]),
            material,
        )
        connection.execute(
            """
            INSERT INTO selection_profile(
                job_id, revision, profile_hash, profile_json, source,
                created_at, updated_at
            ) VALUES (?, 1, ?, ?, 'migrated', ?, ?)
            """,
            (
                str(row["job_id"]),
                profile_hash,
                profile_json,
                str(row["created_at"]),
                migrated_at,
            ),
        )


def _data_migration_semantic_digest(name: str, version: int, material: str) -> str:
    if name != "backfill_selection_profiles_v1":
        raise StorageError("迁移包含未知的数据回填步骤。")
    specification = _selection_profile_backfill_specification(material)
    raw_cases = specification["conformance_cases"]
    outcomes: list[dict[str, object]] = []
    for case in raw_cases:
        requirement_json = json.dumps(case, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        try:
            profile_hash, profile_json = _selection_profile_v1_from_requirement_json(requirement_json, material)
        except StorageError:
            outcomes.append({"status": "rejected"})
        else:
            outcomes.append(
                {
                    "profile_hash": profile_hash,
                    "profile_json": profile_json,
                    "status": "accepted",
                }
            )
    semantic_payload = json.dumps(
        {
            "cases": raw_cases,
            "data_step_version": version,
            "implementation": _data_migration_implementation_digest(),
            "outcomes": outcomes,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(semantic_payload.encode("utf-8")).hexdigest()


def _data_migration_implementation_digest() -> str:
    """绑定冻结数据迁移的可执行语义，不受源码路径、行号或注释影响。"""
    implementations = (
        _utc_now,
        _run_data_migration,
        _backfill_selection_profiles_v1,
        _selection_profile_v1_from_requirement_json,
        _selection_profile_backfill_specification,
        _migrated_profile_price,
        _migrated_profile_terms,
    )
    payload = [
        {
            "name": implementation.__name__,
            "code": _normalized_code_object(implementation.__code__),
        }
        for implementation in implementations
    ]
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def _normalized_code_object(code: CodeType) -> dict[str, object]:
    if code.co_consts and isinstance(code.co_consts[0], str):
        raise StorageError("冻结数据迁移函数不能包含文档字符串，请改用普通注释。")
    constants = [_normalized_code_constant(value) for value in code.co_consts]
    return {
        "argcount": code.co_argcount,
        "cellvars": list(code.co_cellvars),
        "code": code.co_code.hex(),
        "constants": constants,
        "exceptiontable": code.co_exceptiontable.hex(),
        "flags": code.co_flags,
        "freevars": list(code.co_freevars),
        "kwonlyargcount": code.co_kwonlyargcount,
        "names": list(code.co_names),
        "nlocals": code.co_nlocals,
        "posonlyargcount": code.co_posonlyargcount,
        "stacksize": code.co_stacksize,
    }


def _normalized_code_constant(value: object) -> object:
    if isinstance(value, CodeType):
        return {"type": "code", "value": _normalized_code_object(value)}
    if value is None:
        return {"type": "none"}
    if value is Ellipsis:
        return {"type": "ellipsis"}
    if type(value) is bool:
        return {"type": "bool", "value": value}
    if type(value) is int:
        return {"type": "int", "value": value}
    if type(value) is float:
        return {"type": "float", "value": repr(value)}
    if type(value) is complex:
        return {"type": "complex", "value": repr(value)}
    if type(value) is str:
        return {"type": "str", "value": value}
    if type(value) is bytes:
        return {"type": "bytes", "value": value.hex()}
    if isinstance(value, tuple):
        tuple_value = cast(tuple[object, ...], value)
        return {"type": "tuple", "value": [_normalized_code_constant(item) for item in tuple_value]}
    if isinstance(value, frozenset):
        frozenset_value = cast(frozenset[object], value)
        normalized = [_normalized_code_constant(item) for item in frozenset_value]
        normalized.sort(key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return {"type": "frozenset", "value": normalized}
    raise StorageError(f"数据迁移实现包含无法稳定摘要的常量类型：{type(value).__name__}。")


def _selection_profile_v1_from_requirement_json(requirement_json: str, material: str) -> tuple[str, str]:
    specification = _selection_profile_backfill_specification(material)
    try:
        parsed: object = json.loads(requirement_json)
        if not isinstance(parsed, dict):
            raise ValueError
        raw_mapping = cast(dict[object, object], parsed)
        if not all(isinstance(key, str) for key in raw_mapping):
            raise ValueError
        payload = cast(dict[str, object], raw_mapping)
        min_price = _migrated_profile_price(payload.get("min_price_cents"), specification)
        max_price = _migrated_profile_price(payload.get("max_price_cents"), specification)
        if min_price is not None and max_price is not None and max_price < min_price:
            raise ValueError
        condition_terms = _migrated_profile_terms(payload.get("condition_terms", []), specification)
        profile_payload = {
            "version": int(specification["profile_version"]),
            "min_price_cents": min_price,
            "max_price_cents": max_price,
            "condition_terms": list(condition_terms),
            "defect_terms": [],
            "accepted_credit_levels": [],
            "gift_terms": [],
        }
        profile_json = json.dumps(
            profile_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        raise StorageError("旧任务筛选档案无法从持久请求安全回填。") from None
    return sha256(profile_json.encode("utf-8")).hexdigest(), profile_json


def _selection_profile_backfill_specification(material: str) -> _SelectionProfileBackfillSpecification:
    try:
        parsed: object = json.loads(material)
    except json.JSONDecodeError:
        raise StorageError("数据回填不可变材料不是有效 JSON。") from None
    if not isinstance(parsed, dict):
        raise StorageError("数据回填不可变材料不是对象。")
    raw_mapping = cast(dict[object, object], parsed)
    if not all(isinstance(key, str) for key in raw_mapping):
        raise StorageError("数据回填不可变材料不是对象。")
    specification = cast(dict[str, object], raw_mapping)
    canonical = json.dumps(specification, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    expected_fields = {
        "algorithm",
        "conformance_cases",
        "max_condition_terms",
        "max_price_cents",
        "max_term_length",
        "normalization",
        "profile_version",
    }
    expected_normalization = [
        "NFKC",
        "strip",
        "casefold",
        "collapse_whitespace",
        "require_alnum",
        "sorted_unique",
    ]
    if (
        canonical != material
        or set(specification) != expected_fields
        or specification.get("algorithm") != "selection_profile_backfill"
        or specification.get("profile_version") != 1
        or specification.get("max_price_cents") != 100_000_000_000
        or specification.get("max_condition_terms") != 10
        or specification.get("max_term_length") != 40
        or specification.get("normalization") != expected_normalization
        or not isinstance(specification.get("conformance_cases"), list)
    ):
        raise StorageError("数据回填不可变材料与实现契约不一致。")
    return cast(_SelectionProfileBackfillSpecification, specification)


def _migrated_profile_price(
    value: object,
    specification: _SelectionProfileBackfillSpecification,
) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= int(specification["max_price_cents"]):
        raise ValueError
    return value


def _migrated_profile_terms(
    value: object,
    specification: _SelectionProfileBackfillSpecification,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError
    raw_terms = cast(list[object], value)
    if len(raw_terms) > int(specification["max_condition_terms"]):
        raise ValueError
    normalized_terms: set[str] = set()
    for value in raw_terms:
        if type(value) is not str:
            raise ValueError
        term = " ".join(unicodedata.normalize("NFKC", value).strip().casefold().split())
        if (
            not term
            or not any(character.isalnum() for character in term)
            or len(term) > int(specification["max_term_length"])
        ):
            raise ValueError
        normalized_terms.add(term)
    return tuple(sorted(normalized_terms))
