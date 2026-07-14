from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any, cast

import pytest

from xianyu_shopping_assistant.details import POLICY_VERSION, Relevance
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.selection import (
    GiftDisposition,
    ProductContext,
    PublicCreditLevel,
    SelectionPriority,
    SelectionProfile,
    evaluate_hard_eligibility,
    evaluate_list_candidate,
    extract_detail_signals,
    rank_list_candidate_for_detail,
    serialize_detail_signals,
)


def _item(
    *,
    item_id: str = "item-1",
    title: str | None = "小米 Pad 7S Pro 12+256 近乎全新",
    price_cents: int | None = 230_000,
    original_price_cents: int | None = None,
    region: str | None = "杭州",
    thumbnail_url: str | None = "https://gw.alicdn.com/item-1.jpg",
    list_snapshot: dict[str, object] | None = None,
) -> ParsedSearchItem:
    return ParsedSearchItem(
        item_id=item_id,
        title=title,
        price_cents=price_cents,
        original_price_cents=original_price_cents,
        region=region,
        thumbnail_url=thumbnail_url,
        raw_position=1,
        first_position=1,
        list_snapshot=(list_snapshot if list_snapshot is not None else {"item_id": item_id, "title": title}),
    )


def _profile() -> SelectionProfile:
    return SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=("95 新", "近乎全新"),
        defect_terms=("磕碰", "掉漆", "划痕"),
        accepted_credit_levels=("良好", "优秀", "极好"),
        gift_terms=("原装键盘", "触控笔", "保护壳", "钢化膜"),
    )


def _context(keyword: str, alias_keyword: str | None = None) -> ProductContext:
    return ProductContext.from_keywords(keyword, alias_keyword)


def _selection_evidence(
    profile: SelectionProfile,
    *,
    revision: int = 3,
    selected: bool = True,
) -> dict[str, object]:
    return {
        "profile_hash": profile.canonical_hash,
        "profile_revision": revision,
        "classification_policy_version": POLICY_VERSION,
        "selected": selected,
        "priority": 0 if selected else 100,
        "reason": "relevant_in_budget" if selected else "relevance_excluded",
        "evidence": ["relevance=relevant", "price_cents=230000"],
    }


def _serialized_signals(
    profile: SelectionProfile,
    *,
    revision: int = 3,
    description: str = "个人自用，无磕碰，近乎全新。",
    metrics: dict[str, object] | None = None,
) -> dict[str, object]:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics=metrics,
        profile=profile,
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )
    return serialize_detail_signals(
        signals,
        profile=profile,
        profile_revision=revision,
        profile_source="refined",
        calculation_source="local_profile_recompute",
        computed_at="2026-07-14T08:00:00.000+00:00",
    )


def test_profile_normalizes_explicit_values_and_has_order_independent_identity() -> None:
    first = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=(" 近乎全新 ", "95　新", "95 新"),
        defect_terms=("磕碰", " 掉漆 "),
        accepted_credit_levels=("芝麻信用良好", "极好", "优秀", "极好"),
        gift_terms=("触控笔", " 原装键盘 ", "触控笔"),
    )
    second = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=("95 新", "近乎全新"),
        defect_terms=("掉漆", "磕碰"),
        accepted_credit_levels=("优秀", "极好", "良好"),
        gift_terms=("原装键盘", "触控笔"),
    )

    assert first.condition_terms == ("95 新", "近乎全新")
    assert first.defect_terms == ("掉漆", "磕碰")
    assert first.accepted_credit_levels == (
        PublicCreditLevel.EXCELLENT,
        PublicCreditLevel.VERY_GOOD,
        PublicCreditLevel.GOOD,
    )
    assert first.gift_terms == ("原装键盘", "触控笔")
    assert first.canonical_json == second.canonical_json
    assert first.canonical_hash == second.canonical_hash
    assert len(first.canonical_hash) == 64
    assert '"min_price_cents":200000' in first.canonical_json
    assert " " not in first.canonical_hash

    with pytest.raises(FrozenInstanceError):
        first.min_price_cents = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    ("kwargs", "error_type"),
    [
        ({"min_price_cents": True}, TypeError),
        ({"max_price_cents": 2.5}, TypeError),
        ({"min_price_cents": -1}, ValueError),
        ({"min_price_cents": 300, "max_price_cents": 200}, ValueError),
        ({"condition_terms": (" ",)}, ValueError),
        ({"defect_terms": ("x" * 41,)}, ValueError),
        ({"accepted_credit_levels": ("芝麻分 780",)}, ValueError),
        ({"gift_terms": tuple(f"赠品-{index}" for index in range(21))}, ValueError),
    ],
)
def test_profile_rejects_ambiguous_or_unbounded_explicit_values(
    kwargs: dict[str, object],
    error_type: type[Exception],
) -> None:
    with pytest.raises(error_type):
        SelectionProfile.from_explicit(**cast(Any, kwargs))


