from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, DecimalException
from enum import StrEnum
from typing import Final, cast
from urllib.parse import urlsplit

from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.text_matching import contains_exclusion_evidence, contains_unnegated_term

POLICY_VERSION: Final = "2026-07-11"
_MAX_PRICE_CENTS: Final = 1_000_000_000_00
_MAX_IMAGE_URL_LENGTH: Final = 4096
_TEXT_LIMITS: Final = {
    "title": 1000,
    "description": 20_000,
    "condition": 500,
    "published_at": 200,
    "seller_display_name": 200,
}
_ALLOWED_IMAGE_HOSTS: Final = frozenset(
    {
        "gw.alicdn.com",
        "img.alicdn.com",
        "g-search1.alicdn.com",
    }
)
_TARGET_MODEL_PATTERN = re.compile(
    r"小米\s*(?:平板\s*)?(?P<model>\d{1,2}\s*(?:s\s*)?(?:pro|max|ultra)?)",
    re.IGNORECASE,
)
_PRICE_VALUE_PATTERN = re.compile(r"^\d+(?:\.\d+)?$")
_ACCESSORY_NOUNS: Final = (
    "键盘",
    "保护壳",
    "保护套",
    "钢化膜",
    "贴膜",
    "触控笔",
    "充电器",
    "支架",
    "屏幕总成",
    "主板",
    "电池",
    "拆机件",
)
_ACCESSORY_NOUN_PATTERN: Final = "(?:" + "|".join(_ACCESSORY_NOUNS) + ")"
_ACCESSORY_ONLY_PATTERNS: Final = (
    re.compile(rf"(?:仅售|只卖|单出)\s*(?:原装|全新)?\s*{_ACCESSORY_NOUN_PATTERN}"),
    re.compile(rf"不含(?:平板|主机|本体).{{0,12}}{_ACCESSORY_NOUN_PATTERN}"),
    re.compile(rf"(?:适用于?|兼容|专用).{{0,24}}{_ACCESSORY_NOUN_PATTERN}"),
)
_MAIN_UNIT_PATTERN = re.compile(r"(?:平板本体|整机|主机|机器本体|自用平板|只卖本体)")
_BUNDLED_ACCESSORY_PATTERN = re.compile(rf"(?:送|带|含|附赠).{{0,12}}{_ACCESSORY_NOUN_PATTERN}")
_WANTED_PATTERNS: Final = (
    re.compile(r"求购"),
    re.compile(r"高价收(?:购)?"),
    re.compile(r"(?:想收|蹲|收)一台"),
)
_SELLING_PATTERN = re.compile(r"(?:现出售|本人出售|转让|出一台|现出|自用出|个人出|出售一台|出售小米)")
_WANTED_NEGATION_PATTERN = re.compile(r"(?:不是|并非|非)求购|谢绝回收")
_REPAIR_SERVICE_PATTERNS: Final = (
    re.compile(r"(?:专业)?维修服务"),
    re.compile(r"专业维修"),
    re.compile(r"(?:换屏|换主板|刷机|扩容)服务"),
)
_REPAIR_NEGATION_PATTERN = re.compile(r"(?:无拆无修|无维修|未维修|不需要维修)")
_RENTAL_PATTERNS: Final = (
    re.compile(r"(?:出租|租赁|日租|月租|租机服务)"),
    re.compile(r"按天租"),
)
_RENTAL_NEGATION_PATTERN = re.compile(r"(?:不租|非租赁|拒绝租赁|只卖不租)")
_BUNDLED_GENERIC_ACCESSORY_PATTERN = re.compile(
    r"(?:(?:送|带|含|附|附带|搭配)(?:全套|全部|原装)?配件|"
    r"(?:全套|全部|原装)配件(?:齐全|完整|全|都在|都有)?|配件(?:齐全|完整|全|都在|都有))"
    r"|配件(?:(?:和|及|与|、)(?:原盒|包装|购机凭证|购买凭证|发票|说明书)){1,3}(?:齐全|完整|全|都在|都有)"
)
_ACCESSORY_SEPARATE_SALE_PATTERN = re.compile(r"(?:(?:另|仅|只)?(?:单出|单卖|只卖|仅售)|专拍).{0,8}配件|配件.{0,8}专拍")
_USER_EXCLUSION_CLAUSE_PATTERN = re.compile(r"[,，。；;！!？?\r\n]+|(?:但是|不过|然而|但)")


