from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from xianyu_shopping_assistant.purchase import (
    ComponentType,
    ConstraintOperator,
    HardwareConstraint,
    PurchaseGoal,
    ScalarValue,
)

_MEMORY_PRODUCT_PATTERN: Final = re.compile(
    r"(?:内存(?:条)?|ddr[345]|pc[345]-?\d+|sodimm|so-dimm|udimm)", re.IGNORECASE
)
_MEMORY_ACCESSORY_PATTERN: Final = re.compile(r"(?:内存散热|散热马甲|内存盒|包装盒|空盒|维修|回收|求购|租赁)")
_DESKTOP_MEMORY_PATTERN: Final = re.compile(
    r"(?:台式机|台式|桌面机|udimm|(?<!so-)(?<!so)\bdimm\b)",
    re.IGNORECASE,
)
_LAPTOP_MEMORY_PATTERN: Final = re.compile(r"(?:笔记本|手提电脑|sodimm|so-dimm|260\s*针)", re.IGNORECASE)
_SERVER_MEMORY_PATTERN: Final = re.compile(r"(?:服务器|reg\s*ecc|rdimm|lrdimm)", re.IGNORECASE)
_GENERATION_PATTERN: Final = re.compile(r"\bddr\s*([345])\b", re.IGNORECASE)
_CAPACITY_PATTERN: Final = re.compile(r"(?:^|\D)(4|8|16|32|64)\s*(?:g|gb)\b", re.IGNORECASE)
_SPEED_PATTERN: Final = re.compile(r"\b(1600|1866|2133|2400|2666|2933|3200|4800|5200|5600|6000)\b")
_STORAGE_PRODUCT_PATTERN: Final = re.compile(r"(?:ssd|固态硬盘|硬盘|nvme|sata|m\.2)", re.IGNORECASE)
_NETWORK_PRODUCT_PATTERN: Final = re.compile(r"(?:网卡|无线卡|wifi|wi-fi|蓝牙卡)", re.IGNORECASE)
_NON_ECC_PATTERN: Final = re.compile(r"(?:non[- ]?ecc|非\s*ecc|无\s*ecc)", re.IGNORECASE)
_ECC_PATTERN: Final = re.compile(r"\becc\b", re.IGNORECASE)


class CalibrationLabel(StrEnum):
    """第一页样本与采购目标的关系。"""

    STRONG_MATCH = "strong_match"
    CONFLICT = "conflict"
    UNCERTAIN = "uncertain"


class CalibrationReason(StrEnum):
    """关键词通过或拒绝的稳定原因码。"""

    ACCEPTED_STANDARD = "accepted_standard"
    ACCEPTED_SMALL_SAMPLE = "accepted_small_sample"
    EMPTY_SAMPLE = "empty_sample"
    STRONG_RATIO_LOW = "strong_ratio_low"
    CONFLICT_RATIO_HIGH = "conflict_ratio_high"
    MULTIPLE_THRESHOLDS_FAILED = "multiple_thresholds_failed"
    SMALL_SAMPLE_STRONG_COUNT_LOW = "small_sample_strong_count_low"
    SMALL_SAMPLE_DOMINANT_CONFLICT = "small_sample_dominant_conflict"


@dataclass(frozen=True, slots=True)
class CalibrationSample:
    """搜索第一页中的最小公开列表样本。"""

    item_id: str
    title: str | None
    subtitle: str = ""

    def __post_init__(self) -> None:
        if not self.item_id or len(self.item_id) > 160:
            raise ValueError("校准样本商品 ID 无效。")
        if self.title is not None and (not self.title.strip() or len(self.title) > 1000):
            raise ValueError("校准样本文本无效。")
        if len(self.subtitle) > 1000:
            raise ValueError("校准样本文本无效。")


@dataclass(frozen=True, slots=True)
class ClassifiedCalibrationSample:
    """一个样本的分类、冲突品类和可解释原因。"""

    item_id: str
    label: CalibrationLabel
    reason: str
    conflict_category: str | None = None


@dataclass(frozen=True, slots=True)
class CalibrationDecision:
    """一个关键词第一页样本的质量门结论。"""

    keyword: str
    accepted: bool
    reason: CalibrationReason
    raw_item_count: int
    strong_match_count: int
    uncertain_count: int
    conflict_count: int
    strong_ratio: float
    conflict_ratio: float
    conflict_categories: tuple[tuple[str, int], ...]
    classifications: tuple[ClassifiedCalibrationSample, ...]