def test_list_filter_only_rejects_explicit_relevance_price_or_defect_conflicts() -> None:
    profile = _profile()

    excluded = evaluate_list_candidate(_item(), Relevance.EXCLUDED, profile)
    too_cheap = evaluate_list_candidate(_item(price_cents=199_999), Relevance.RELEVANT, profile)
    too_expensive = evaluate_list_candidate(_item(price_cents=250_001), Relevance.RELEVANT, profile)
    defective = evaluate_list_candidate(
        _item(title="小米 Pad 7S Pro 12+256，边框有磕碰"),
        Relevance.RELEVANT,
        profile,
    )

    assert (excluded.selected, excluded.reason) == (False, "relevance_excluded")
    assert (too_cheap.selected, too_cheap.reason) == (False, "price_below_minimum")
    assert (too_expensive.selected, too_expensive.reason) == (False, "price_above_maximum")
    assert (defective.selected, defective.reason) == (False, "explicit_defect")
    assert all(
        result.priority is SelectionPriority.EXCLUDED for result in (excluded, too_cheap, too_expensive, defective)
    )
    assert any("磕碰" in evidence for evidence in defective.evidence)


def test_list_filter_keeps_price_below_preferred_band_when_profile_has_no_hard_minimum() -> None:
    profile = SelectionProfile.from_explicit(
        min_price_cents=None,
        max_price_cents=250_000,
        defect_terms=("磕碰", "掉漆", "划痕"),
    )

    candidate = evaluate_list_candidate(
        _item(price_cents=190_000),
        Relevance.RELEVANT,
        profile,
    )

    assert candidate.selected is True
    assert candidate.priority is SelectionPriority.RELEVANT_IN_BUDGET
    assert candidate.reason == "relevant_in_budget"
    assert "price_cents=190000" in candidate.evidence


def test_detail_queue_rank_orders_same_lane_by_local_high_potential_signals() -> None:
    gift_terms = ("原装键盘", "触控笔")
    best = rank_list_candidate_for_detail(
        _item(
            item_id="best",
            title="小米 Pad 7S Pro 12+256 近乎全新，赠送原装键盘",
            original_price_cents=329_900,
        ),
        preferred_min_price_cents=200_000,
        preferred_max_price_cents=250_000,
        gift_terms=gift_terms,
    )
    less_complete = rank_list_candidate_for_detail(
        _item(
            item_id="less-complete",
            title="小米 Pad 7S Pro 12+256 近乎全新，赠送原装键盘",
            region=None,
            thumbnail_url=None,
        ),
        preferred_min_price_cents=200_000,
        preferred_max_price_cents=250_000,
        gift_terms=gift_terms,
    )
    near_new_only = rank_list_candidate_for_detail(
        _item(item_id="near-new", title="小米 Pad 7S Pro 12+256 近乎全新"),
        preferred_min_price_cents=200_000,
        preferred_max_price_cents=250_000,
        gift_terms=gift_terms,
    )
    price_only = rank_list_candidate_for_detail(
        _item(item_id="price-only", title="小米 Pad 7S Pro 12+256"),
        preferred_min_price_cents=200_000,
        preferred_max_price_cents=250_000,
        gift_terms=gift_terms,
    )
    below_band_with_every_other_signal = rank_list_candidate_for_detail(
        _item(
            item_id="below-band",
            title="小米 Pad 7S Pro 12+256 近乎全新，赠送原装键盘和触控笔",
            price_cents=190_000,
            original_price_cents=329_900,
        ),
        preferred_min_price_cents=200_000,
        preferred_max_price_cents=250_000,
        gift_terms=gift_terms,
    )

    assert best.price_band_match is True
    assert best.near_new_evidence
    assert best.included_gift_terms == ("原装键盘",)
    assert best.information_completeness > less_complete.information_completeness
    assert below_band_with_every_other_signal.price_band_match is False
    assert [
        best.sort_key,
        less_complete.sort_key,
        near_new_only.sort_key,
        price_only.sort_key,
        below_band_with_every_other_signal.sort_key,
    ] == sorted(
        (
            best.sort_key,
            less_complete.sort_key,
            near_new_only.sort_key,
            price_only.sort_key,
            below_band_with_every_other_signal.sort_key,
        )
    )


