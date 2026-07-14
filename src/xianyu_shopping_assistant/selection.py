from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from hashlib import sha256
from typing import Final, Literal, cast

from xianyu_shopping_assistant.details import POLICY_VERSION, Relevance
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.text_matching import (
    contains_unnegated_term,
    normalize_match_text,
    normalize_rich_title_text,
)

_PROFILE_VERSION: Final = 1
_MAX_PRICE_CENTS: Final = 100_000_000_000
_MAX_TERM_LENGTH: Final = 40
_MAX_EVIDENCE_LENGTH: Final = 160
_MAX_GIFT_CLAIMS: Final = 20
_CLAUSE_PATTERN: Final = re.compile(r"[^,，。；;！!？?\r\n]+")
_PURE_ADD_ON_CLAUSE_PATTERN: Final = re.compile(
    r"^(?:需|需要|可|可以)\s*(?:另加|加价|加钱|补差价|加|补)\s*"
    r"\d+(?:\.\d+)?\s*(?:元|块)?$"
)
_DEFECT_BOUNDARY_PATTERN: Final = re.compile(r"[,，。；;！!？?\r\n/|]+|(?<!不)(?:但是?|不过|然而|另外|同时)")
_DEFECT_SCOPE_WINDOW: Final = 24
_FORWARD_DEFECT_ASSIGNMENT_PATTERN: Final = re.compile(
    r"^(?:(?:这个|这里|该处|上述)?(?:指的是|说的是|是指)|(?:其实|实际)?是(?!否|不))"
)
_REFERENCE_TERMS: Final = ("它", "其", "上面", "表面", "这个", "该配件", "该附件")
_ITEM_BODY_TERMS: Final = (
    "本体",
    "商品本身",
    "机器本身",
    "设备本身",
    "平板本身",
    "机身",
    "边框",
    "屏幕",
    "背板",
    "后盖",
    "后壳",
    "外壳",
    "整机",
    "主机",
    "机器",
    "设备",
    "机子",
    "平板",
)
_CONTEXTUAL_ACCESSORY_TERMS: Final = (
    "保护壳",
    "平板壳",
    "键盘套",
    "皮套",
    "笔尖",
    "充电线",
    "数据线",
    "电源线",
    "钢化膜",
    "保护膜",
    "贴膜",
    "包装盒",
    "原盒",
    "盒子",
    "外包装",
    "包装",
    "包装箱",
    "包装袋",
    "赠品",
    "附件",
    "配件",
)
_AMBIGUOUS_ACCESSORY_TERMS: Final = (
    "键盘",
    "触控笔",
    "手写笔",
    "电容笔",
    "充电器",
    "充电头",
    "电源适配器",
    "适配器",
    "支架",
    "鼠标",
    "耳机",
)
_COMMON_ACCESSORY_TERMS: Final = (*_CONTEXTUAL_ACCESSORY_TERMS, *_AMBIGUOUS_ACCESSORY_TERMS)
_INTEGRATED_COMPONENT_CONTEXTS: Final = {
    "键盘": ("笔记本", "laptop", "notebook"),
}
_ACCESSORY_RELATION_PREFIX_PATTERN: Final = re.compile(
    r"(?:送|赠送|附赠|加送|另送|另带|随附|附带|自带|配套|搭配|配有|"
    r"外接|连接|带|含|包括|包含|不含|不带|不送|另售|另出|单卖|单出)$"
)
_ACCESSORY_RELATION_SUFFIX_PATTERN: Final = re.compile(
    r"^(?:随机器|随本体|一起送|赠送|附赠|另送|另带|另售|另出|单卖|单出|"
    r"加钱|加价|需另购|需要另购)"
)
_TRANSFER_BOUNDARY_PATTERN: Final = re.compile(r"(?:送|赠送|附赠|加送|另送|另带|不含|不带|不送|另售|另出|单卖|单出)")
_DIRECT_DEFECT_NEGATION_PATTERN: Final = re.compile(r"(?:并?不是|并非|不算|算不上|谈不上|不能算)$")
_DOUBLE_DEFECT_NEGATION_PATTERN: Final = re.compile(
    r"(?:并?不是|并非)(?:真的|完全|确实|绝对)?(?:并没有|没有|没|无|未)$"
)
_DEFECT_UNCERTAINTY_PATTERN: Final = re.compile(
    r"(?:不确定|不一定|未必|可能|也许|大概|不能保证|无法保证|不敢保证|没说|未说明)"
)
_DEFECT_NEGATOR_PATTERN: Final = re.compile(r"(?:并没有|没有|没|从未|未曾|未见|未发现|未检测到|无)")
_DEFECT_CHAIN_FILLER_PATTERN: Final = re.compile(
    r"(?:和|与|及|以及|还有|或|或者|并|且|、|任何|明显|轻微|严重|一点|一处|的|相关|可见|肉眼可见)*"
)
_NEAR_NEW_TERMS: Final = (
    "95 新",
    "九五新",
    "99 新",
    "九九新",
    "全新未拆",
    "仅拆未用",
    "未激活",
    "未使用",
    "近乎全新",
    "几乎全新",
    "准新",
    "无使用痕迹",
)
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
    (),
    ("data", "item", "main", "exContent"),
    ("item", "main", "exContent"),
    ("main", "exContent"),
    ("exContent",),
)
_MAX_LIST_TEXT_LENGTH: Final = 1000
_CREDIT_KEYS: Final = (
    "zhima_level",
    "seller_credit_level",
    "credit_level",
    "zhimaLevel",
    "sellerCreditLevel",
    "creditLevel",
    "levelName",
)


class SelectionPriority(IntEnum):
    """列表候选进入详情队列时的固定优先级，数值越小越优先。"""

    RELEVANT_IN_BUDGET = 0
    UNCERTAIN_IN_BUDGET = 1
    RELEVANT_INSUFFICIENT = 2
    OTHER_RETAINED = 3
    EXCLUDED = 100


class PublicCreditLevel(StrEnum):
    """只表示页面公开展示的文字信用等级，不承载数值分。"""

    VERY_GOOD = "极好"
    EXCELLENT = "优秀"
    GOOD = "良好"
    MEDIUM = "中等"
    AVERAGE = "一般"
    POOR = "较差"