def evaluate_keyword_sample(
    keyword: str,
    goal: PurchaseGoal,
    samples: tuple[CalibrationSample, ...],
) -> CalibrationDecision:
    """分类第一页全部样本并应用标准或小样本质量门。"""
    if not keyword.strip() or len(keyword) > 120:
        raise ValueError("校准关键词必须是 1 至 120 个字符。")
    if len(samples) > 100:
        raise ValueError("单次校准最多接受 100 个第一页样本。")
    if len({sample.item_id for sample in samples}) != len(samples):
        raise ValueError("校准样本商品 ID 不能重复。")
    classifications = tuple(classify_calibration_sample(goal, sample) for sample in samples)
    counts = Counter(classification.label for classification in classifications)
    categories = Counter(
        classification.conflict_category
        for classification in classifications
        if classification.label is CalibrationLabel.CONFLICT and classification.conflict_category is not None
    )
    raw_count = len(classifications)
    strong_count = counts[CalibrationLabel.STRONG_MATCH]
    conflict_count = counts[CalibrationLabel.CONFLICT]
    uncertain_count = counts[CalibrationLabel.UNCERTAIN]
    strong_ratio = 0.0 if raw_count == 0 else strong_count / raw_count
    conflict_ratio = 0.0 if raw_count == 0 else conflict_count / raw_count
    accepted, reason = _quality_gate(
        raw_count=raw_count,
        strong_count=strong_count,
        conflict_count=conflict_count,
        strong_ratio=strong_ratio,
        conflict_ratio=conflict_ratio,
        conflict_categories=categories,
    )
    return CalibrationDecision(
        keyword=keyword,
        accepted=accepted,
        reason=reason,
        raw_item_count=raw_count,
        strong_match_count=strong_count,
        uncertain_count=uncertain_count,
        conflict_count=conflict_count,
        strong_ratio=strong_ratio,
        conflict_ratio=conflict_ratio,
        conflict_categories=tuple(sorted((str(key), count) for key, count in categories.items())),
        classifications=classifications,
    )


def classify_calibration_sample(
    goal: PurchaseGoal,
    sample: CalibrationSample,
) -> ClassifiedCalibrationSample:
    """按组件类型和显式硬条件保守分类单个样本。"""
    if sample.title is None:
        return ClassifiedCalibrationSample(
            item_id=sample.item_id,
            label=CalibrationLabel.UNCERTAIN,
            reason="商品身份已识别，但列表标题缺失",
        )
    text = _normalize_text(f"{sample.title} {sample.subtitle}")
    if goal.component_type is ComponentType.MEMORY:
        label, reason, category = _classify_memory(goal, text)
    elif goal.component_type is ComponentType.STORAGE:
        label, reason, category = _classify_simple_component(goal, text, _STORAGE_PRODUCT_PATTERN, "storage")
    else:
        label, reason, category = _classify_simple_component(goal, text, _NETWORK_PRODUCT_PATTERN, "network_card")
    return ClassifiedCalibrationSample(
        item_id=sample.item_id,
        label=label,
        reason=reason,
        conflict_category=category,
    )


def _quality_gate(
    *,
    raw_count: int,
    strong_count: int,
    conflict_count: int,
    strong_ratio: float,
    conflict_ratio: float,
    conflict_categories: Counter[str],
) -> tuple[bool, CalibrationReason]:
    if raw_count == 0:
        return False, CalibrationReason.EMPTY_SAMPLE
    if raw_count < 10:
        dominant_conflict = any(count * 2 > raw_count for category, count in conflict_categories.items() if category)
        if dominant_conflict:
            return False, CalibrationReason.SMALL_SAMPLE_DOMINANT_CONFLICT
        if strong_count < 3:
            return False, CalibrationReason.SMALL_SAMPLE_STRONG_COUNT_LOW
        return True, CalibrationReason.ACCEPTED_SMALL_SAMPLE
    strong_failed = strong_ratio < 0.50
    conflict_failed = conflict_ratio > 0.20
    if strong_failed and conflict_failed:
        return False, CalibrationReason.MULTIPLE_THRESHOLDS_FAILED
    if strong_failed:
        return False, CalibrationReason.STRONG_RATIO_LOW
    if conflict_failed:
        return False, CalibrationReason.CONFLICT_RATIO_HIGH
    return True, CalibrationReason.ACCEPTED_STANDARD