def test_detail_queue_rank_does_not_turn_preference_or_unknown_credit_into_hard_exclusion() -> None:
    profile = SelectionProfile.from_explicit(
        max_price_cents=250_000,
        accepted_credit_levels=("良好", "优秀", "极好"),
        gift_terms=("原装键盘",),
    )
    item = _item(
        title="小米 Pad 7S Pro 12+256 近乎全新，赠送原装键盘",
        price_cents=190_000,
    )

    selection = evaluate_list_candidate(item, Relevance.RELEVANT, profile)
    rank = rank_list_candidate_for_detail(
        item,
        preferred_min_price_cents=200_000,
        preferred_max_price_cents=250_000,
        gift_terms=profile.gift_terms,
    )

    assert selection.selected is True
    assert selection.priority is SelectionPriority.RELEVANT_IN_BUDGET
    assert rank.price_band_match is False
    assert rank.included_gift_terms == ("原装键盘",)


def test_list_filter_keeps_unknown_or_negated_signals_and_uses_stable_priority_lanes() -> None:
    profile = _profile()
    relevant_in_budget = evaluate_list_candidate(_item(), "relevant", profile)
    uncertain_in_budget = evaluate_list_candidate(_item(), "uncertain", profile)
    relevant_unknown_price = evaluate_list_candidate(
        _item(title="小米 Pad 7S Pro，成色看图", price_cents=None),
        "relevant",
        profile,
    )
    uncertain_unknown = evaluate_list_candidate(
        _item(title=None, price_cents=None),
        "uncertain",
        profile,
    )
    negated_defects = evaluate_list_candidate(
        _item(title="小米 Pad 7S Pro 12+256，无磕碰，无掉漆"),
        "relevant",
        profile,
    )

    assert relevant_in_budget.selected is True
    assert uncertain_in_budget.selected is True
    assert relevant_unknown_price.selected is True
    assert uncertain_unknown.selected is True
    assert negated_defects.selected is True
    assert [
        relevant_in_budget.priority,
        uncertain_in_budget.priority,
        relevant_unknown_price.priority,
        uncertain_unknown.priority,
    ] == [
        SelectionPriority.RELEVANT_IN_BUDGET,
        SelectionPriority.UNCERTAIN_IN_BUDGET,
        SelectionPriority.RELEVANT_INSUFFICIENT,
        SelectionPriority.OTHER_RETAINED,
    ]
    assert relevant_unknown_price.reason == "relevant_insufficient_evidence"
    assert uncertain_unknown.reason == "retained_for_detail"
    assert any(evidence == "price_cents=unknown" for evidence in relevant_unknown_price.evidence)


