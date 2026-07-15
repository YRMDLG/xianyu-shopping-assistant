from __future__ import annotations

from typing import Final


def _effective_item_values_cte(job_parameter: str) -> str:
    return f"""
        succeeded_refresh_ranked AS (
            SELECT
                refresh.refresh_snapshot_id,
                refresh.refresh_attempt_id,
                refresh.job_id,
                refresh.item_id,
                refresh.availability_status,
                refresh.checked_at,
                refresh.title,
                refresh.price_cents,
                refresh.source,
                row_number() OVER (
                    PARTITION BY refresh.job_id, refresh.item_id
                    ORDER BY attempt.attempt_number DESC, refresh.refresh_snapshot_id DESC
                ) AS refresh_rank
            FROM shortlist_refresh_snapshot AS refresh
            JOIN shortlist_refresh_attempt AS attempt
              ON attempt.refresh_attempt_id = refresh.refresh_attempt_id
             AND attempt.job_id = refresh.job_id
             AND attempt.item_id = refresh.item_id
             AND attempt.status = 'succeeded'
            WHERE refresh.job_id = {job_parameter}
        ),
        effective_item_values AS (
            SELECT
                detail.job_id,
                detail.item_id,
                detail.title AS initial_title,
                detail.price_cents AS initial_price_cents,
                detail.availability_status AS initial_availability_status,
                detail.collected_at AS initial_checked_at,
                refresh.refresh_attempt_id,
                refresh.title AS refreshed_title,
                refresh.price_cents AS refreshed_price_cents,
                refresh.availability_status AS refreshed_availability_status,
                refresh.checked_at AS refresh_checked_at,
                refresh.source AS refresh_source,
                COALESCE(NULLIF(trim(refresh.title), ''), detail.title) AS effective_title,
                COALESCE(refresh.price_cents, detail.price_cents) AS effective_price_cents,
                COALESCE(refresh.availability_status, detail.availability_status)
                    AS effective_availability_status,
                COALESCE(refresh.checked_at, detail.collected_at) AS effective_checked_at
            FROM item_detail AS detail
            LEFT JOIN succeeded_refresh_ranked AS refresh
              ON refresh.job_id = detail.job_id
             AND refresh.item_id = detail.item_id
             AND refresh.refresh_rank = 1
            WHERE detail.job_id = {job_parameter}
        )
    """.strip()


JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE: Final = _effective_item_values_cte("?1")