def _classify_memory(
    goal: PurchaseGoal,
    text: str,
) -> tuple[CalibrationLabel, str, str | None]:
    if _MEMORY_ACCESSORY_PATTERN.search(text):
        return CalibrationLabel.CONFLICT, "样本是配件、服务或反向需求", "accessory_or_service"
    if not _MEMORY_PRODUCT_PATTERN.search(text):
        return CalibrationLabel.CONFLICT, "样本不是内存商品本体", "other_component"
    desired_form = _constraint_scalar(goal, "memory.form_factor")
    if desired_form == "SO-DIMM" and (_DESKTOP_MEMORY_PATTERN.search(text) or _SERVER_MEMORY_PATTERN.search(text)):
        return CalibrationLabel.CONFLICT, "样本明确是台式机或服务器内存", "desktop_or_server_memory"
    if desired_form == "DIMM" and _LAPTOP_MEMORY_PATTERN.search(text):
        return CalibrationLabel.CONFLICT, "样本明确是笔记本内存", "laptop_memory"
    desired_generation = _constraint_scalar(goal, "memory.generation")
    generations = {f"DDR{match}" for match in _GENERATION_PATTERN.findall(text)}
    if desired_generation is not None and generations and desired_generation not in generations:
        return CalibrationLabel.CONFLICT, "内存代际与硬条件冲突", "wrong_generation"
    desired_capacity = _constraint_scalar(goal, "memory.capacity_gb")
    capacities = {int(match) for match in _CAPACITY_PATTERN.findall(text)}
    if type(desired_capacity) is int and capacities and desired_capacity not in capacities:
        return CalibrationLabel.CONFLICT, "单条容量与硬条件冲突", "wrong_capacity"
    desired_speed = _constraint_for(goal, "memory.jedec_speed_mt_s")
    speeds = {int(match) for match in _SPEED_PATTERN.findall(text)}
    if desired_speed is not None and speeds and not any(_constraint_matches(desired_speed, speed) for speed in speeds):
        return CalibrationLabel.CONFLICT, "JEDEC 频率与硬条件冲突", "wrong_speed"
    desired_ecc = _constraint_scalar(goal, "memory.ecc")
    if desired_ecc is False and _ECC_PATTERN.search(text) and not _NON_ECC_PATTERN.search(text):
        return CalibrationLabel.CONFLICT, "样本明确为 ECC 内存", "ecc_memory"

    signals = 0
    if (desired_form == "SO-DIMM" and _LAPTOP_MEMORY_PATTERN.search(text)) or (
        desired_form == "DIMM" and _DESKTOP_MEMORY_PATTERN.search(text)
    ):
        signals += 1
    if desired_generation is not None and desired_generation in generations:
        signals += 1
    if type(desired_capacity) is int and desired_capacity in capacities:
        signals += 1
    if desired_speed is not None and any(_constraint_matches(desired_speed, speed) for speed in speeds):
        signals += 1
    if signals >= 3:
        return CalibrationLabel.STRONG_MATCH, "标题至少明确匹配三个目标规格", None
    return CalibrationLabel.UNCERTAIN, "商品本体相关，但标题规格证据不足", None


def _classify_simple_component(
    goal: PurchaseGoal,
    text: str,
    product_pattern: re.Pattern[str],
    category: str,
) -> tuple[CalibrationLabel, str, str | None]:
    if re.search(r"(?:盒子|空盒|维修|回收|求购|租赁)", text):
        return CalibrationLabel.CONFLICT, "样本是配件、服务或反向需求", "accessory_or_service"
    if product_pattern.search(text) is None:
        return CalibrationLabel.CONFLICT, "样本不是目标部件本体", "other_component"
    visible_constraints = sum(_constraint_text_visible(constraint, text) for constraint in goal.hard_constraints)
    if visible_constraints >= 2:
        return CalibrationLabel.STRONG_MATCH, f"样本明确匹配 {category} 的多个目标规格", None
    return CalibrationLabel.UNCERTAIN, f"样本是 {category} 本体，但缺少足够结构化规格", None


def _constraint_for(goal: PurchaseGoal, key: str) -> HardwareConstraint | None:
    return next((constraint for constraint in goal.hard_constraints if constraint.key == key), None)


def _constraint_scalar(goal: PurchaseGoal, key: str) -> ScalarValue | None:
    constraint = _constraint_for(goal, key)
    if constraint is None or isinstance(constraint.value, tuple):
        return None
    return constraint.value


def _constraint_matches(constraint: HardwareConstraint, value: ScalarValue) -> bool:
    target = constraint.value
    if constraint.operator is ConstraintOperator.EQUALS:
        return not isinstance(target, tuple) and value == target
    if constraint.operator is ConstraintOperator.IN:
        return isinstance(target, tuple) and value in target
    if constraint.operator is ConstraintOperator.NOT_IN:
        return isinstance(target, tuple) and value not in target
    if isinstance(target, tuple) or type(target) not in {int, float} or type(value) not in {int, float}:
        return False
    if constraint.operator is ConstraintOperator.GREATER_OR_EQUAL:
        return float(value) >= float(target)
    return float(value) <= float(target)


def _constraint_text_visible(constraint: HardwareConstraint, text: str) -> int:
    values = constraint.value if isinstance(constraint.value, tuple) else (constraint.value,)
    for value in values:
        if isinstance(value, bool):
            if value is False and _NON_ECC_PATTERN.search(text):
                return 1
            continue
        token = _normalize_text(str(value))
        if token and token in text:
            return 1
    return 0


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())