@pytest.mark.parametrize(
    ("title", "evidence_prefix"),
    (
        ("平板无磕碰，赠送保护壳有划痕/键盘有磕碰", "accessory_defect="),
        ("机器本体无掉漆，触控笔有掉漆", "uncertain_defect="),
        ("设备本身无划痕，充电器有磕碰", "uncertain_defect="),
    ),
)
def test_list_filter_retains_explicit_accessory_defects_with_bounded_evidence(
    title: str,
    evidence_prefix: str,
) -> None:
    result = evaluate_list_candidate(
        _item(title=title),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert result.selected is True
    assert result.reason == "relevant_in_budget"
    assert any(evidence.startswith(evidence_prefix) for evidence in result.evidence)
    assert all(len(evidence) <= 200 for evidence in result.evidence)


@pytest.mark.parametrize(
    "title",
    (
        "赠送键盘，轻微磕碰",
        "平板和保护壳都有划痕",
    ),
)
def test_list_filter_retains_uncertain_defect_ownership(title: str) -> None:
    result = evaluate_list_candidate(
        _item(title=title),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert result.selected is True
    assert result.reason == "relevant_in_budget"
    assert any(evidence.startswith("uncertain_defect=") for evidence in result.evidence)


def test_list_filter_still_rejects_body_defect_in_mixed_accessory_text() -> None:
    result = evaluate_list_candidate(
        _item(title="保护壳有划痕，但机身边框有磕碰"),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert (result.selected, result.reason) == (False, "explicit_defect")
    assert "defect_term=磕碰" in result.evidence
    assert "snippet=机身边框有磕碰" in result.evidence


def test_list_filter_treats_exact_price_bounds_as_in_budget() -> None:
    profile = _profile()

    lower = evaluate_list_candidate(_item(price_cents=200_000), Relevance.RELEVANT, profile)
    upper = evaluate_list_candidate(_item(price_cents=250_000), Relevance.RELEVANT, profile)

    assert lower.priority is SelectionPriority.RELEVANT_IN_BUDGET
    assert upper.priority is SelectionPriority.RELEVANT_IN_BUDGET


def test_list_filter_reads_real_network_rich_title_text_segments() -> None:
    item = _item(
        title="小米 Pad 7S Pro 12+256",
        list_snapshot={
            "data": {
                "item": {
                    "main": {
                        "exContent": {
                            "title": "小米 Pad 7S Pro 12+256",
                            "richTitle": [
                                {"type": "Text", "data": {"text": "近乎全新，边框有磕碰"}},
                                {
                                    "type": "Image",
                                    "data": {
                                        "text": "图片节点中的掉漆文字不得作为说明",
                                        "url": "https://gw.alicdn.com/tag.png",
                                    },
                                },
                            ],
                        }
                    }
                }
            }
        },
    )

    result = evaluate_list_candidate(item, Relevance.RELEVANT, _profile())

    assert (result.selected, result.reason) == (False, "explicit_defect")
    assert "defect_term=磕碰" in result.evidence
    assert "snippet=边框有磕碰" in result.evidence


def test_list_filter_does_not_recursively_absorb_unrelated_nested_text() -> None:
    item = _item(
        title="小米 Pad 7S Pro 12+256 近乎全新",
        list_snapshot={
            "data": {
                "item": {
                    "main": {
                        "exContent": {
                            "title": "小米 Pad 7S Pro 12+256 近乎全新",
                            "richTitle": [{"type": "Text", "data": {"text": "近乎全新"}}],
                        }
                    }
                },
                "recommendations": [
                    {
                        "description": "相关推荐商品有磕碰",
                        "richTitle": [{"type": "Text", "data": {"text": "掉漆处理机"}}],
                    }
                ],
                "telemetry": {"description": "埋点字段包含划痕"},
            }
        },
    )

    result = evaluate_list_candidate(item, Relevance.RELEVANT, _profile())

    assert result.selected is True
    assert result.reason == "relevant_in_budget"


def test_detail_signals_extract_near_new_preferences_and_only_explicit_defects() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256 近乎全新",
        description="个人自用，无磕碰，无划痕，外观保持很好。",
        condition_text="95 新",
        detail_seller_metrics={"zhima_level": "芝麻信用极好"},
        profile=_profile(),
    )

    assert {flag.term for flag in signals.near_new_flags} >= {"近乎全新", "95 新"}
    assert {flag.term for flag in signals.condition_flags} == {"近乎全新", "95 新"}
    assert signals.defect_flags == ()
    assert signals.credit_level is PublicCreditLevel.VERY_GOOD
    assert signals.credit_accepted is True
    assert signals.credit_conflict is False
    assert all(len(flag.evidence) <= 160 for flag in (*signals.near_new_flags, *signals.condition_flags))


def test_detail_signals_keep_bounded_evidence_for_each_explicit_defect() -> None:
    description = f"{'正常使用' * 80}，边框有磕碰；屏幕无划痕；背板存在掉漆。"

    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="9 成新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    assert {flag.term for flag in signals.defect_flags} == {"磕碰", "掉漆"}
    assert all(len(flag.evidence) <= 160 for flag in signals.defect_flags)
    assert all(flag.term in flag.evidence for flag in signals.defect_flags)


def test_detail_signals_treat_unscoped_first_defect_as_item_evidence() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="右上角有磕碰，功能正常。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert {flag.term for flag in signals.defect_flags} == {"磕碰"}
    assert signals.accessory_defect_flags == ()
    assert signals.uncertain_defect_flags == ()


def test_detail_signals_use_explicit_forward_accessory_assignment() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="有划痕，指的是保护壳；平板本体完好。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert signals.defect_flags == ()
    assert {flag.term for flag in signals.accessory_defect_flags} == {"划痕"}
    assert signals.uncertain_defect_flags == ()


@pytest.mark.parametrize(
    ("description", "expected_scope"),
    (
        ("保护壳成色一般。使用时间较长。上面有划痕；平板本体完好。", "accessory"),
        ("保护壳成色一般。使用时间较长。轻微划痕；平板本体完好。", "uncertain"),
    ),
)
def test_detail_signals_keep_recent_entity_only_for_explicit_reference(
    description: str,
    expected_scope: str,
) -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert signals.defect_flags == ()
    if expected_scope == "accessory":
        assert {flag.term for flag in signals.accessory_defect_flags} == {"划痕"}
        assert signals.uncertain_defect_flags == ()
    else:
        assert signals.accessory_defect_flags == ()
        assert {flag.term for flag in signals.uncertain_defect_flags} == {"划痕"}


def test_detail_signals_do_not_promote_accessory_or_uncertain_defects_to_body_flags() -> None:
    accessory_only = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="平板本体无磕碰，保护壳有划痕，键盘有掉漆，充电器有磕碰。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )
    uncertain = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="平板和保护壳都有划痕。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert accessory_only.defect_flags == ()
    assert {flag.term for flag in accessory_only.accessory_defect_flags} == {"划痕"}
    assert {flag.term for flag in accessory_only.uncertain_defect_flags} == {"磕碰", "掉漆"}
    assert uncertain.defect_flags == ()
    assert uncertain.accessory_defect_flags == ()
    assert {flag.term for flag in uncertain.uncertain_defect_flags} == {"划痕"}


@pytest.mark.parametrize(
    ("keyword", "title", "expected_reason"),
    (
        ("笔记本电脑", "笔记本电脑键盘有明显划痕", "explicit_defect"),
        ("机械键盘", "机械键盘本体边框有磕碰", "explicit_defect"),
        ("蓝牙鼠标", "蓝牙鼠标外壳有掉漆", "explicit_defect"),
        ("无线耳机", "无线耳机本体有划痕", "explicit_defect"),
    ),
)
def test_product_context_forces_search_subject_components_to_item_scope(
    keyword: str,
    title: str,
    expected_reason: str,
) -> None:
    result = evaluate_list_candidate(
        _item(title=title),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context(keyword),
    )

    assert (result.selected, result.reason) == (False, expected_reason)


def test_tablet_context_requires_relationship_evidence_before_keyboard_is_accessory() -> None:
    context = _context("小米 Pad 7S Pro 12+256")
    unrelated = evaluate_list_candidate(
        _item(title="小米 Pad 7S Pro，键盘有划痕"),
        Relevance.RELEVANT,
        _profile(),
        product_context=context,
    )
    related = evaluate_list_candidate(
        _item(title="小米 Pad 7S Pro，赠送键盘，键盘有划痕"),
        Relevance.RELEVANT,
        _profile(),
        product_context=context,
    )

    assert unrelated.selected is True
    assert any(value.startswith("uncertain_defect=") for value in unrelated.evidence)
    assert related.selected is True
    assert any(value.startswith("accessory_defect=") for value in related.evidence)


@pytest.mark.parametrize(
    "title",
    (
        "机身有磕碰/保护壳无划痕",
        "机器有磕碰送键盘",
        "不含键盘机身有磕碰",
    ),
)
def test_each_defect_occurrence_uses_nearest_entity_scope(title: str) -> None:
    result = evaluate_list_candidate(
        _item(title=title),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert (result.selected, result.reason) == (False, "explicit_defect")
    assert "defect_term=磕碰" in result.evidence


@pytest.mark.parametrize(
    "title",
    (
        "机身不是磕碰，只是灰尘",
        "机身并非划痕，只是反光",
        "机身不算掉漆，是可擦灰尘",
        "机身没有磕碰和划痕",
        "机身无磕碰划痕掉漆",
        "机身有划痕吗？没有",
    ),
)
def test_explicit_parallel_and_question_answer_negations_do_not_reject(title: str) -> None:
    result = evaluate_list_candidate(
        _item(title=title),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert result.selected is True
    assert result.reason == "relevant_in_budget"


def test_double_negation_remains_positive_defect_evidence() -> None:
    result = evaluate_list_candidate(
        _item(title="机身不是没有划痕"),
        Relevance.RELEVANT,
        _profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert (result.selected, result.reason) == (False, "explicit_defect")
    assert "defect_term=划痕" in result.evidence


@pytest.mark.parametrize(
    "description",
    (
        "保护壳成色一般。上面有划痕",
        "原盒有磕碰，机器本体完美",
        "包装有掉漆，机身没有磕碰",
    ),
)
def test_accessory_pronoun_and_packaging_aliases_remain_accessory_evidence(description: str) -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert signals.defect_flags == ()
    assert signals.accessory_defect_flags


def test_damaged_included_gift_is_preserved_as_accessory_evidence() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256，送原装键盘",
        description="原装键盘随机器赠送；键盘有掉漆。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
        product_context=_context("小米 Pad 7S Pro 12+256"),
    )

    assert ("原装键盘", GiftDisposition.INCLUDED) in {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert signals.defect_flags == ()
    assert {flag.term for flag in signals.accessory_defect_flags} == {"掉漆"}


@pytest.mark.parametrize(
    ("metrics", "level", "accepted"),
    [
        ({"zhima_level": "芝麻信用极好"}, PublicCreditLevel.VERY_GOOD, True),
        ({"seller_credit_level": "信用优秀"}, PublicCreditLevel.EXCELLENT, True),
        ({"credit_level": "中等"}, PublicCreditLevel.MEDIUM, False),
        ({"zhima_level": "芝麻分 780"}, None, None),
        ({"zhima_level": 780}, None, None),
    ],
)
def test_detail_credit_only_accepts_public_text_levels(
    metrics: dict[str, object],
    level: PublicCreditLevel | None,
    accepted: bool | None,
) -> None:
    signals = extract_detail_signals(
        title=None,
        description=None,
        condition_text=None,
        detail_seller_metrics=metrics,
        profile=_profile(),
    )

    assert signals.credit_level is level
    assert signals.credit_accepted is accepted


def test_detail_credit_conflict_does_not_choose_the_more_favorable_level() -> None:
    signals = extract_detail_signals(
        title=None,
        description=None,
        condition_text=None,
        detail_seller_metrics={
            "zhima_level": "极好",
            "seller_credit_level": "中等",
        },
        profile=_profile(),
    )

    assert signals.credit_level is None
    assert signals.credit_accepted is None
    assert signals.credit_conflict is True


def test_detail_gift_claims_distinguish_included_add_on_separate_and_uncertain() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256，送原装键盘",
        description="触控笔加 100 元可带；保护壳另售；钢化膜可能赠送。",
        condition_text="95 新",
        detail_seller_metrics={"credit_level": "良好"},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {
        ("原装键盘", GiftDisposition.INCLUDED),
        ("触控笔", GiftDisposition.ADD_ON),
        ("保护壳", GiftDisposition.SEPARATE),
        ("钢化膜", GiftDisposition.UNCERTAIN),
    }
    assert all(len(claim.evidence) <= 160 for claim in signals.gift_claims)
    assert all(claim.term in claim.evidence for claim in signals.gift_claims)


@pytest.mark.parametrize(
    "description",
    (
        "带原装键盘需加价 500 元。",
        "带原装键盘可加价 500 元。",
    ),
)
def test_detail_gift_claims_do_not_treat_paid_keyboard_as_included(description: str) -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {("原装键盘", GiftDisposition.ADD_ON)}


@pytest.mark.parametrize(
    ("description", "expected_terms"),
    (
        ("带原装键盘，可加价 500 元。", {"原装键盘"}),
        ("原装键盘和触控笔全套出，需加价 500 元。", {"原装键盘", "触控笔"}),
    ),
)
def test_detail_gift_claims_carry_pure_add_on_clause_to_previous_gifts(
    description: str,
    expected_terms: set[str],
) -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {(term, GiftDisposition.ADD_ON) for term in expected_terms}
    assert all("加价" in claim.evidence for claim in signals.gift_claims)


def test_detail_gift_claims_keep_explicit_separate_before_adjacent_add_on_clause() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="原装键盘另售，需加价 500 元。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {("原装键盘", GiftDisposition.SEPARATE)}


@pytest.mark.parametrize(
    "description",
    (
        "原装键盘和触控笔不一起出。",
        "原装键盘和触控笔不会全套出。",
        "原装键盘和触控笔不能全套出。",
        "原装键盘和触控笔并非一起出。",
    ),
)
def test_detail_gift_claims_do_not_treat_negated_bundle_as_included(description: str) -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {
        ("原装键盘", GiftDisposition.SEPARATE),
        ("触控笔", GiftDisposition.SEPARATE),
    }


@pytest.mark.parametrize(
    "description",
    (
        "未附带原装键盘。",
        "没送原装键盘。",
        "不会送原装键盘。",
        "不能附赠原装键盘。",
        "并非附带原装键盘。",
    ),
)
def test_detail_gift_claims_treat_negated_transfer_as_separate(description: str) -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description=description,
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {("原装键盘", GiftDisposition.SEPARATE)}


def test_detail_gift_claims_recognize_bundle_transfer_wording() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="原装键盘和触控笔全套出。",
        condition_text="95 新",
        detail_seller_metrics={},
        profile=_profile(),
    )

    dispositions = {(claim.term, claim.disposition) for claim in signals.gift_claims}
    assert dispositions == {
        ("原装键盘", GiftDisposition.INCLUDED),
        ("触控笔", GiftDisposition.INCLUDED),
    }


def test_detail_gift_claims_ignore_capability_mentions_without_transfer_claim() -> None:
    signals = extract_detail_signals(
        title="小米 Pad 7S Pro 12+256",
        description="平板支持连接原装键盘和触控笔，具体兼容性请看官网。",
        condition_text=None,
        detail_seller_metrics=None,
        profile=_profile(),
    )

    assert signals.gift_claims == ()


def test_detail_extraction_rejects_runtime_type_confusion() -> None:
    with pytest.raises(TypeError, match="详情描述"):
        extract_detail_signals(
            title=None,
            description=cast(Any, 123),
            condition_text=None,
            detail_seller_metrics=None,
            profile=_profile(),
        )


@pytest.mark.parametrize(
    ("price_cents", "expected_reason"),
    [
        (200_000, "eligible"),
        (250_000, "eligible"),
        (199_999, "price_below_minimum"),
        (250_001, "price_above_maximum"),
        (None, "price_invalid"),
        (cast(Any, True), "price_invalid"),
    ],
)
def test_hard_eligibility_applies_exact_detail_price_bounds(
    price_cents: int | None,
    expected_reason: str,
) -> None:
    profile = _profile()

    decision = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=price_cents,
        selection_evidence=_selection_evidence(profile),
        detail_signals=_serialized_signals(profile),
    )

    assert decision.reason == expected_reason
    assert decision.eligible is (expected_reason == "eligible")
    assert decision.evidence_valid is (expected_reason != "price_invalid")


def test_hard_eligibility_rejects_only_confirmed_body_defect_or_low_credit() -> None:
    profile = _profile()
    body_defect = _serialized_signals(profile, description="机身边框有磕碰。")
    low_credit = _serialized_signals(
        profile,
        metrics={"zhima_level": "芝麻信用一般"},
    )

    body = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence=_selection_evidence(profile),
        detail_signals=body_defect,
    )
    credit = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence=_selection_evidence(profile),
        detail_signals=low_credit,
    )

    assert (body.eligible, body.reason) == (False, "item_defect")
    assert "磕碰" in repr(body.evidence)
    assert (credit.eligible, credit.reason) == (False, "credit_not_accepted")


def test_hard_eligibility_retains_unknown_credit_and_accessory_or_uncertain_defects() -> None:
    profile = _profile()
    signals = _serialized_signals(
        profile,
        description="平板本体无磕碰，赠送保护壳有划痕；键盘有掉漆。",
        metrics=None,
    )

    decision = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="uncertain",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence=_selection_evidence(profile),
        detail_signals=signals,
    )

    assert decision.eligible is True
    assert decision.reason == "eligible"
    assert "credit_accepted=unknown" in decision.evidence
    assert any(value.endswith("_defect_count=1") for value in decision.evidence)