class GiftDisposition(StrEnum):
    """详情文本对赠品归属的保守结论。"""

    INCLUDED = "included"
    ADD_ON = "add_on"
    SEPARATE = "separate"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ProductContext:
    """由当前研究请求派生的主商品上下文，不从商品文本猜测搜索主体。"""

    keywords: tuple[str, ...]
    normalized_keywords: tuple[str, ...]
    primary_entity_terms: tuple[str, ...]
    integrated_component_terms: tuple[str, ...]

    @classmethod
    def from_keywords(
        cls,
        original_keyword: str,
        alias_keyword: str | None = None,
    ) -> ProductContext:
        """从原始关键词及可选别名建立不可变主商品上下文。"""
        if type(original_keyword) is not str:
            raise TypeError("原始关键词必须是文本。")
        raw_keywords: list[str] = []
        for label, value in (("原始关键词", original_keyword), ("别名关键词", alias_keyword)):
            if value is None:
                continue
            if type(value) is not str:
                raise TypeError(f"{label}必须是文本或空值。")
            normalized_display = " ".join(unicodedata.normalize("NFKC", value).strip().split())
            if not normalized_display or not normalize_match_text(normalized_display):
                raise ValueError(f"{label}不能是空白或无效文本。")
            if len(normalized_display) > 120:
                raise ValueError(f"{label}不能超过 120 个字符。")
            if normalized_display not in raw_keywords:
                raw_keywords.append(normalized_display)

        normalized_keywords = tuple(normalize_match_text(keyword) for keyword in raw_keywords)
        primary_terms = {
            term
            for term in _COMMON_ACCESSORY_TERMS
            if any(normalize_match_text(term) in keyword for keyword in normalized_keywords)
        }
        integrated_terms = {
            term
            for term, context_terms in _INTEGRATED_COMPONENT_CONTEXTS.items()
            if any(
                normalize_match_text(context_term) in keyword
                for keyword in normalized_keywords
                for context_term in context_terms
            )
        }
        return cls(
            keywords=tuple(raw_keywords),
            normalized_keywords=normalized_keywords,
            primary_entity_terms=tuple(sorted(primary_terms, key=lambda value: (-len(value), value))),
            integrated_component_terms=tuple(sorted(integrated_terms, key=lambda value: (-len(value), value))),
        )

    @classmethod
    def unspecified(cls) -> ProductContext:
        """为旧调用方提供不猜测品类的保守空上下文。"""
        return cls((), (), (), ())

    def treats_as_item(self, term: str) -> bool:
        """判断实体是否由当前搜索主体明确提升为商品本体。"""
        normalized = normalize_match_text(term)
        contextual_terms = (*self.primary_entity_terms, *self.integrated_component_terms)
        return any(
            (candidate := normalize_match_text(context_term)) in normalized or normalized in candidate
            for context_term in contextual_terms
        )


