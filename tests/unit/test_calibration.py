from __future__ import annotations

from xianyu_shopping_assistant.calibration import (
    CalibrationLabel,
    CalibrationReason,
    CalibrationSample,
    evaluate_keyword_sample,
)
from xianyu_shopping_assistant.purchase import (
    ComponentType,
    ConstraintOperator,
    HardwareConstraint,
    PurchaseGoal,
)


def _memory_goal() -> PurchaseGoal:
    return PurchaseGoal(
        component_type=ComponentType.MEMORY,
        target_quantity=2,
        hard_constraints=(
            HardwareConstraint("memory.generation", ConstraintOperator.EQUALS, "DDR4"),
            HardwareConstraint("memory.form_factor", ConstraintOperator.EQUALS, "SO-DIMM"),
            HardwareConstraint("memory.capacity_gb", ConstraintOperator.EQUALS, 16, "GB"),
            HardwareConstraint("memory.jedec_speed_mt_s", ConstraintOperator.EQUALS, 3200, "MT/s"),
            HardwareConstraint("memory.voltage_v", ConstraintOperator.EQUALS, 1.2, "V"),
            HardwareConstraint("memory.ecc", ConstraintOperator.EQUALS, False),
        ),
    )


def _samples(*titles: str) -> tuple[CalibrationSample, ...]:
    return tuple(CalibrationSample(item_id=f"item-{index}", title=title) for index, title in enumerate(titles))


def test_16x2_desktop_dominated_sample_is_rejected_after_one_preview() -> None:
    decision = evaluate_keyword_sample(
        "16X2",
        _memory_goal(),
        _samples(
            "金士顿 DDR4 3200 16G 台式机内存条",
            "海盗船 DDR4 3200 16GB×2 台式机套条",
            "三星 DDR4 2666 16G 台式机 DIMM",
            "服务器 REG ECC 16G 内存",
            "DDR4 台式机内存散热马甲",
            "金士顿 16G 台式内存条",
            "三星 DDR4 3200 16G 笔记本内存",
            "海力士 DDR4 3200 16GB SO-DIMM",
            "DDR4 16G 内存条，规格看图",
            "笔记本内存盒 空盒",
        ),
    )

    assert decision.accepted is False
    assert decision.reason is CalibrationReason.MULTIPLE_THRESHOLDS_FAILED
    assert decision.raw_item_count == 10
    assert decision.conflict_count >= 6
    assert decision.classifications[0].conflict_category == "desktop_or_server_memory"


def test_precise_laptop_memory_keyword_passes_standard_gate() -> None:
    titles = tuple(
        f"品牌{index} DDR4 3200 16G 笔记本内存 SO-DIMM" if index < 7 else "DDR4 16G 内存条，规格看图"
        for index in range(10)
    )
    decision = evaluate_keyword_sample("DDR4 3200 16G 笔记本内存", _memory_goal(), _samples(*titles))

    assert decision.accepted is True
    assert decision.reason is CalibrationReason.ACCEPTED_STANDARD
    assert decision.strong_match_count == 7
    assert decision.conflict_count == 0
    assert decision.strong_ratio == 0.7


def test_standard_gate_accepts_exact_fifty_and_twenty_percent_boundaries() -> None:
    decision = evaluate_keyword_sample(
        "边界词",
        _memory_goal(),
        _samples(
            *("DDR4 3200 16G 笔记本内存 SO-DIMM" for _ in range(5)),
            "DDR4 3200 16G 台式机内存",
            "DDR5 3200 16G 笔记本内存",
            *("DDR4 内存条，规格看图" for _ in range(3)),
        ),
    )

    assert decision.accepted is True
    assert decision.strong_ratio == 0.5
    assert decision.conflict_ratio == 0.2


def test_standard_gate_rejects_conflict_ratio_above_twenty_percent() -> None:
    decision = evaluate_keyword_sample(
        "冲突边界",
        _memory_goal(),
        _samples(
            *("DDR4 3200 16G 笔记本内存 SO-DIMM" for _ in range(7)),
            *("DDR4 3200 16G 台式机内存" for _ in range(3)),
        ),
    )

    assert decision.accepted is False
    assert decision.reason is CalibrationReason.CONFLICT_RATIO_HIGH


def test_small_sample_passes_with_three_strong_and_no_dominant_conflict() -> None:
    decision = evaluate_keyword_sample(
        "小样本",
        _memory_goal(),
        _samples(
            "DDR4 3200 16G 笔记本内存 SO-DIMM",
            "三星 DDR4 3200 16GB 笔记本内存",
            "海力士 DDR4 3200 16G SO-DIMM",
            "DDR4 内存条，规格看图",
            "DDR4 3200 16G 台式机内存",
        ),
    )

    assert decision.accepted is True
    assert decision.reason is CalibrationReason.ACCEPTED_SMALL_SAMPLE


def test_small_sample_rejects_dominant_conflict_category_before_strong_count() -> None:
    decision = evaluate_keyword_sample(
        "小样本冲突",
        _memory_goal(),
        _samples(
            "DDR4 3200 16G 笔记本内存 SO-DIMM",
            "DDR4 3200 16G 台式机内存",
            "金士顿 DDR4 台式机内存",
            "三星 DDR4 台式 DIMM",
            "海力士 DDR4 台式机内存",
        ),
    )

    assert decision.accepted is False
    assert decision.reason is CalibrationReason.SMALL_SAMPLE_DOMINANT_CONFLICT


def test_empty_and_uncertain_samples_fail_closed() -> None:
    empty = evaluate_keyword_sample("空结果", _memory_goal(), ())
    uncertain = evaluate_keyword_sample(
        "模糊结果",
        _memory_goal(),
        _samples("DDR4 内存条，规格看图", "内存条", "PC4-3200 内存"),
    )

    assert empty.reason is CalibrationReason.EMPTY_SAMPLE
    assert uncertain.reason is CalibrationReason.SMALL_SAMPLE_STRONG_COUNT_LOW
    assert all(item.label is CalibrationLabel.UNCERTAIN for item in uncertain.classifications)


def test_identified_item_without_title_is_uncertain_instead_of_conflict() -> None:
    decision = evaluate_keyword_sample(
        "DDR4 3200 16G 笔记本内存",
        _memory_goal(),
        (CalibrationSample(item_id="missing-title", title=None),),
    )

    assert decision.classifications[0].label is CalibrationLabel.UNCERTAIN
    assert decision.classifications[0].conflict_category is None