@pytest.mark.parametrize(
    ("tamper_target", "field", "value", "expected_reason"),
    [
        ("selection", "profile_hash", "0" * 64, "selection_profile_mismatch"),
        ("selection", "profile_revision", 2, "selection_profile_revision_mismatch"),
        ("selection", "classification_policy_version", "old", "selection_policy_mismatch"),
        ("selection", "selected", False, "selection_decision_mismatch"),
        ("signals", "profile_hash", "0" * 64, "detail_signals_profile_mismatch"),
        ("signals", "defect_flags", "not-a-list", "defect_flags_invalid"),
        ("signals", "credit_accepted", "unknown", "credit_accepted_invalid"),
    ],
)
def test_hard_eligibility_fails_closed_for_stale_or_malformed_evidence(
    tamper_target: str,
    field: str,
    value: object,
    expected_reason: str,
) -> None:
    profile = _profile()
    selection = _selection_evidence(profile)
    signals = _serialized_signals(profile)
    target = selection if tamper_target == "selection" else signals
    target[field] = value

    decision = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence=selection,
        detail_signals=signals,
    )

    assert (decision.eligible, decision.evidence_valid, decision.reason) == (False, False, expected_reason)


def test_hard_eligibility_honors_current_selection_and_detail_state() -> None:
    profile = _profile()
    not_selected = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=False,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence=_selection_evidence(profile, selected=False),
        detail_signals=_serialized_signals(profile),
    )
    failed_detail = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="failed",
        detail_selected=True,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence={},
        detail_signals={},
    )

    assert (not_selected.eligible, not_selected.reason) == (False, "detail_not_selected")
    assert (failed_detail.eligible, failed_detail.reason) == (False, "detail_not_succeeded")