class DetailParseError(ValueError):
    """表示详情证据无法安全归属或解析。"""


class Relevance(StrEnum):
    """列表项的保守相关性结论。"""

    RELEVANT = "relevant"
    UNCERTAIN = "uncertain"
    EXCLUDED = "excluded"


class DetailSource(StrEnum):
    """详情字段的采集来源。"""

    NETWORK_RESPONSE = "network_response"
    DOM_FALLBACK = "dom_fallback"


@dataclass(frozen=True, slots=True)
class ClassificationDecision:
    """列表阶段可解释且可持久化的分类结果。"""

    relevance: Relevance
    exclusion_reason: str | None = None
    evidence: tuple[str, ...] = ()
    policy_version: str = POLICY_VERSION


@dataclass(frozen=True, slots=True)
class DetailSeller:
    """详情响应中最小化的卖家公开证据。"""

    seller_id: str | None
    display_name: str | None
    public_metrics: dict[str, object]


@dataclass(frozen=True, slots=True)
class ParsedItemDetail:
    """从页面自然响应或结构化 DOM 快照解析的商品详情。"""

    source: DetailSource
    item_id: str
    title: str | None
    price_cents: int | None
    original_price_cents: int | None
    description: str | None
    condition_text: str | None
    published_at: str | None
    interaction_metrics: dict[str, int]
    image_urls: tuple[str, ...]
    seller: DetailSeller | None
    is_partial: bool
    issues: tuple[str, ...]


def classify_search_item(
    item: ParsedSearchItem,
    *,
    target_model: str,
    exclude_terms: tuple[str, ...] = (),
) -> ClassificationDecision:
    """仅凭列表证据保守分类，含糊项始终保留到详情阶段。"""
    normalized_target = _normalize_text(target_model)
    if not normalized_target:
        raise ValueError("目标型号不能为空。")
    if item.title is None or not item.title.strip():
        return ClassificationDecision(Relevance.UNCERTAIN)

    title = unicodedata.normalize("NFKC", item.title).casefold()
    compact_title = _normalize_text(title)
    for term in exclude_terms:
        normalized_term = _normalize_text(term)
        if (
            normalized_term
            and normalized_term in compact_title
            and _has_unnegated_user_exclusion(title, normalized_term)
        ):
            return ClassificationDecision(
                Relevance.EXCLUDED,
                "user_exclude_term",
                (term,),
            )

    wanted_evidence = _first_unnegated_pattern_match(title, _WANTED_PATTERNS, _WANTED_NEGATION_PATTERN)
    if wanted_evidence is not None and _SELLING_PATTERN.search(title) is None:
        return ClassificationDecision(
            Relevance.EXCLUDED,
            "wanted",
            (wanted_evidence,),
        )

    repair_evidence = _first_unnegated_pattern_match(title, _REPAIR_SERVICE_PATTERNS, _REPAIR_NEGATION_PATTERN)
    if repair_evidence is not None:
        return ClassificationDecision(
            Relevance.EXCLUDED,
            "repair_service",
            (repair_evidence,),
        )

    rental_evidence = _first_unnegated_pattern_match(title, _RENTAL_PATTERNS, _RENTAL_NEGATION_PATTERN)
    if rental_evidence is not None and _SELLING_PATTERN.search(title) is None:
        return ClassificationDecision(
            Relevance.EXCLUDED,
            "rental",
            (rental_evidence,),
        )

    accessory_evidence = _accessory_only_evidence(title, target_model)
    if accessory_evidence is not None:
        return ClassificationDecision(
            Relevance.EXCLUDED,
            "accessory",
            (accessory_evidence,),
        )

    target_present = _contains_target_model(title, target_model, normalized_target)
    conflicting_model = _has_explicit_conflicting_model(title, target_model)
    if target_present and conflicting_model:
        return ClassificationDecision(Relevance.UNCERTAIN, evidence=(target_model,))
    if target_present:
        return ClassificationDecision(Relevance.RELEVANT, evidence=(target_model,))
    if conflicting_model:
        return ClassificationDecision(Relevance.EXCLUDED, "wrong_model")
    return ClassificationDecision(Relevance.UNCERTAIN)


