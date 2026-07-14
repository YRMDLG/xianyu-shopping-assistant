from __future__ import annotations

from typing import Final

_LIST_TEXT_KEYS: Final = (
    "title",
    "subtitle",
    "subTitle",
    "sub_title",
    "description",
    "desc",
)
_RICH_LIST_TEXT_KEYS: Final = ("richTitle", "rich_title")
_LIST_TEXT_CONTAINER_PATHS: Final = (
    "$",
    "$.data.item.main.exContent",
    "$.item.main.exContent",
    "$.main.exContent",
    "$.exContent",
)


def _json_path(container_path: str, key: str) -> str:
    return f"$.{key}" if container_path == "$" else f"{container_path}.{key}"


def _text_evidence_score(alias: str, path: str) -> str:
    return (
        "CASE WHEN "
        f"json_type({alias}.list_snapshot_json, '{path}') = 'text' "
        f"AND length(trim(CAST(json_extract({alias}.list_snapshot_json, '{path}') AS TEXT))) > 0 "
        "THEN 1 ELSE 0 END"
    )


def _rich_text_evidence_score(alias: str, path: str) -> str:
    return (
        "CASE WHEN ("
        f"json_type({alias}.list_snapshot_json, '{path}') = 'text' "
        f"AND length(trim(CAST(json_extract({alias}.list_snapshot_json, '{path}') AS TEXT))) > 0"
        ") OR ("
        f"json_type({alias}.list_snapshot_json, '{path}') = 'array' "
        f"AND json_array_length({alias}.list_snapshot_json, '{path}') > 0"
        ") THEN 1 ELSE 0 END"
    )


_CONTEXT_EVIDENCE_SCORE_SQL: Final = " +\n                            ".join(
    (
        *(
            _text_evidence_score("snapshot", _json_path(container_path, key))
            for container_path in _LIST_TEXT_CONTAINER_PATHS
            for key in _LIST_TEXT_KEYS
        ),
        *(
            _rich_text_evidence_score("snapshot", _json_path(container_path, key))
            for container_path in _LIST_TEXT_CONTAINER_PATHS
            for key in _RICH_LIST_TEXT_KEYS
        ),
    )
)


def _evidence_select_sql(job_parameter: str | None) -> str:
    job_filter = "" if job_parameter is None else f"\n                WHERE snapshot.job_id = {job_parameter}"
    return f"""
        WITH source_ids AS (
            SELECT
                snapshot.job_id,
                snapshot.item_id,
                max(snapshot.snapshot_id) AS latest_snapshot_id,
                max(snapshot.snapshot_id) FILTER (
                    WHERE snapshot.title IS NOT NULL AND length(trim(snapshot.title)) > 0
                ) AS title_snapshot_id,
                max(snapshot.snapshot_id) FILTER (
                    WHERE snapshot.price_cents IS NOT NULL
                ) AS price_snapshot_id,
                max(snapshot.snapshot_id) FILTER (
                    WHERE snapshot.original_price_cents IS NOT NULL
                ) AS original_price_snapshot_id,
                max(snapshot.snapshot_id) FILTER (
                    WHERE snapshot.region IS NOT NULL AND length(trim(snapshot.region)) > 0
                ) AS region_snapshot_id,
                max(snapshot.snapshot_id) FILTER (
                    WHERE snapshot.thumbnail_url IS NOT NULL AND length(trim(snapshot.thumbnail_url)) > 0
                ) AS thumbnail_snapshot_id
            FROM item_snapshot AS snapshot{job_filter}
            GROUP BY snapshot.job_id, snapshot.item_id
        ),
        context_scored AS (
            SELECT
                snapshot.snapshot_id,
                snapshot.job_id,
                snapshot.item_id,
                ({_CONTEXT_EVIDENCE_SCORE_SQL}) AS evidence_score
            FROM item_snapshot AS snapshot{job_filter}
        ),
        context_ranked AS (
            SELECT
                context_scored.snapshot_id,
                context_scored.job_id,
                context_scored.item_id,
                row_number() OVER (
                    PARTITION BY context_scored.job_id, context_scored.item_id
                    ORDER BY context_scored.evidence_score DESC, context_scored.snapshot_id DESC
                ) AS evidence_rank
            FROM context_scored
        )
        SELECT
            sources.job_id,
            sources.item_id,
            latest.snapshot_id AS latest_snapshot_id,
            latest.captured_at AS latest_captured_at,
            title.title AS title,
            title.snapshot_id AS title_snapshot_id,
            title.captured_at AS title_captured_at,
            price.price_cents AS price_cents,
            price.snapshot_id AS price_snapshot_id,
            price.captured_at AS price_captured_at,
            original_price.original_price_cents AS original_price_cents,
            original_price.snapshot_id AS original_price_snapshot_id,
            original_price.captured_at AS original_price_captured_at,
            region.region AS region,
            region.snapshot_id AS region_snapshot_id,
            region.captured_at AS region_captured_at,
            thumbnail.thumbnail_url AS thumbnail_url,
            thumbnail.snapshot_id AS thumbnail_snapshot_id,
            thumbnail.captured_at AS thumbnail_captured_at,
            context_snapshot.list_position AS list_position,
            context_snapshot.list_snapshot_json AS list_snapshot_json,
            context_snapshot.snapshot_id AS list_snapshot_id,
            context_snapshot.captured_at AS list_snapshot_captured_at
        FROM source_ids AS sources
        JOIN item_snapshot AS latest
          ON latest.snapshot_id = sources.latest_snapshot_id
        LEFT JOIN item_snapshot AS title
          ON title.snapshot_id = sources.title_snapshot_id
        LEFT JOIN item_snapshot AS price
          ON price.snapshot_id = sources.price_snapshot_id
        LEFT JOIN item_snapshot AS original_price
          ON original_price.snapshot_id = sources.original_price_snapshot_id
        LEFT JOIN item_snapshot AS region
          ON region.snapshot_id = sources.region_snapshot_id
        LEFT JOIN item_snapshot AS thumbnail
          ON thumbnail.snapshot_id = sources.thumbnail_snapshot_id
        JOIN context_ranked AS context_source
          ON context_source.job_id = sources.job_id
         AND context_source.item_id = sources.item_id
         AND context_source.evidence_rank = 1
        JOIN item_snapshot AS context_snapshot
          ON context_snapshot.snapshot_id = context_source.snapshot_id
    """.strip()


LATEST_ITEM_SNAPSHOT_EVIDENCE_VIEW_SQL: Final = _evidence_select_sql(None)
JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE: Final = f"latest_item_snapshot_evidence AS (\n{_evidence_select_sql('?1')}\n)"