@dataclass(frozen=True, slots=True)
class SelectionProfile:
    """经过规范化、可稳定计算身份的本地筛选条件。"""

    min_price_cents: int | None = None
    max_price_cents: int | None = None
    condition_terms: tuple[str, ...] = ()
    defect_terms: tuple[str, ...] = ()
    accepted_credit_levels: tuple[PublicCreditLevel, ...] = ()
    gift_terms: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_price(self.min_price_cents, "最低价格")
        _validate_price(self.max_price_cents, "最高价格")
        if (
            self.min_price_cents is not None
            and self.max_price_cents is not None
            and self.max_price_cents < self.min_price_cents
        ):
            raise ValueError("最高价格不能小于最低价格。")
        object.__setattr__(
            self,
            "condition_terms",
            _normalize_terms(self.condition_terms, "成色词", maximum_count=10),
        )
        object.__setattr__(
            self,
            "defect_terms",
            _normalize_terms(self.defect_terms, "瑕疵词", maximum_count=30),
        )
        object.__setattr__(
            self,
            "accepted_credit_levels",
            _normalize_credit_levels(self.accepted_credit_levels),
        )
        object.__setattr__(
            self,
            "gift_terms",
            _normalize_terms(self.gift_terms, "赠品词", maximum_count=20),
        )

    @classmethod
    def from_explicit(
        cls,
        *,
        min_price_cents: int | None = None,
        max_price_cents: int | None = None,
        condition_terms: Sequence[str] = (),
        defect_terms: Sequence[str] = (),
        accepted_credit_levels: Sequence[str | PublicCreditLevel] = (),
        gift_terms: Sequence[str] = (),
    ) -> SelectionProfile:
        """从调用方已明确拆分的条件创建档案，不解析自由文本需求。"""
        return cls(
            min_price_cents=min_price_cents,
            max_price_cents=max_price_cents,
            condition_terms=_text_sequence(condition_terms, "成色词"),
            defect_terms=_text_sequence(defect_terms, "瑕疵词"),
            accepted_credit_levels=_credit_sequence(accepted_credit_levels),
            gift_terms=_text_sequence(gift_terms, "赠品词"),
        )

    @property
    def canonical_json(self) -> str:
        """返回字段和集合顺序稳定的 UTF-8 JSON 文本。"""
        payload = {
            "version": _PROFILE_VERSION,
            "min_price_cents": self.min_price_cents,
            "max_price_cents": self.max_price_cents,
            "condition_terms": list(self.condition_terms),
            "defect_terms": list(self.defect_terms),
            "accepted_credit_levels": [level.value for level in self.accepted_credit_levels],
            "gift_terms": list(self.gift_terms),
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @property
    def canonical_hash(self) -> str:
        """返回规范 JSON 的小写 SHA-256。"""
        return sha256(self.canonical_json.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ListCandidateEvaluation:
    """列表候选的保留结论与可解释优先级。"""

    selected: bool
    priority: SelectionPriority
    reason: str
    evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ListCandidateDetailRank:
    """列表候选在同一详情优先层内的纯本地排序信号。"""

    price_band_configured: bool
    price_band_match: bool | None
    near_new_evidence: tuple[TextSignal, ...]
    included_gift_terms: tuple[str, ...]
    information_completeness: int

    @property
    def sort_key(self) -> tuple[int, int, int, int]:
        """返回数值越小越优先的稳定字典序键。"""
        price_rank = 0 if not self.price_band_configured or self.price_band_match is True else 1
        return (
            price_rank,
            0 if self.near_new_evidence else 1,
            -len(self.included_gift_terms),
            -self.information_completeness,
        )


@dataclass(frozen=True, slots=True)
class HardEligibility:
    """详情成功候选进入评分与补证据阶段前的统一硬资格结论。"""

    eligible: bool
    evidence_valid: bool
    reason: str
    evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TextSignal:
    """从公开文本中取得的有界、可复核信号。"""

    term: str
    evidence: str


@dataclass(frozen=True, slots=True)
class _DefectSignalGroups:
    """按商品本体、附件和归属不明拆分的瑕疵证据。"""

    item: tuple[TextSignal, ...]
    accessory: tuple[TextSignal, ...]
    uncertain: tuple[TextSignal, ...]


@dataclass(frozen=True, slots=True)
class _DefectUnit:
    """保留分隔符的单个瑕疵归属分析单元。"""

    text: str
    separator_after: str


@dataclass(frozen=True, slots=True)
class _EntityMention:
    """分析单元内一个有明确来源位置的实体。"""

    start: int
    end: int
    scope: Literal["item", "accessory", "uncertain"]
    term: str


@dataclass(frozen=True, slots=True)
class GiftClaim:
    """单条赠品归属主张及其公开文本证据。"""

    term: str
    disposition: GiftDisposition
    evidence: str


@dataclass(frozen=True, slots=True)
class DetailSignals:
    """详情文本与卖家公开指标形成的保守结构化信号。"""

    near_new_flags: tuple[TextSignal, ...]
    condition_flags: tuple[TextSignal, ...]
    defect_flags: tuple[TextSignal, ...]
    accessory_defect_flags: tuple[TextSignal, ...]
    uncertain_defect_flags: tuple[TextSignal, ...]
    credit_level: PublicCreditLevel | None
    credit_accepted: bool | None
    credit_evidence: str | None
    credit_conflict: bool
    gift_claims: tuple[GiftClaim, ...]


def evaluate_hard_eligibility(
    *,
    profile: SelectionProfile,
    profile_revision: int,
    relevance: str,
    detail_status: str,
    detail_selected: bool,
    availability_status: str,
    price_cents: int | None,
    selection_evidence: Mapping[str, object],
    detail_signals: Mapping[str, object],
) -> HardEligibility:
    """用当前档案和已缓存证据决定候选能否进入评分及短名单。"""
    profile = _require_profile(profile)
    if type(profile_revision) is not int or profile_revision < 1:
        raise ValueError("筛选档案修订号必须是正整数。")
    if type(relevance) is not str:
        return _invalid_hard_evidence("relevance_invalid")
    if relevance not in {Relevance.RELEVANT.value, Relevance.UNCERTAIN.value}:
        return HardEligibility(False, True, "relevance_ineligible", (f"relevance={relevance}",))
    if type(detail_status) is not str:
        return _invalid_hard_evidence("detail_status_invalid")
    if detail_status != "succeeded":
        return HardEligibility(False, True, "detail_not_succeeded", (f"detail_status={detail_status}",))
    if type(detail_selected) is not bool:
        return _invalid_hard_evidence("detail_selected_invalid")

    selection_error = _selection_evidence_error(
        selection_evidence,
        profile=profile,
        profile_revision=profile_revision,
        detail_selected=detail_selected,
    )
    if selection_error is not None:
        return _invalid_hard_evidence(selection_error)
    signals_error = _detail_signals_error(
        detail_signals,
        profile=profile,
        profile_revision=profile_revision,
    )
    if signals_error is not None:
        return _invalid_hard_evidence(signals_error)
    if not detail_selected:
        return HardEligibility(False, True, "detail_not_selected", ("detail_selected=false",))

    if type(availability_status) is not str or availability_status not in {"available", "unavailable", "unknown"}:
        return _invalid_hard_evidence("availability_status_invalid")
    if availability_status == "unavailable":
        return HardEligibility(False, True, "availability_unavailable", ("availability_status=unavailable",))

    if type(price_cents) is not int or price_cents < 0:
        return _invalid_hard_evidence("price_invalid")
    if profile.min_price_cents is not None and price_cents < profile.min_price_cents:
        return HardEligibility(
            False,
            True,
            "price_below_minimum",
            (f"price_cents={price_cents}", f"min_price_cents={profile.min_price_cents}"),
        )
    if profile.max_price_cents is not None and price_cents > profile.max_price_cents:
        return HardEligibility(
            False,
            True,
            "price_above_maximum",
            (f"price_cents={price_cents}", f"max_price_cents={profile.max_price_cents}"),
        )

    defect_flags = cast(Sequence[object], detail_signals["defect_flags"])
    if defect_flags:
        first = cast(Mapping[str, object], defect_flags[0])
        return HardEligibility(
            False,
            True,
            "item_defect",
            (f"defect_term={first['term']}", f"snippet={first['evidence']}"),
        )
    credit_accepted = detail_signals["credit_accepted"]
    if credit_accepted is False:
        return HardEligibility(False, True, "credit_not_accepted", ("credit_accepted=false",))

    retained_evidence = [f"price_cents={price_cents}"]
    if availability_status == "unknown":
        retained_evidence.append("availability_status=unknown")
    if credit_accepted is None:
        retained_evidence.append("credit_accepted=unknown")
    if detail_signals["credit_conflict"] is True:
        retained_evidence.append("credit_conflict=true")
    accessory_flags = cast(Sequence[object], detail_signals["accessory_defect_flags"])
    uncertain_flags = cast(Sequence[object], detail_signals["uncertain_defect_flags"])
    if accessory_flags:
        retained_evidence.append(f"accessory_defect_count={len(accessory_flags)}")
    if uncertain_flags:
        retained_evidence.append(f"uncertain_defect_count={len(uncertain_flags)}")
    return HardEligibility(True, True, "eligible", tuple(retained_evidence))


def evaluate_list_candidate(
    item: ParsedSearchItem,
    relevance: Relevance | str,
    profile: SelectionProfile,
    *,
    product_context: ProductContext | None = None,
) -> ListCandidateEvaluation:
    """仅凭列表中的明确冲突淘汰候选，并为保留项生成稳定优先级。"""
    item = _require_search_item(item)
    profile = _require_profile(profile)
    context = _require_product_context(product_context)
    parsed_relevance = _parse_relevance(relevance)
    _validate_optional_text(item.title, "列表标题")
    _validate_price(item.price_cents, "商品价格")

    if parsed_relevance is Relevance.EXCLUDED:
        return ListCandidateEvaluation(
            selected=False,
            priority=SelectionPriority.EXCLUDED,
            reason="relevance_excluded",
            evidence=("relevance=excluded",),
        )

    if (
        item.price_cents is not None
        and profile.min_price_cents is not None
        and item.price_cents < profile.min_price_cents
    ):
        return ListCandidateEvaluation(
            selected=False,
            priority=SelectionPriority.EXCLUDED,
            reason="price_below_minimum",
            evidence=(
                f"price_cents={item.price_cents}",
                f"min_price_cents={profile.min_price_cents}",
            ),
        )
    if (
        item.price_cents is not None
        and profile.max_price_cents is not None
        and item.price_cents > profile.max_price_cents
    ):
        return ListCandidateEvaluation(
            selected=False,
            priority=SelectionPriority.EXCLUDED,
            reason="price_above_maximum",
            evidence=(
                f"price_cents={item.price_cents}",
                f"max_price_cents={profile.max_price_cents}",
            ),
        )

    list_fields = _list_text_fields(item)
    defects = _collect_defect_signals(
        list_fields,
        profile.defect_terms,
        profile.gift_terms,
        product_context=context,
    )
    if defects.item:
        first = defects.item[0]
        return ListCandidateEvaluation(
            selected=False,
            priority=SelectionPriority.EXCLUDED,
            reason="explicit_defect",
            evidence=(f"defect_term={first.term}", f"snippet={first.evidence}"),
        )

    evidence = (
        f"relevance={parsed_relevance.value}",
        "price_cents=unknown" if item.price_cents is None else f"price_cents={item.price_cents}",
        *_retained_defect_evidence(defects),
    )
    if item.price_cents is not None and parsed_relevance is Relevance.RELEVANT:
        return ListCandidateEvaluation(
            selected=True,
            priority=SelectionPriority.RELEVANT_IN_BUDGET,
            reason="relevant_in_budget",
            evidence=evidence,
        )
    if item.price_cents is not None and parsed_relevance is Relevance.UNCERTAIN:
        return ListCandidateEvaluation(
            selected=True,
            priority=SelectionPriority.UNCERTAIN_IN_BUDGET,
            reason="uncertain_in_budget",
            evidence=evidence,
        )
    if parsed_relevance is Relevance.RELEVANT:
        return ListCandidateEvaluation(
            selected=True,
            priority=SelectionPriority.RELEVANT_INSUFFICIENT,
            reason="relevant_insufficient_evidence",
            evidence=evidence,
        )
    return ListCandidateEvaluation(
        selected=True,
        priority=SelectionPriority.OTHER_RETAINED,
        reason="retained_for_detail",
        evidence=evidence,
    )


def rank_list_candidate_for_detail(
    item: ParsedSearchItem,
    *,
    preferred_min_price_cents: int | None = None,
    preferred_max_price_cents: int | None = None,
    gift_terms: Sequence[str] = (),
) -> ListCandidateDetailRank:
    """从已缓存列表字段生成同层详情顺序，不改变候选是否入队。"""
    item = _require_search_item(item)
    _validate_price(preferred_min_price_cents, "偏好最低价格")
    _validate_price(preferred_max_price_cents, "偏好最高价格")
    if (
        preferred_min_price_cents is not None
        and preferred_max_price_cents is not None
        and preferred_max_price_cents < preferred_min_price_cents
    ):
        raise ValueError("偏好最高价格不能小于偏好最低价格。")
    _validate_optional_text(item.title, "列表标题")
    _validate_price(item.price_cents, "商品价格")
    _validate_price(item.original_price_cents, "商品原价")
    _validate_optional_text(item.region, "商品地区")
    _validate_optional_text(item.thumbnail_url, "商品缩略图")
    normalized_gift_terms = _normalize_terms(
        _text_sequence(gift_terms, "详情排序赠品词"),
        "详情排序赠品词",
        maximum_count=40,
    )

    price_band_configured = preferred_min_price_cents is not None or preferred_max_price_cents is not None
    price_band_match: bool | None = None
    if price_band_configured and item.price_cents is not None:
        price_band_match = (preferred_min_price_cents is None or item.price_cents >= preferred_min_price_cents) and (
            preferred_max_price_cents is None or item.price_cents <= preferred_max_price_cents
        )

    list_fields = _list_text_fields(item)
    near_new_evidence = _collect_text_signals(list_fields, _NEAR_NEW_TERMS)
    included_gift_terms = tuple(
        sorted(
            {
                claim.term
                for claim in _extract_gift_claims(list_fields, normalized_gift_terms)
                if claim.disposition is GiftDisposition.INCLUDED
            }
        )
    )
    normalized_title = normalize_match_text(item.title or "")
    has_extra_description = any(
        normalize_match_text(field) != normalized_title for field in list_fields if normalize_match_text(field)
    )
    information_completeness = sum(
        (
            bool(item.title and item.title.strip()),
            item.price_cents is not None,
            item.original_price_cents is not None,
            bool(item.region and item.region.strip()),
            bool(item.thumbnail_url and item.thumbnail_url.strip()),
            has_extra_description,
        )
    )
    return ListCandidateDetailRank(
        price_band_configured=price_band_configured,
        price_band_match=price_band_match,
        near_new_evidence=near_new_evidence,
        included_gift_terms=included_gift_terms,
        information_completeness=information_completeness,
    )


def extract_detail_signals(
    title: str | None,
    description: str | None,
    condition_text: str | None,
    detail_seller_metrics: Mapping[str, object] | None,
    profile: SelectionProfile,
    *,
    product_context: ProductContext | None = None,
) -> DetailSignals:
    """从详情公开证据提取成色、瑕疵、信用和赠品信号。"""
    _validate_optional_text(title, "详情标题")
    _validate_optional_text(description, "详情描述")
    _validate_optional_text(condition_text, "详情成色")
    metrics = _require_metrics(detail_seller_metrics)
    profile = _require_profile(profile)
    context = _require_product_context(product_context)

    fields = tuple(value for value in (title, condition_text, description) if value)
    credit_level, credit_accepted, credit_evidence, credit_conflict = _extract_credit(
        metrics,
        profile,
    )
    defects = _collect_defect_signals(
        fields,
        profile.defect_terms,
        profile.gift_terms,
        product_context=context,
    )
    return DetailSignals(
        near_new_flags=_collect_text_signals(fields, _NEAR_NEW_TERMS),
        condition_flags=_collect_text_signals(fields, profile.condition_terms),
        defect_flags=defects.item,
        accessory_defect_flags=defects.accessory,
        uncertain_defect_flags=defects.uncertain,
        credit_level=credit_level,
        credit_accepted=credit_accepted,
        credit_evidence=credit_evidence,
        credit_conflict=credit_conflict,
        gift_claims=_extract_gift_claims(fields, profile.gift_terms),
    )


def serialize_detail_signals(
    signals: DetailSignals,
    *,
    profile: SelectionProfile,
    profile_revision: int,
    profile_source: str,
    calculation_source: Literal["detail_capture", "local_profile_recompute"],
    computed_at: str,
) -> dict[str, object]:
    """将详情信号与筛选档案来源序列化为可审计快照。"""
    profile = _require_profile(profile)

    def text_flags(values: tuple[TextSignal, ...]) -> list[dict[str, str]]:
        return [{"term": value.term, "evidence": value.evidence} for value in values]

    return {
        "profile_hash": profile.canonical_hash,
        "profile_revision": profile_revision,
        "profile_source": profile_source,
        "calculation_source": calculation_source,
        "computed_at": computed_at,
        "near_new_flags": text_flags(signals.near_new_flags),
        "condition_flags": text_flags(signals.condition_flags),
        "defect_flags": text_flags(signals.defect_flags),
        "accessory_defect_flags": text_flags(signals.accessory_defect_flags),
        "uncertain_defect_flags": text_flags(signals.uncertain_defect_flags),
        "credit_level": None if signals.credit_level is None else signals.credit_level.value,
        "credit_accepted": signals.credit_accepted,
        "credit_evidence": signals.credit_evidence,
        "credit_conflict": signals.credit_conflict,
        "gift_claims": [
            {
                "term": claim.term,
                "disposition": claim.disposition.value,
                "evidence": claim.evidence,
            }
            for claim in signals.gift_claims
        ],
    }


def _require_search_item(value: object) -> ParsedSearchItem:
    if not isinstance(value, ParsedSearchItem):
        raise TypeError("列表候选必须是 ParsedSearchItem。")
    return value


def _require_profile(value: object) -> SelectionProfile:
    if not isinstance(value, SelectionProfile):
        raise TypeError("筛选条件必须是 SelectionProfile。")
    return value


def _invalid_hard_evidence(reason: str) -> HardEligibility:
    return HardEligibility(False, False, reason, (f"evidence_error={reason}",))


def _selection_evidence_error(
    evidence: object,
    *,
    profile: SelectionProfile,
    profile_revision: int,
    detail_selected: bool,
) -> str | None:
    if not isinstance(evidence, Mapping):
        return "selection_evidence_invalid"
    evidence = cast(Mapping[str, object], evidence)
    if evidence.get("profile_hash") != profile.canonical_hash:
        return "selection_profile_mismatch"
    stored_revision = evidence.get("profile_revision")
    if type(stored_revision) is not int or stored_revision != profile_revision:
        return "selection_profile_revision_mismatch"
    if evidence.get("classification_policy_version") != POLICY_VERSION:
        return "selection_policy_mismatch"
    stored_selected = evidence.get("selected")
    if type(stored_selected) is not bool or stored_selected is not detail_selected:
        return "selection_decision_mismatch"
    priority = evidence.get("priority")
    if type(priority) is not int or not 0 <= priority <= 1000:
        return "selection_priority_invalid"
    reason = evidence.get("reason")
    if type(reason) is not str or not reason or len(reason) > 80:
        return "selection_reason_invalid"
    if not _is_string_sequence(evidence.get("evidence")):
        return "selection_evidence_items_invalid"
    return None


def _detail_signals_error(
    signals: object,
    *,
    profile: SelectionProfile,
    profile_revision: int,
) -> str | None:
    if not isinstance(signals, Mapping):
        return "detail_signals_invalid"
    signals = cast(Mapping[str, object], signals)
    if signals.get("profile_hash") != profile.canonical_hash:
        return "detail_signals_profile_mismatch"
    stored_revision = signals.get("profile_revision")
    if type(stored_revision) is not int or stored_revision != profile_revision:
        return "detail_signals_revision_mismatch"
    for key in ("defect_flags", "accessory_defect_flags", "uncertain_defect_flags"):
        if not _is_text_signal_sequence(signals.get(key)):
            return f"{key}_invalid"
    if "credit_accepted" not in signals or signals["credit_accepted"] not in {True, False, None}:
        return "credit_accepted_invalid"
    if type(signals.get("credit_conflict")) is not bool:
        return "credit_conflict_invalid"
    if signals["credit_conflict"] is True and signals["credit_accepted"] is not None:
        return "credit_conflict_inconsistent"
    return None


def _is_string_sequence(value: object) -> bool:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return False
    values = cast(Sequence[object], value)
    return all(type(item) is str and bool(item) and len(item) <= 240 for item in values)


def _is_text_signal_sequence(value: object) -> bool:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return False
    for item in cast(Sequence[object], value):
        if not isinstance(item, Mapping):
            return False
        mapping = cast(Mapping[object, object], item)
        term = mapping.get("term")
        evidence = mapping.get("evidence")
        if type(term) is not str or not term or len(term) > _MAX_TERM_LENGTH:
            return False
        if type(evidence) is not str or not evidence or len(evidence) > _MAX_EVIDENCE_LENGTH:
            return False
    return True


def _require_product_context(value: object) -> ProductContext:
    if value is None:
        return ProductContext.unspecified()
    if not isinstance(value, ProductContext):
        raise TypeError("主商品上下文必须是 ProductContext 或空值。")
    return value


def _require_metrics(value: object) -> Mapping[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError("卖家公开指标必须是映射或空值。")
    metrics: dict[str, object] = {}
    for key, metric_value in cast(Mapping[object, object], value).items():
        if type(key) is not str:
            raise TypeError("卖家公开指标只能使用文本字段名。")
        metrics[key] = metric_value
    return metrics


def _validate_price(value: int | None, label: str) -> None:
    if value is None:
        return
    if type(value) is not int:
        raise TypeError(f"{label}必须是整数分或空值。")
    if value < 0:
        raise ValueError(f"{label}不能为负数。")
    if value > _MAX_PRICE_CENTS:
        raise ValueError(f"{label}超过支持的安全上限。")


def _normalize_terms(values: object, label: str, *, maximum_count: int) -> tuple[str, ...]:
    if not isinstance(values, tuple):
        raise TypeError(f"{label}必须使用不可变元组。")
    raw_values = cast(tuple[object, ...], values)
    if len(raw_values) > maximum_count:
        raise ValueError(f"{label}最多允许 {maximum_count} 项。")
    normalized: set[str] = set()
    for value in raw_values:
        if type(value) is not str:
            raise TypeError(f"{label}只能包含文本。")
        term = " ".join(unicodedata.normalize("NFKC", value).strip().casefold().split())
        if not term or not normalize_match_text(term):
            raise ValueError(f"{label}不能包含空白或无效词项。")
        if len(term) > _MAX_TERM_LENGTH:
            raise ValueError(f"{label}单项不能超过 {_MAX_TERM_LENGTH} 个字符。")
        normalized.add(term)
    return tuple(sorted(normalized))


def _normalize_credit_levels(values: object) -> tuple[PublicCreditLevel, ...]:
    if not isinstance(values, tuple):
        raise TypeError("可接受信用等级必须使用不可变元组。")
    raw_values = cast(tuple[object, ...], values)
    if len(raw_values) > len(PublicCreditLevel):
        raise ValueError("可接受信用等级数量超过公开等级集合。")
    levels: set[PublicCreditLevel] = set()
    for value in raw_values:
        if not isinstance(value, PublicCreditLevel):
            raise TypeError("可接受信用等级必须是已识别的公开文字等级。")
        levels.add(value)
    return tuple(sorted(levels, key=lambda level: level.value))


def _text_sequence(values: object, label: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Sequence):
        raise TypeError(f"{label}必须是文本序列。")
    result: list[str] = []
    for value in cast(Sequence[object], values):
        if type(value) is not str:
            raise TypeError(f"{label}只能包含文本。")
        result.append(value)
    return tuple(result)


def _credit_sequence(values: object) -> tuple[PublicCreditLevel, ...]:
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Sequence):
        raise TypeError("可接受信用等级必须是文字等级序列。")
    levels: list[PublicCreditLevel] = []
    for value in cast(Sequence[object], values):
        if isinstance(value, PublicCreditLevel):
            levels.append(value)
            continue
        if type(value) is not str:
            raise TypeError("可接受信用等级只能包含公开文字等级。")
        level = _parse_public_credit_level(value)
        if level is None:
            raise ValueError("可接受信用等级包含未识别的公开文字等级。")
        levels.append(level)
    return tuple(levels)


def _parse_public_credit_level(value: str) -> PublicCreditLevel | None:
    normalized = unicodedata.normalize("NFKC", value).strip()
    compact = "".join(normalized.split())
    match = re.fullmatch(
        r"(?:(?:芝麻|卖家)?信用(?:等级)?[:：]?)?(极好|优秀|良好|中等|一般|较差)(?:信用)?",
        compact,
    )
    if match is None:
        return None
    return PublicCreditLevel(match.group(1))


def _parse_relevance(value: Relevance | str) -> Relevance:
    if isinstance(value, Relevance):
        return value
    if type(value) is not str:
        raise TypeError("相关性必须是固定文字枚举。")
    try:
        return Relevance(value)
    except ValueError:
        raise ValueError("相关性不是支持的固定值。") from None


def _validate_optional_text(value: str | None, label: str) -> None:
    if value is not None and type(value) is not str:
        raise TypeError(f"{label}必须是文本或空值。")


def _list_text_fields(item: ParsedSearchItem) -> tuple[str, ...]:
    fields: list[str] = []
    if item.title:
        fields.append(item.title)
    for container in _list_text_containers(item.list_snapshot):
        for key in _LIST_TEXT_KEYS:
            value = container.get(key)
            if type(value) is str:
                _append_list_text(fields, value)
        for key in _RICH_LIST_TEXT_KEYS:
            value = normalize_rich_title_text(
                container.get(key),
                maximum_length=_MAX_LIST_TEXT_LENGTH,
            )
            if value is not None:
                _append_list_text(fields, value)
    return tuple(fields)


def _list_text_containers(snapshot: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    containers: list[Mapping[str, object]] = []
    for path in _LIST_TEXT_CONTAINER_PATHS:
        current: object = snapshot
        for key in path:
            if not isinstance(current, Mapping):
                current = None
                break
            current = cast(Mapping[object, object], current).get(key)
        if isinstance(current, Mapping):
            container = cast(Mapping[str, object], current)
            if all(container is not existing for existing in containers):
                containers.append(container)
    return tuple(containers)


def _append_list_text(fields: list[str], value: str) -> None:
    normalized = " ".join(unicodedata.normalize("NFKC", value).strip().split())[:_MAX_LIST_TEXT_LENGTH]
    if normalized and normalized not in fields:
        fields.append(normalized)


def _collect_defect_signals(
    fields: Sequence[str],
    terms: Sequence[str],
    profile_accessory_terms: Sequence[str],
    *,
    product_context: ProductContext,
) -> _DefectSignalGroups:
    accessory_terms = tuple(
        sorted(
            {*_COMMON_ACCESSORY_TERMS, *profile_accessory_terms},
            key=lambda value: (-len(normalize_match_text(value)), value),
        )
    )
    grouped: dict[str, list[TextSignal]] = {
        "item": [],
        "accessory": [],
        "uncertain": [],
    }
    seen: dict[str, set[str]] = {scope: set() for scope in grouped}
    for field in fields:
        normalized_field = unicodedata.normalize("NFKC", field)
        units = _defect_units(normalized_field)
        related_accessories = _related_accessory_terms(
            normalized_field,
            accessory_terms,
            product_context,
        )
        previous_scope: Literal["item", "accessory", "uncertain"] | None = None
        units_since_scope = 0
        for index, unit in enumerate(units):
            mentions = _entity_mentions(
                unit.text,
                accessory_terms,
                related_accessories,
                product_context,
            )
            next_unit = units[index + 1] if index + 1 < len(units) else None
            forward_scope = _forward_defect_scope(
                next_unit,
                accessory_terms=accessory_terms,
                related_accessories=related_accessories,
                product_context=product_context,
            )
            for term, start, end in _defect_occurrences(unit.text, terms):
                presence = _defect_presence(
                    unit,
                    start=start,
                    end=end,
                    terms=terms,
                    next_unit=next_unit,
                )
                if presence == "negated":
                    continue
                signal_scope = (
                    "uncertain"
                    if presence == "uncertain"
                    else _defect_occurrence_scope(
                        unit.text,
                        start=start,
                        end=end,
                        mentions=mentions,
                        previous_scope=previous_scope,
                        forward_scope=forward_scope,
                    )
                )
                if term in seen[signal_scope]:
                    continue
                evidence_text = unit.text
                if presence == "positive" and not mentions and forward_scope is not None and next_unit is not None:
                    evidence_text = f"{unit.text}{unit.separator_after or '，'}{next_unit.text}"
                grouped[signal_scope].append(
                    TextSignal(term=term, evidence=_bounded_occurrence_snippet(evidence_text, start, end))
                )
                seen[signal_scope].add(term)
            current_scope = _unit_entity_scope(mentions)
            if current_scope is not None:
                previous_scope = current_scope
                units_since_scope = 0
            elif previous_scope is not None:
                units_since_scope += 1
                if units_since_scope > 1:
                    previous_scope = None
    return _DefectSignalGroups(
        item=tuple(grouped["item"]),
        accessory=tuple(grouped["accessory"]),
        uncertain=tuple(grouped["uncertain"]),
    )


def _defect_units(field: str) -> tuple[_DefectUnit, ...]:
    units: list[_DefectUnit] = []
    cursor = 0
    pending_separator = ""
    for boundary in _DEFECT_BOUNDARY_PATTERN.finditer(field):
        content = " ".join(field[cursor : boundary.start()].strip().split())
        separator = boundary.group()
        if content:
            units.append(_DefectUnit(text=content, separator_after=separator))
            pending_separator = ""
        elif units:
            previous = units[-1]
            units[-1] = _DefectUnit(
                text=previous.text,
                separator_after=previous.separator_after + separator,
            )
        else:
            pending_separator += separator
        cursor = boundary.end()
    tail = " ".join(field[cursor:].strip().split())
    if tail:
        units.append(_DefectUnit(text=tail, separator_after=""))
    elif pending_separator and units:
        previous = units[-1]
        units[-1] = _DefectUnit(
            text=previous.text,
            separator_after=previous.separator_after + pending_separator,
        )
    return tuple(units)


def _related_accessory_terms(
    field: str,
    accessory_terms: Sequence[str],
    product_context: ProductContext,
) -> frozenset[str]:
    related: set[str] = set()
    for term in accessory_terms:
        if product_context.treats_as_item(term):
            continue
        for start, end in _normalized_occurrences(field, term):
            if _has_accessory_relationship(field, start=start, end=end):
                related.add(normalize_match_text(term))
                break
    return frozenset(related)


def _has_accessory_relationship(value: str, *, start: int, end: int) -> bool:
    prefix = normalize_match_text(value[max(0, start - 16) : start])
    suffix = normalize_match_text(value[end : min(len(value), end + 16)])
    return (
        _ACCESSORY_RELATION_PREFIX_PATTERN.search(prefix) is not None
        or _ACCESSORY_RELATION_SUFFIX_PATTERN.search(suffix) is not None
    )


def _entity_mentions(
    unit: str,
    accessory_terms: Sequence[str],
    related_accessories: frozenset[str],
    product_context: ProductContext,
) -> tuple[_EntityMention, ...]:
    candidates: list[_EntityMention] = []
    for keyword in product_context.normalized_keywords:
        for start, end in _normalized_occurrences(unit, keyword):
            candidates.append(_EntityMention(start=start, end=end, scope="item", term=keyword))
    for term in _ITEM_BODY_TERMS:
        for start, end in _normalized_occurrences(unit, term):
            candidates.append(_EntityMention(start=start, end=end, scope="item", term=term))
    for term in accessory_terms:
        scope = _accessory_entity_scope(
            term,
            related_accessories=related_accessories,
            product_context=product_context,
        )
        for start, end in _normalized_occurrences(unit, term):
            candidates.append(_EntityMention(start=start, end=end, scope=scope, term=term))

    selected: list[_EntityMention] = []
    for candidate in sorted(
        candidates,
        key=lambda mention: (-(mention.end - mention.start), mention.start, mention.scope),
    ):
        if any(candidate.start < existing.end and existing.start < candidate.end for existing in selected):
            continue
        selected.append(candidate)
    return tuple(sorted(selected, key=lambda mention: (mention.start, mention.end)))


def _accessory_entity_scope(
    term: str,
    *,
    related_accessories: frozenset[str],
    product_context: ProductContext,
) -> Literal["item", "accessory", "uncertain"]:
    if product_context.treats_as_item(term):
        return "item"
    normalized = normalize_match_text(term)
    if normalized in related_accessories:
        return "accessory"
    if any(normalized == normalize_match_text(candidate) for candidate in _CONTEXTUAL_ACCESSORY_TERMS):
        return "accessory"
    return "uncertain"


def _defect_occurrences(unit: str, terms: Sequence[str]) -> tuple[tuple[str, int, int], ...]:
    occurrences = [(term, start, end) for term in terms for start, end in _normalized_occurrences(unit, term)]
    return tuple(sorted(occurrences, key=lambda value: (value[1], -(value[2] - value[1]), value[0])))


def _normalized_occurrences(value: str, term: str) -> tuple[tuple[int, int], ...]:
    normalized_term = normalize_match_text(term)
    if not normalized_term:
        return ()
    characters: list[str] = []
    source_indexes: list[int] = []
    for index, character in enumerate(value.casefold()):
        for normalized_character in unicodedata.normalize("NFKC", character):
            if normalized_character.isalnum():
                characters.append(normalized_character)
                source_indexes.append(index)
    compact = "".join(characters)
    occurrences: list[tuple[int, int]] = []
    search_from = 0
    while (start := compact.find(normalized_term, search_from)) >= 0:
        end = start + len(normalized_term)
        occurrences.append((source_indexes[start], source_indexes[end - 1] + 1))
        search_from = end
    return tuple(occurrences)


def _defect_presence(
    unit: _DefectUnit,
    *,
    start: int,
    end: int,
    terms: Sequence[str],
    next_unit: _DefectUnit | None,
) -> Literal["positive", "negated", "uncertain"]:
    prefix = normalize_match_text(unit.text[:start])
    suffix = normalize_match_text(unit.text[end:])
    question = (
        "?" in unit.separator_after
        or "？" in unit.separator_after
        or any(marker in prefix[-12:] for marker in ("是否", "有无", "有没有"))
        or suffix.startswith(("吗", "么", "嘛"))
    )
    if question:
        answer = "" if next_unit is None else normalize_match_text(next_unit.text)
        if answer.startswith(("没有", "没", "不是", "并非", "无", "不存在")):
            return "negated"
        if answer.startswith(("有", "是", "确实", "存在")):
            return "positive"
        return "uncertain"

    recent_prefix = prefix[-32:]
    if _DEFECT_UNCERTAINTY_PATTERN.search(recent_prefix) is not None:
        return "uncertain"
    if _DOUBLE_DEFECT_NEGATION_PATTERN.search(recent_prefix) is not None:
        return "positive"
    if _DIRECT_DEFECT_NEGATION_PATTERN.search(recent_prefix) is not None:
        return "negated"
    negators = tuple(_DEFECT_NEGATOR_PATTERN.finditer(prefix))
    if negators:
        tail = prefix[negators[-1].end() :]
        for term in sorted(terms, key=lambda value: -len(normalize_match_text(value))):
            tail = tail.replace(normalize_match_text(term), "")
        if _DEFECT_CHAIN_FILLER_PATTERN.fullmatch(tail) is not None:
            return "negated"
    return "positive"


def _defect_occurrence_scope(
    unit: str,
    *,
    start: int,
    end: int,
    mentions: Sequence[_EntityMention],
    previous_scope: Literal["item", "accessory", "uncertain"] | None,
    forward_scope: Literal["item", "accessory", "uncertain"] | None,
) -> Literal["item", "accessory", "uncertain"]:
    nearby: list[tuple[int, _EntityMention]] = []
    for mention in mentions:
        if mention.end <= start:
            distance = start - mention.end
            between = unit[mention.end : start]
        elif mention.start >= end:
            distance = mention.start - end
            between = unit[end : mention.start]
            if _TRANSFER_BOUNDARY_PATTERN.search(normalize_match_text(between)) is not None:
                continue
        else:
            distance = 0
            between = ""
        if distance <= _DEFECT_SCOPE_WINDOW:
            nearby.append((distance, mention))

    scopes = {mention.scope for _distance, mention in nearby}
    normalized_unit = normalize_match_text(unit)
    coordinated = (
        "item" in scopes
        and "accessory" in scopes
        and any(conjunction in normalized_unit for conjunction in ("和", "与", "及", "跟"))
        and any(marker in normalized_unit for marker in ("都", "均", "各自"))
    )
    if coordinated:
        return "uncertain"
    if nearby:
        minimum = min(distance for distance, _mention in nearby)
        nearest_scopes = {mention.scope for distance, mention in nearby if distance <= minimum + 1}
        if len(nearest_scopes) == 1:
            return cast(Literal["item", "accessory", "uncertain"], next(iter(nearest_scopes)))
        return "uncertain"

    if not mentions and forward_scope is not None:
        return forward_scope
    prefix = normalize_match_text(unit[:start])
    if previous_scope is not None and any(normalize_match_text(term) in prefix[-12:] for term in _REFERENCE_TERMS):
        return previous_scope
    if not mentions and previous_scope is None:
        # 详情首句未点名附件时，明确瑕疵默认描述当前商品本体；附件或上文实体仍保持保守归属。
        return "item"
    return "uncertain"


def _forward_defect_scope(
    next_unit: _DefectUnit | None,
    *,
    accessory_terms: Sequence[str],
    related_accessories: frozenset[str],
    product_context: ProductContext,
) -> Literal["item", "accessory", "uncertain"] | None:
    if next_unit is None or "?" in next_unit.separator_after or "？" in next_unit.separator_after:
        return None
    if _FORWARD_DEFECT_ASSIGNMENT_PATTERN.search(normalize_match_text(next_unit.text)) is None:
        return None
    mentions = _entity_mentions(
        next_unit.text,
        accessory_terms,
        related_accessories,
        product_context,
    )
    return _unit_entity_scope(mentions)


def _unit_entity_scope(
    mentions: Sequence[_EntityMention],
) -> Literal["item", "accessory", "uncertain"] | None:
    scopes = {mention.scope for mention in mentions}
    if not scopes:
        return None
    if len(scopes) == 1:
        return cast(Literal["item", "accessory", "uncertain"], next(iter(scopes)))
    return "uncertain"


def _bounded_occurrence_snippet(value: str, start: int, end: int) -> str:
    if len(value) <= _MAX_EVIDENCE_LENGTH:
        return value
    content_budget = _MAX_EVIDENCE_LENGTH - 6
    left_budget = max(0, (content_budget - (end - start)) // 2)
    snippet_start = max(0, start - left_budget)
    snippet_end = min(len(value), snippet_start + content_budget)
    snippet_start = max(0, snippet_end - content_budget)
    prefix = "..." if snippet_start > 0 else ""
    suffix = "..." if snippet_end < len(value) else ""
    return (prefix + value[snippet_start:snippet_end] + suffix)[:_MAX_EVIDENCE_LENGTH]


def _retained_defect_evidence(groups: _DefectSignalGroups) -> tuple[str, ...]:
    evidence: list[str] = []
    for label, signals in (
        ("accessory_defect", groups.accessory),
        ("uncertain_defect", groups.uncertain),
    ):
        for signal in signals:
            evidence.append(f"{label}={signal.term}:{signal.evidence}"[:200])
            if len(evidence) >= 6:
                return tuple(evidence)
    return tuple(evidence)


def _collect_text_signals(fields: Sequence[str], terms: Sequence[str]) -> tuple[TextSignal, ...]:
    signals: list[TextSignal] = []
    for term in terms:
        for field in fields:
            evidence = _find_explicit_evidence(field, term)
            if evidence is not None:
                signals.append(TextSignal(term=term, evidence=evidence))
                break
    return tuple(signals)


def _find_explicit_evidence(field: str, term: str) -> str | None:
    for match in _CLAUSE_PATTERN.finditer(field):
        clause = " ".join(unicodedata.normalize("NFKC", match.group()).strip().split())
        if clause and contains_unnegated_term(clause, term):
            return _bounded_snippet(clause, term)
    return None


def _bounded_snippet(value: str, term: str) -> str:
    if len(value) <= _MAX_EVIDENCE_LENGTH:
        return value
    span = _normalized_term_span(value, term)
    if span is None:
        return value[: _MAX_EVIDENCE_LENGTH - 3] + "..."
    term_start, term_end = span
    content_budget = _MAX_EVIDENCE_LENGTH - 6
    left_budget = max(0, (content_budget - (term_end - term_start)) // 2)
    start = max(0, term_start - left_budget)
    end = min(len(value), start + content_budget)
    start = max(0, end - content_budget)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(value) else ""
    return (prefix + value[start:end] + suffix)[:_MAX_EVIDENCE_LENGTH]


def _normalized_term_span(value: str, term: str) -> tuple[int, int] | None:
    compact_value: list[str] = []
    source_indexes: list[int] = []
    for index, character in enumerate(value.casefold()):
        normalized = unicodedata.normalize("NFKC", character)
        for normalized_character in normalized:
            if normalized_character.isalnum():
                compact_value.append(normalized_character)
                source_indexes.append(index)
    compact_term = normalize_match_text(term)
    start = "".join(compact_value).find(compact_term)
    if start < 0:
        return None
    end = start + len(compact_term) - 1
    return source_indexes[start], source_indexes[end] + 1


def _extract_credit(
    metrics: Mapping[str, object] | None,
    profile: SelectionProfile,
) -> tuple[PublicCreditLevel | None, bool | None, str | None, bool]:
    if metrics is None:
        return None, None, None, False
    recognized: list[tuple[str, PublicCreditLevel, str]] = []
    for key in _CREDIT_KEYS:
        value = metrics.get(key)
        if type(value) is not str:
            continue
        level = _parse_public_credit_level(value)
        if level is not None:
            recognized.append((key, level, value))
    unique_levels = {entry[1] for entry in recognized}
    if len(unique_levels) > 1:
        evidence = "; ".join(f"{key}={value}" for key, _level, value in recognized)
        return None, None, evidence[:_MAX_EVIDENCE_LENGTH], True
    if not recognized:
        return None, None, None, False
    key, level, value = recognized[0]
    accepted = None if not profile.accepted_credit_levels else level in profile.accepted_credit_levels
    return level, accepted, f"{key}={value}"[:_MAX_EVIDENCE_LENGTH], False


def _extract_gift_claims(fields: Sequence[str], gift_terms: Sequence[str]) -> tuple[GiftClaim, ...]:
    claims: list[GiftClaim] = []
    seen: set[tuple[str, GiftDisposition, str]] = set()
    for field in fields:
        clauses = tuple(
            clause
            for match in _CLAUSE_PATTERN.finditer(field)
            if (clause := " ".join(unicodedata.normalize("NFKC", match.group()).strip().split()))
        )
        for index, clause in enumerate(clauses):
            next_clause = clauses[index + 1] if index + 1 < len(clauses) else None
            carries_add_on = next_clause is not None and _PURE_ADD_ON_CLAUSE_PATTERN.fullmatch(next_clause) is not None
            for term in gift_terms:
                if normalize_match_text(term) not in normalize_match_text(clause):
                    continue
                disposition = _gift_disposition(clause, term)
                if carries_add_on and disposition is not GiftDisposition.SEPARATE:
                    disposition = GiftDisposition.ADD_ON
                if disposition is None:
                    continue
                evidence_text = f"{clause}，{next_clause}" if carries_add_on else clause
                evidence = _bounded_snippet(evidence_text, term)
                identity = (term, disposition, evidence)
                if identity in seen:
                    continue
                seen.add(identity)
                claims.append(GiftClaim(term=term, disposition=disposition, evidence=evidence))
                if len(claims) >= _MAX_GIFT_CLAIMS:
                    return tuple(claims)
    return tuple(claims)


def _gift_disposition(clause: str, term: str) -> GiftDisposition | None:
    escaped = re.escape(term)
    negator = r"(?:并非|不是|不会|不能|没有|未|没|不)"
    transfer = r"(?:赠送|附赠|附带|包括|送|赠|带|含)"
    bundle = r"(?:一起送|一起出|一并出|全套出|打包出|随机器|随本体|包含在内|都在|齐全)"
    separate_patterns = (
        rf"{negator}\s*{transfer}.{{0,8}}{escaped}",
        rf"{escaped}.{{0,12}}{negator}\s*{bundle}",
        rf"(?:不含|不带|不送|没有附赠|无附赠).{{0,8}}{escaped}",
        rf"{escaped}.{{0,12}}(?:另售|另出|单卖|单出|需另购|需要另购|不包含|不附赠|不送)",
        rf"(?:另售|另出|单卖|单出).{{0,8}}{escaped}",
    )
    add_on_patterns = (
        rf"{escaped}.{{0,12}}(?:另加|加|补)\s*\d+(?:\.\d+)?\s*(?:元|块)?",
        rf"{escaped}.{{0,12}}(?:需|需要|可|可以)?(?:另加|加价|加钱|补差价|加|补)\s*\d+(?:\.\d+)?\s*(?:元|块)?",
        rf"{escaped}.{{0,12}}(?:需|需要|可|可以)(?:另加|加价|加钱|补差价)",
        rf"(?:另加|加|补)\s*\d+(?:\.\d+)?\s*(?:元|块)?.{{0,12}}(?:带|含|送)?.{{0,8}}{escaped}",
        rf"(?:加钱|加价|补差价|需加价).{{0,12}}(?:带|含|送)?.{{0,8}}{escaped}",
    )
    uncertain_patterns = (
        rf"(?:可能|也许|不确定|看情况|视情况).{{0,10}}(?:送|赠|带|含)?.{{0,8}}{escaped}",
        rf"{escaped}.{{0,12}}(?:可能赠送|可能送|可谈|另议|看情况|不确定)",
        rf"(?:可|可以).{{0,4}}(?:送|带).{{0,8}}{escaped}",
    )
    included_patterns = (
        rf"(?:送|赠|赠送|附赠|附带|带|含|包括).{{0,8}}{escaped}",
        rf"{escaped}.{{0,12}}(?:一起送|一起出|一并出|全套出|打包出|随机器|随本体|包含在内|都在|齐全)",
    )
    for patterns, disposition in (
        (separate_patterns, GiftDisposition.SEPARATE),
        (add_on_patterns, GiftDisposition.ADD_ON),
        (uncertain_patterns, GiftDisposition.UNCERTAIN),
        (included_patterns, GiftDisposition.INCLUDED),
    ):
        if any(re.search(pattern, clause, flags=re.IGNORECASE) is not None for pattern in patterns):
            return disposition
    return None