def classify_item_detail_exclusion(
    detail: ParsedItemDetail,
    *,
    target_model: str,
    exclude_terms: tuple[str, ...] = (),
) -> ClassificationDecision | None:
    """用详情公开文本补做硬排除；未形成明确证据时保留原列表分类。"""
    fields = tuple(
        value
        for value in (detail.title, detail.condition_text, detail.description)
        if value is not None and value.strip()
    )
    for term in exclude_terms:
        normalized_term = _normalize_text(term)
        if normalized_term and any(_has_unnegated_user_exclusion(field, normalized_term) for field in fields):
            return ClassificationDecision(
                Relevance.EXCLUDED,
                "detail_user_exclude_term",
                (term,),
            )

    if detail.title is None or not detail.title.strip():
        return None
    title_decision = classify_search_item(
        ParsedSearchItem(
            item_id=detail.item_id,
            title=detail.title,
            price_cents=detail.price_cents,
            original_price_cents=detail.original_price_cents,
            region=None,
            thumbnail_url=None,
            raw_position=1,
            first_position=1,
            list_snapshot={"item_id": detail.item_id, "title": detail.title},
        ),
        target_model=target_model,
    )
    return title_decision if title_decision.relevance is Relevance.EXCLUDED else None


def parse_item_detail(
    network_payload: object | None,
    dom_payload: object | None,
    *,
    expected_item_id: str,
) -> ParsedItemDetail:
    """优先解析页面自身详情响应，仅在结构不可用时读取受控 DOM 快照。"""
    expected_id = _required_identifier(expected_item_id, "预期商品 ID")
    network_item, network_seller, upstream_shape = _network_detail_nodes(network_payload)
    if network_item is not None:
        network_id = _optional_identifier(network_item.get("itemId"))
        if network_id is not None:
            _assert_identity(network_id, expected_id)
            if _has_network_detail_evidence(network_item, upstream_shape=upstream_shape):
                return _parse_detail_mapping(
                    network_item,
                    network_seller,
                    source=DetailSource.NETWORK_RESPONSE,
                    upstream_shape=upstream_shape,
                    inherited_issues=(),
                )

    fallback_issues = (
        "network_payload_unavailable_dom_fallback"
        if network_payload is None
        else "network_payload_invalid_dom_fallback"
    )
    dom = _as_mapping(dom_payload)
    if dom is None:
        raise DetailParseError("详情响应缺少可验证的商品 ID，且没有可用的 DOM 降级证据。")
    dom_id = _optional_identifier(dom.get("item_id"))
    if dom_id is None:
        raise DetailParseError("DOM 详情缺少可验证的商品 ID。")
    _assert_identity(dom_id, expected_id)
    return _parse_detail_mapping(
        dom,
        _as_mapping(dom.get("seller")),
        source=DetailSource.DOM_FALLBACK,
        upstream_shape=False,
        inherited_issues=(fallback_issues,),
    )