@pytest.mark.parametrize(
    ("availability_status", "eligible", "reason"),
    [
        ("available", True, "eligible"),
        ("unknown", True, "eligible"),
        ("unavailable", False, "availability_unavailable"),
    ],
)
def test_hard_eligibility_rejects_only_explicit_unavailability(
    availability_status: str,
    eligible: bool,
    reason: str,
) -> None:
    profile = _profile()

    decision = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status=availability_status,
        price_cents=230_000,
        selection_evidence=_selection_evidence(profile),
        detail_signals=_serialized_signals(profile),
    )

    assert (decision.eligible, decision.reason) == (eligible, reason)
    if availability_status == "unknown":
        assert "availability_status=unknown" in decision.evidence


def test_hard_eligibility_retains_zero_price_without_positive_minimum_for_manual_review() -> None:
    profile = SelectionProfile.from_explicit(max_price_cents=250_000)

    decision = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=0,
        selection_evidence=_selection_evidence(profile),
        detail_signals=_serialized_signals(profile),
    )

    assert decision.eligible is True
    assert "price_cents=0" in decision.evidence


def test_hard_eligibility_retains_conflicting_public_credit_only_for_further_evidence() -> None:
    profile = _profile()
    signals = _serialized_signals(
        profile,
        metrics={"zhima_level": "极好", "seller_credit_level": "一般"},
    )

    decision = evaluate_hard_eligibility(
        profile=profile,
        profile_revision=3,
        relevance="relevant",
        detail_status="succeeded",
        detail_selected=True,
        availability_status="unknown",
        price_cents=230_000,
        selection_evidence=_selection_evidence(profile),
        detail_signals=signals,
    )

    assert decision.eligible is True
    assert "credit_accepted=unknown" in decision.evidence
    assert "credit_conflict=true" in decision.evidence