def _parse_detail_mapping(
    item: Mapping[str, object],
    seller: Mapping[str, object] | None,
    *,
    source: DetailSource,
    upstream_shape: bool,
    inherited_issues: tuple[str, ...],
) -> ParsedItemDetail:
    issues = list(inherited_issues)
    identifier_key = "itemId" if source is DetailSource.NETWORK_RESPONSE else "item_id"
    item_id = _required_identifier(item.get(identifier_key), "商品 ID")
    title = _parse_text(item, ("title",), "title", issues)
    description = _parse_text(
        item,
        ("desc", "description") if upstream_shape else ("description",),
        "description",
        issues,
    )
    price_cents = (
        _parse_network_price(item, issues)
        if source is DetailSource.NETWORK_RESPONSE
        else _parse_dom_price(item, "price_cents", issues)
    )
    original_price_cents = (
        _parse_yuan_field(item, ("originalPrice",), "original_price", issues)
        if source is DetailSource.NETWORK_RESPONSE
        else _parse_dom_price(item, "original_price_cents", issues)
    )
    condition_text = (
        _parse_upstream_condition(item, issues)
        if upstream_shape
        else _parse_text(
            item,
            ("condition",) if source is DetailSource.NETWORK_RESPONSE else ("condition_text",),
            "condition",
            issues,
        )
    )
    published_at = _parse_text(
        item,
        ("publishedAt",) if source is DetailSource.NETWORK_RESPONSE else ("published_at",),
        "published_at",
        issues,
    )
    dom_shape = source is DetailSource.DOM_FALLBACK
    interaction_metrics = _parse_interactions(
        item,
        upstream_shape=upstream_shape,
        dom_shape=dom_shape,
        issues=issues,
    )
    image_urls = _parse_images(
        item,
        upstream_shape=upstream_shape,
        dom_shape=dom_shape,
        issues=issues,
    )
    parsed_seller = _parse_seller(
        seller,
        upstream_shape=upstream_shape,
        dom_shape=dom_shape,
        issues=issues,
    )
    deduplicated_issues = _deduplicate(issues)
    return ParsedItemDetail(
        source=source,
        item_id=item_id,
        title=title,
        price_cents=price_cents,
        original_price_cents=original_price_cents,
        description=description,
        condition_text=condition_text,
        published_at=published_at,
        interaction_metrics=interaction_metrics,
        image_urls=image_urls,
        seller=parsed_seller,
        is_partial=bool(deduplicated_issues),
        issues=deduplicated_issues,
    )


def _network_detail_nodes(
    payload: object | None,
) -> tuple[Mapping[str, object] | None, Mapping[str, object] | None, bool]:
    root = _as_mapping(payload)
    data = None if root is None else _as_mapping(root.get("data"))
    if data is None:
        return None, None, False
    upstream_item = _as_mapping(data.get("itemDO"))
    if upstream_item is not None:
        return upstream_item, _as_mapping(data.get("sellerDO")), True
    normalized_item = _as_mapping(data.get("item"))
    if normalized_item is not None:
        return normalized_item, _as_mapping(normalized_item.get("seller")), False
    return None, None, False


def _parse_network_price(item: Mapping[str, object], issues: list[str]) -> int | None:
    if "price" in item:
        return _parse_yuan_field(item, ("price",), "price", issues)
    return _parse_yuan_field(item, ("soldPrice", "defaultPrice"), "price", issues)


def _parse_yuan_field(
    mapping: Mapping[str, object],
    keys: tuple[str, ...],
    issue_name: str,
    issues: list[str],
) -> int | None:
    present = False
    for key in keys:
        if key not in mapping:
            continue
        present = True
        value = mapping[key]
        if value is None or value == "":
            continue
        parsed = _yuan_to_cents(value)
        if parsed is not None:
            return parsed
        issues.append(f"{issue_name}_invalid")
        return None
    if not present or all(mapping.get(key) in (None, "") for key in keys):
        issues.append(f"{issue_name}_missing")
    return None


def _parse_dom_price(mapping: Mapping[str, object], key: str, issues: list[str]) -> int | None:
    if key not in mapping or mapping[key] is None:
        issues.append(f"{key}_missing")
        return None
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > _MAX_PRICE_CENTS:
        issues.append(f"{key}_invalid")
        return None
    return value


def _yuan_to_cents(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    serialized = str(value).strip()
    if len(serialized) > 32 or _PRICE_VALUE_PATTERN.fullmatch(serialized) is None:
        return None
    try:
        amount = Decimal(serialized)
        if not amount.is_finite() or amount < 0 or amount > Decimal(_MAX_PRICE_CENTS) / 100:
            return None
        cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (DecimalException, ValueError, OverflowError):
        return None
    return cents


def _parse_text(
    mapping: Mapping[str, object],
    keys: tuple[str, ...],
    issue_name: str,
    issues: list[str],
) -> str | None:
    invalid_type = False
    for key in keys:
        if key not in mapping:
            continue
        value = mapping[key]
        if isinstance(value, str) and value.strip():
            maximum = _TEXT_LIMITS[issue_name]
            if len(value) > maximum:
                issues.append(f"{issue_name}_truncated")
                return value[:maximum]
            return value
        if value is not None and not isinstance(value, str):
            invalid_type = True
    issues.append(f"{issue_name}_{'invalid' if invalid_type else 'missing'}")
    return None


def _parse_upstream_condition(item: Mapping[str, object], issues: list[str]) -> str | None:
    labels = item.get("itemLabelExtList")
    if not isinstance(labels, Sequence) or isinstance(labels, (str, bytes, bytearray)):
        issues.append("condition_missing" if labels is None else "condition_invalid")
        return None
    for raw_label in cast(Sequence[object], labels):
        label = _as_mapping(raw_label)
        if label is None or label.get("propertyText") != "成色":
            continue
        value = label.get("text")
        if isinstance(value, str) and value.strip():
            if len(value) > _TEXT_LIMITS["condition"]:
                issues.append("condition_truncated")
                return value[: _TEXT_LIMITS["condition"]]
            return value
        issues.append("condition_invalid")
        return None
    issues.append("condition_missing")
    return None


def _parse_interactions(
    item: Mapping[str, object],
    *,
    upstream_shape: bool,
    dom_shape: bool,
    issues: list[str],
) -> dict[str, int]:
    if upstream_shape:
        source = item
        fields = {
            "browseCnt": "view_count",
            "wantCnt": "want_count",
            "collectCnt": "collect_count",
        }
        accept_numeric_strings = True
    else:
        source = _as_mapping(item.get("interaction_metrics" if dom_shape else "interactionMetrics"))
        fields = (
            {
                "view_count": "view_count",
                "want_count": "want_count",
                "collect_count": "collect_count",
            }
            if dom_shape
            else {
                "viewCount": "view_count",
                "wantCount": "want_count",
                "collectCount": "collect_count",
            }
        )
        accept_numeric_strings = False
        if source is None:
            issues.append("interaction_metrics_missing")
            return {}

    result: dict[str, int] = {}
    found = False
    for source_key, target_key in fields.items():
        if source_key not in source:
            continue
        found = True
        parsed = _nonnegative_integer(source[source_key], accept_numeric_strings=accept_numeric_strings)
        if parsed is None:
            issues.append(f"interaction_{target_key}_invalid")
            continue
        result[target_key] = parsed
    if not found:
        issues.append("interaction_metrics_missing")
    return result


def _parse_images(
    item: Mapping[str, object],
    *,
    upstream_shape: bool,
    dom_shape: bool,
    issues: list[str],
) -> tuple[str, ...]:
    image_key = "imageInfos" if upstream_shape else "image_urls" if dom_shape else "imageUrls"
    raw_images = item.get(image_key)
    if not isinstance(raw_images, Sequence) or isinstance(raw_images, (str, bytes, bytearray)):
        issues.append("image_urls_missing" if raw_images is None else "image_urls_invalid")
        return ()
    images: list[str] = []
    seen: set[str] = set()
    for raw_image in cast(Sequence[object], raw_images):
        candidate: object = raw_image
        if upstream_shape:
            image_mapping = _as_mapping(raw_image)
            candidate = None if image_mapping is None else image_mapping.get("url")
        if not isinstance(candidate, str) or not _is_allowed_image_url(candidate):
            issues.append("image_url_invalid")
            continue
        if candidate not in seen:
            seen.add(candidate)
            images.append(candidate)
    if not images:
        issues.append("image_urls_empty")
    return tuple(images)


def _parse_seller(
    seller: Mapping[str, object] | None,
    *,
    upstream_shape: bool,
    dom_shape: bool,
    issues: list[str],
) -> DetailSeller | None:
    if seller is None:
        issues.append("seller_missing")
        return None
    seller_id = _optional_identifier(seller.get("seller_id" if dom_shape else "sellerId"))
    if seller_id is None:
        issues.append("seller_id_missing_or_invalid")
    display_name = _parse_seller_name(
        seller,
        upstream_shape=upstream_shape,
        dom_shape=dom_shape,
        issues=issues,
    )
    metrics = (
        _parse_upstream_seller_metrics(seller, issues)
        if upstream_shape
        else _parse_normalized_seller_metrics(seller, dom_shape=dom_shape, issues=issues)
    )
    return DetailSeller(seller_id=seller_id, display_name=display_name, public_metrics=metrics)


def _parse_seller_name(
    seller: Mapping[str, object],
    *,
    upstream_shape: bool,
    dom_shape: bool,
    issues: list[str],
) -> str | None:
    keys = ("nick", "uniqueName") if upstream_shape else ("display_name",) if dom_shape else ("displayName",)
    return _parse_text(seller, keys, "seller_display_name", issues)


def _parse_normalized_seller_metrics(
    seller: Mapping[str, object],
    *,
    dom_shape: bool,
    issues: list[str],
) -> dict[str, object]:
    metrics = _as_mapping(seller.get("public_metrics" if dom_shape else "publicMetrics"))
    if metrics is None:
        issues.append("seller_public_metrics_missing")
        return {}
    result: dict[str, object] = {}
    text_fields = {"credit_level" if dom_shape else "creditLevel": "credit_level"}
    boolean_fields = {"verified": "verified"}
    count_fields = {
        "sold_count" if dom_shape else "soldCount": "sold_count",
        "follower_count" if dom_shape else "followerCount": "follower_count",
    }
    for source_key, target_key in text_fields.items():
        if source_key not in metrics:
            continue
        value = metrics[source_key]
        if isinstance(value, str) and value.strip():
            result[target_key] = value
        else:
            issues.append(f"seller_metric_{target_key}_invalid")
    for source_key, target_key in boolean_fields.items():
        if source_key not in metrics:
            continue
        value = metrics[source_key]
        if isinstance(value, bool):
            result[target_key] = value
        else:
            issues.append(f"seller_metric_{target_key}_invalid")
    for source_key, target_key in count_fields.items():
        if source_key not in metrics:
            continue
        value = _nonnegative_integer(metrics[source_key], accept_numeric_strings=False)
        if value is not None:
            result[target_key] = value
        else:
            issues.append(f"seller_metric_{target_key}_invalid")
    return result


def _parse_upstream_seller_metrics(
    seller: Mapping[str, object],
    issues: list[str],
) -> dict[str, object]:
    result: dict[str, object] = {}
    scalar_fields = {
        "publishCity": "publish_city",
        "city": "publish_city",
        "xianyuSummary": "xianyu_summary",
        "replyRatio24h": "reply_ratio_24h",
        "replyInterval": "reply_interval",
        "userRegDay": "user_reg_day",
    }
    for source_key, target_key in scalar_fields.items():
        if source_key not in seller or target_key in result:
            continue
        value = seller[source_key]
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            issues.append(f"seller_metric_{target_key}_invalid")
            continue
        if isinstance(value, str) and not value.strip() or isinstance(value, int) and value < 0:
            issues.append(f"seller_metric_{target_key}_invalid")
            continue
        result[target_key] = value
    zhima = _as_mapping(seller.get("zhimaLevelInfo"))
    if zhima is not None and "levelName" in zhima:
        level = zhima["levelName"]
        if isinstance(level, str) and level.strip():
            result["zhima_level"] = level
        else:
            issues.append("seller_metric_zhima_level_invalid")
    return result


def _nonnegative_integer(value: object, *, accept_numeric_strings: bool) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if accept_numeric_strings and isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _is_allowed_image_url(value: str) -> bool:
    if not value or len(value) > _MAX_IMAGE_URL_LENGTH:
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return (
        parsed.scheme.lower() in {"http", "https"}
        and parsed.hostname is not None
        and parsed.hostname.lower() in _ALLOWED_IMAGE_HOSTS
        and parsed.username is None
        and parsed.password is None
    )


def _as_mapping(value: object | None) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    raw_mapping = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in raw_mapping):
        return None
    return cast(Mapping[str, object], raw_mapping)


def _required_identifier(value: object, field_name: str) -> str:
    identifier = _optional_identifier(value)
    if identifier is None:
        raise DetailParseError(f"{field_name}不能为空或使用无效类型。")
    return identifier


def _optional_identifier(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value >= 0 else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _assert_identity(actual_item_id: str, expected_item_id: str) -> None:
    if actual_item_id != expected_item_id:
        raise DetailParseError(f"商品 ID 与搜索结果不一致：期望 {expected_item_id!r}，实际 {actual_item_id!r}。")


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _first_pattern_match(text: str, patterns: tuple[re.Pattern[str], ...]) -> str | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match is not None:
            return match.group(0)
    return None


def _first_unnegated_pattern_match(
    text: str,
    patterns: tuple[re.Pattern[str], ...],
    negation_pattern: re.Pattern[str],
) -> str | None:
    negated_spans = tuple(match.span() for match in negation_pattern.finditer(text))
    for pattern in patterns:
        for match in pattern.finditer(text):
            if not any(_spans_overlap(match.span(), negated_span) for negated_span in negated_spans):
                return match.group(0)
    return None


def _spans_overlap(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return left[0] < right[1] and right[0] < left[1]


def _category_exclusion_is_negated(title: str, normalized_term: str) -> bool:
    """避免宽泛类别词覆盖已经明确表达的整机销售或否定语境。"""
    if normalized_term == "配件":
        return bool(
            _MAIN_UNIT_PATTERN.search(title)
            or _BUNDLED_ACCESSORY_PATTERN.search(title)
            or _BUNDLED_GENERIC_ACCESSORY_PATTERN.search(title)
        )
    if normalized_term == "维修":
        return bool(
            _REPAIR_NEGATION_PATTERN.search(title)
            and _first_unnegated_pattern_match(title, _REPAIR_SERVICE_PATTERNS, _REPAIR_NEGATION_PATTERN) is None
        )
    if normalized_term == "求购":
        return bool(
            _WANTED_NEGATION_PATTERN.search(title)
            and _first_unnegated_pattern_match(title, _WANTED_PATTERNS, _WANTED_NEGATION_PATTERN) is None
        )
    if normalized_term in {"租赁", "出租", "租"}:
        return bool(
            _RENTAL_NEGATION_PATTERN.search(title)
            and _first_unnegated_pattern_match(title, _RENTAL_PATTERNS, _RENTAL_NEGATION_PATTERN) is None
        )
    return False


def _category_has_positive_evidence(clause: str, normalized_term: str) -> bool:
    if normalized_term == "维修":
        return _first_unnegated_pattern_match(clause, _REPAIR_SERVICE_PATTERNS, _REPAIR_NEGATION_PATTERN) is not None
    if normalized_term == "求购":
        return _first_unnegated_pattern_match(clause, _WANTED_PATTERNS, _WANTED_NEGATION_PATTERN) is not None
    if normalized_term in {"租赁", "出租", "租"}:
        return _first_unnegated_pattern_match(clause, _RENTAL_PATTERNS, _RENTAL_NEGATION_PATTERN) is not None
    return False


def _has_unnegated_user_exclusion(title: str, normalized_term: str) -> bool:
    """只有至少一个未被明确否定的用户排除词命中时才排除。"""
    if normalized_term not in {"配件", "维修", "求购", "租赁", "出租", "租"}:
        return contains_exclusion_evidence(title, normalized_term)
    main_unit_with_accessories = normalized_term == "配件" and _MAIN_UNIT_PATTERN.search(title) is not None
    for clause in _USER_EXCLUSION_CLAUSE_PATTERN.split(title):
        if _category_has_positive_evidence(clause, normalized_term):
            return True
        if normalized_term not in _normalize_text(clause):
            continue
        if contains_unnegated_term(clause, normalized_term):
            if main_unit_with_accessories and _ACCESSORY_SEPARATE_SALE_PATTERN.search(clause) is None:
                continue
            if not _category_exclusion_is_negated(clause, normalized_term):
                return True
        elif contains_exclusion_evidence(clause, normalized_term):
            return True
    return False


def _accessory_only_evidence(title: str, target_model: str) -> str | None:
    main_unit_sale = _MAIN_UNIT_PATTERN.search(title) is not None and (
        _SELLING_PATTERN.search(title) is not None
        or _BUNDLED_ACCESSORY_PATTERN.search(title) is not None
        or "只卖本体" in title
    )
    if main_unit_sale and re.search(r"不含(?:平板|主机|本体)", title) is None:
        return None
    explicit_evidence = _first_pattern_match(title, _ACCESSORY_ONLY_PATTERNS)
    if explicit_evidence is not None:
        return explicit_evidence
    target_token = _target_model_token(target_model)
    if target_token is None:
        return None
    compact_title = _normalize_text(title)
    for accessory in _ACCESSORY_NOUNS:
        normalized_accessory = _normalize_text(accessory)
        for prefix in (target_token, f"{target_token}原装"):
            evidence = f"{prefix}{normalized_accessory}"
            if evidence in compact_title:
                return evidence
    return None


def _contains_target_model(title: str, target_model: str, normalized_target: str) -> bool:
    compact_title = _normalize_text(title)
    if normalized_target in compact_title:
        return True
    target_token = _target_model_token(target_model)
    if target_token is None:
        return False
    return re.search(rf"(?<!\d){re.escape(target_token)}", compact_title) is not None


def _target_model_token(target_model: str) -> str | None:
    target_match = _TARGET_MODEL_PATTERN.search(unicodedata.normalize("NFKC", target_model).casefold())
    if target_match is None:
        return None
    token = _normalize_text(target_match.group("model"))
    return token if token and any(character.isalpha() for character in token) else None


def _has_explicit_conflicting_model(title: str, target_model: str) -> bool:
    target_token = _target_model_token(target_model)
    if target_token is None:
        return False
    for match in _TARGET_MODEL_PATTERN.finditer(title):
        candidate = _normalize_text(match.group("model"))
        if candidate != target_token and any(character.isalpha() for character in candidate):
            return True
    return False


def _has_network_detail_evidence(item: Mapping[str, object], *, upstream_shape: bool) -> bool:
    keys = (
        (
            "title",
            "desc",
            "soldPrice",
            "defaultPrice",
            "originalPrice",
            "wantCnt",
            "collectCnt",
            "browseCnt",
            "itemLabelExtList",
            "imageInfos",
        )
        if upstream_shape
        else (
            "title",
            "price",
            "originalPrice",
            "description",
            "condition",
            "publishedAt",
            "interactionMetrics",
            "imageUrls",
        )
    )
    return any(item.get(key) not in (None, "", (), [], {}) for key in keys)


def _deduplicate(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))
