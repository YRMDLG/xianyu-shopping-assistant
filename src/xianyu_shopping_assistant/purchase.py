from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from itertools import combinations
from math import isfinite
from types import MappingProxyType
from typing import Final, cast

type ScalarValue = str | int | float | bool
type ConstraintValue = ScalarValue | tuple[ScalarValue, ...]

_PROFILE_ID_PATTERN: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_TEXT_LENGTH: Final = 160
_MAX_ATTRIBUTES: Final = 40
_MAX_CONSTRAINTS: Final = 40
_MAX_PREFERENCES: Final = 30
_MAX_BUDGET_CENTS: Final = 100_000_000_000
_MAX_OFFER_TEXT_LENGTH: Final = 10_000
_PER_UNIT_PRICE_PATTERN: Final = re.compile(r"(?:单条|单根|一条|每条|每根)(?:的)?(?:标价|价格|价)|标价(?:为|是)?单条")
_SINGLE_UNIT_PATTERN: Final = re.compile(r"(?:单条|单根|一条)(?:出|出售|价格|价)?")
_VARIANT_PRICE_PATTERN: Final = re.compile(
    r"(?:多规格|规格可选|起步价|最低规格|最低价|标价非实价|页面价.*?起|价格.*?起)"
)
_RANDOM_FULFILLMENT_PATTERN: Final = re.compile(r"(?:随机发货|随机发|不挑(?:颗粒|型号|料号)|(?:颗粒|型号|料号)随机)")
_FREE_SHIPPING_PATTERN: Final = re.compile(r"(?:包邮|运费[：:]?\s*0(?:\.0+)?\s*元?|邮费[：:]?\s*0(?:\.0+)?\s*元?)")
_COLLECT_SHIPPING_PATTERN: Final = re.compile(r"(?:到付|运费另计|邮费另计|不含运费|不包邮)")
_SHIPPING_PRICE_PATTERN: Final = re.compile(r"(?:运费|邮费)[：:]?\s*[￥¥]?\s*(\d+(?:\.\d{1,2})?)\s*元?")
_ADD_ON_PRICE_PATTERN: Final = re.compile(r"(?:加价|补差(?:价)?|另加)[：:]?\s*[￥¥]?\s*(\d+(?:\.\d{1,2})?)\s*元?")
_BUNDLE_CAPACITY_FIRST_PATTERN: Final = re.compile(
    r"\b(?:4|8|16|32|64)\s*(?:g|gb)\s*[x×*]\s*([2-8])\b",
    re.IGNORECASE,
)
_BUNDLE_QUANTITY_FIRST_PATTERN: Final = re.compile(
    r"\b([2-8])\s*[x×*]\s*(?:4|8|16|32|64)\s*(?:g|gb)\b",
    re.IGNORECASE,
)
_BUNDLE_WORD_PATTERN: Final = re.compile(r"([2-8两三四五六七八双])\s*(?:条|根)(?:装|套装|一套|一起|打包)")
_AVAILABLE_QUANTITY_PATTERN: Final = re.compile(
    r"(?:库存|现有|还有|有|可拍|数量)[：:]?\s*([2-8两三四五六七八])\s*(?:条|根|件)?"
)
_CHINESE_QUANTITIES: Final = {"两": 2, "双": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8}
_MAX_GENERATED_OPTIONS: Final = 2_000
_DEFAULT_RANK_PREMIUM_CENTS: Final = 2_000


class ComponentType(StrEnum):
    """首版支持的硬件部件类型。"""

    MEMORY = "memory"
    STORAGE = "storage"
    NETWORK_CARD = "network_card"


class AttributeKind(StrEnum):
    """属性注册表允许的值类型。"""

    TEXT = "text"
    INTEGER = "integer"
    DECIMAL = "decimal"
    BOOLEAN = "boolean"


class ConstraintOperator(StrEnum):
    """购买硬条件支持的保守比较运算。"""

    EQUALS = "equals"
    IN = "in"
    NOT_IN = "not_in"
    GREATER_OR_EQUAL = "greater_or_equal"
    LESS_OR_EQUAL = "less_or_equal"


class PreferenceStrength(StrEnum):
    """偏好权重等级；不能覆盖硬条件失败。"""

    STRONG = "strong"
    NORMAL = "normal"
    WEAK = "weak"

    @property
    def weight(self) -> int:
        """返回稳定的本地排序权重。"""
        return {
            PreferenceStrength.STRONG: 30,
            PreferenceStrength.NORMAL: 20,
            PreferenceStrength.WEAK: 10,
        }[self]


class PurchaseOptionKind(StrEnum):
    """一个完整购买方案允许采用的商品组合方式。"""

    EXPLICIT_BUNDLE = "explicit_bundle"
    SAME_LISTING_QUANTITY = "same_listing_quantity"
    SAME_SELLER_MULTIPLE = "same_seller_multiple"
    CROSS_SELLER_MATCH = "cross_seller_match"


class OfferKind(StrEnum):
    """商品页面标价与所含数量的保守口径。"""

    EXPLICIT_BUNDLE = "explicit_bundle"
    SINGLE_UNIT = "single_unit"
    MULTI_QUANTITY = "multi_quantity"
    VARIANT_STARTING_PRICE = "variant_starting_price"
    RANDOM_FULFILLMENT = "random_fulfillment"
    UNKNOWN = "unknown"


class PriceConfidence(StrEnum):
    """总价是页面直述、算术派生还是仍不可确定。"""

    EXPLICIT = "explicit"
    DERIVED = "derived"
    UNCERTAIN = "uncertain"


class EvidenceSource(StrEnum):
    """兼容属性的公开证据来源。"""

    LIST = "list"
    DETAIL = "detail"
    SELLER = "seller"
    IMAGE = "image"
    USER = "user"


class EvidenceConfidence(StrEnum):
    """属性证据的确定程度。"""

    EXPLICIT = "explicit"
    INFERRED = "inferred"
    UNKNOWN = "unknown"


class CompatibilityStatus(StrEnum):
    """完整方案对硬条件的结论。"""

    PASS = "pass"
    UNKNOWN = "unknown"
    FAIL = "fail"


class PairingConfidence(StrEnum):
    """多条硬件配对的一致性证据强度。"""

    EXACT = "exact"
    LIKELY = "likely"
    UNKNOWN = "unknown"


class PurchaseOptionStatus(StrEnum):
    """购买方案是否可直接推荐。"""

    COMPLETE = "complete"
    CONDITIONAL = "conditional"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class NormalizedOffer:
    """一个链接的数量、单价、运费和加价口径，不替代完整购买方案。"""

    offer_kind: OfferKind
    included_quantity_min: int | None
    included_quantity_max: int | None
    available_quantity: int | None
    unit_price_cents: int | None
    shipping_cents: int | None
    add_on_cents: int | None
    total_price_min_cents: int | None
    total_price_max_cents: int | None
    price_confidence: PriceConfidence
    seller_id: str | None = None
    part_number: str | None = None
    evidence: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for label, value, maximum in (
            ("最少包含数量", self.included_quantity_min, 100),
            ("最多包含数量", self.included_quantity_max, 100),
            ("可用数量", self.available_quantity, 10_000),
        ):
            if value is not None and (type(value) is not int or not 0 <= value <= maximum):
                raise ValueError(f"{label}无效。")
        if self.included_quantity_min == 0 or self.included_quantity_max == 0:
            raise ValueError("商品包含数量必须至少为 1。")
        if (
            self.included_quantity_min is not None
            and self.included_quantity_max is not None
            and self.included_quantity_max < self.included_quantity_min
        ):
            raise ValueError("最多包含数量不能小于最少包含数量。")
        for label, value in (
            ("单价", self.unit_price_cents),
            ("运费", self.shipping_cents),
            ("规格加价", self.add_on_cents),
            ("最低总价", self.total_price_min_cents),
            ("最高总价", self.total_price_max_cents),
        ):
            _validate_budget(value, label)
        if (
            self.total_price_min_cents is not None
            and self.total_price_max_cents is not None
            and self.total_price_max_cents < self.total_price_min_cents
        ):
            raise ValueError("最高总价不能小于最低总价。")
        for label, value in (("卖家 ID", self.seller_id), ("完整料号", self.part_number)):
            if value is not None:
                _validate_text(value, label)
        if len(self.evidence) > 20 or any(
            type(item) is not str or not item or len(item) > 200 for item in self.evidence
        ):
            raise ValueError("报价证据必须是最多 20 条非空短文本。")


@dataclass(frozen=True, slots=True)
class CompatibilityEvidence:
    """一条可追溯且可能冲突的硬件属性证据。"""

    attribute_key: str
    value: ConstraintValue
    source: EvidenceSource
    confidence: EvidenceConfidence
    evidence_text: str
    conflict: bool = False

    def __post_init__(self) -> None:
        if self.attribute_key not in ATTRIBUTE_REGISTRY:
            raise ValueError(f"未知硬件属性：{self.attribute_key}")
        values = self.value if isinstance(self.value, tuple) else (self.value,)
        if not values:
            raise ValueError("兼容证据值不能为空。")
        if any(type(value) not in {str, int, float, bool} for value in values):
            raise TypeError("兼容证据值类型无效。")
        _validate_text(self.evidence_text, "兼容证据文本")


@dataclass(frozen=True, slots=True)
class PurchaseCandidate:
    """参与组合的商品、报价、兼容证据和既有单品评分。"""

    item_id: str
    offer: NormalizedOffer
    compatibility_evidence: tuple[CompatibilityEvidence, ...]
    item_score: float = 0.0
    seller_risk_penalty: float = 0.0

    def __post_init__(self) -> None:
        _validate_text(self.item_id, "商品 ID")
        if len(self.compatibility_evidence) > 80:
            raise ValueError("单个商品兼容证据最多 80 条。")
        if not isfinite(self.item_score) or not isfinite(self.seller_risk_penalty):
            raise ValueError("商品评分必须是有限数。")
        if self.seller_risk_penalty < 0:
            raise ValueError("卖家风险扣分不能为负数。")


@dataclass(frozen=True, slots=True)
class PurchaseOptionItem:
    """完整方案中一个商品链接及购买数量。"""

    item_id: str
    quantity: int


@dataclass(frozen=True, slots=True)
class PurchaseOption:
    """由一个或多个商品链接构成的完整购买方案候选。"""

    option_id: str
    rank_position: int
    option_kind: PurchaseOptionKind
    status: PurchaseOptionStatus
    items: tuple[PurchaseOptionItem, ...]
    target_quantity: int
    total_price_min_cents: int | None
    total_price_max_cents: int | None
    compatibility_status: CompatibilityStatus
    pairing_confidence: PairingConfidence
    score: float
    evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AttributeDefinition:
    """硬件属性的允许类型、单位和有限枚举。"""

    key: str
    component_type: ComponentType
    kind: AttributeKind
    unit: str | None = None
    allowed_values: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()


def _definition(
    key: str,
    component_type: ComponentType,
    kind: AttributeKind,
    *,
    unit: str | None = None,
    allowed_values: tuple[str, ...] = (),
    aliases: tuple[str, ...] = (),
) -> AttributeDefinition:
    return AttributeDefinition(
        key=key,
        component_type=component_type,
        kind=kind,
        unit=unit,
        allowed_values=allowed_values,
        aliases=aliases,
    )


_ATTRIBUTE_DEFINITIONS: Final = (
    _definition("memory.generation", ComponentType.MEMORY, AttributeKind.TEXT, allowed_values=("DDR3", "DDR4", "DDR5")),
    _definition(
        "memory.form_factor",
        ComponentType.MEMORY,
        AttributeKind.TEXT,
        allowed_values=("SO-DIMM", "DIMM"),
        aliases=("SODIMM", "笔记本内存", "台式机内存"),
    ),
    _definition("memory.capacity_gb", ComponentType.MEMORY, AttributeKind.INTEGER, unit="GB"),
    _definition("memory.jedec_speed_mt_s", ComponentType.MEMORY, AttributeKind.INTEGER, unit="MT/s"),
    _definition("memory.voltage_v", ComponentType.MEMORY, AttributeKind.DECIMAL, unit="V"),
    _definition("memory.ecc", ComponentType.MEMORY, AttributeKind.BOOLEAN),
    _definition("memory.available_slots", ComponentType.MEMORY, AttributeKind.INTEGER),
    _definition("memory.part_number", ComponentType.MEMORY, AttributeKind.TEXT, aliases=("料号", "型号")),
    _definition(
        "memory.rank",
        ComponentType.MEMORY,
        AttributeKind.TEXT,
        allowed_values=("1R", "2R"),
        aliases=("单 Rank", "双 Rank"),
    ),
    _definition(
        "memory.device_width",
        ComponentType.MEMORY,
        AttributeKind.TEXT,
        allowed_values=("x8", "x16"),
        aliases=("颗粒位宽",),
    ),
    _definition(
        "storage.interface",
        ComponentType.STORAGE,
        AttributeKind.TEXT,
        allowed_values=("SATA", "PCIe"),
    ),
    _definition(
        "storage.protocol",
        ComponentType.STORAGE,
        AttributeKind.TEXT,
        allowed_values=("AHCI", "NVMe"),
    ),
    _definition(
        "storage.form_factor",
        ComponentType.STORAGE,
        AttributeKind.TEXT,
        allowed_values=("M.2", "2.5-inch"),
    ),
    _definition("storage.length_mm", ComponentType.STORAGE, AttributeKind.INTEGER, unit="mm"),
    _definition("storage.capacity_gb", ComponentType.STORAGE, AttributeKind.INTEGER, unit="GB"),
    _definition(
        "network.interface",
        ComponentType.NETWORK_CARD,
        AttributeKind.TEXT,
        allowed_values=("PCIe", "USB"),
    ),
    _definition(
        "network.keying",
        ComponentType.NETWORK_CARD,
        AttributeKind.TEXT,
        allowed_values=("A/E", "E", "M"),
    ),
    _definition(
        "network.form_factor",
        ComponentType.NETWORK_CARD,
        AttributeKind.TEXT,
        allowed_values=("M.2-2230", "PCIe-card", "USB-dongle"),
    ),
    _definition("network.standard", ComponentType.NETWORK_CARD, AttributeKind.TEXT),
)

ATTRIBUTE_REGISTRY: Final = MappingProxyType({definition.key: definition for definition in _ATTRIBUTE_DEFINITIONS})


@dataclass(frozen=True, slots=True)
class HardwareAttribute:
    """设备档案中一个经过注册表验证的兼容属性。"""

    key: str
    value: ScalarValue
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class HardwareConstraint:
    """完整购买方案必须满足的结构化硬条件。"""

    key: str
    operator: ConstraintOperator
    value: ConstraintValue
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class HardwarePreference:
    """仅用于方案排序且可附带可接受溢价的软偏好。"""

    key: str
    desired_value: ConstraintValue
    strength: PreferenceStrength = PreferenceStrength.NORMAL
    max_premium_cents: int | None = None


@dataclass(frozen=True, slots=True)
class DeviceProfile:
    """一个可复用且不包含登录信息的本地设备兼容档案。"""

    profile_id: str
    display_name: str
    device_model: str
    component_type: ComponentType
    attributes: tuple[HardwareAttribute, ...]

    def __post_init__(self) -> None:
        if not _PROFILE_ID_PATTERN.fullmatch(self.profile_id):
            raise ValueError("设备档案 ID 只能包含小写字母、数字、下划线和连字符。")
        _validate_text(self.display_name, "设备档案名称")
        _validate_text(self.device_model, "设备型号")
        if not 1 <= len(self.attributes) <= _MAX_ATTRIBUTES:
            raise ValueError("设备档案必须包含 1 至 40 个属性。")
        normalized = tuple(_validated_attribute(self.component_type, attribute) for attribute in self.attributes)
        if len({attribute.key for attribute in normalized}) != len(normalized):
            raise ValueError("设备档案属性不能重复。")
        object.__setattr__(self, "attributes", tuple(sorted(normalized, key=lambda attribute: attribute.key)))

    @property
    def canonical_json(self) -> str:
        """返回字段顺序稳定的档案 JSON。"""
        return _canonical_json(
            {
                "version": 1,
                "profile_id": self.profile_id,
                "display_name": self.display_name,
                "device_model": self.device_model,
                "component_type": self.component_type.value,
                "attributes": [
                    {"key": attribute.key, "value": attribute.value, "unit": attribute.unit}
                    for attribute in self.attributes
                ],
            }
        )

    @property
    def canonical_hash(self) -> str:
        """返回档案规范内容的 SHA-256。"""
        return sha256(self.canonical_json.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PurchaseGoal:
    """一次硬件采购的数量、总预算、硬条件和软偏好。"""

    component_type: ComponentType
    target_quantity: int
    hard_constraints: tuple[HardwareConstraint, ...]
    preferences: tuple[HardwarePreference, ...] = ()
    total_budget_min_cents: int | None = None
    total_budget_max_cents: int | None = None
    allowed_option_kinds: tuple[PurchaseOptionKind, ...] = tuple(PurchaseOptionKind)

    def __post_init__(self) -> None:
        if type(self.target_quantity) is not int or not 1 <= self.target_quantity <= 8:
            raise ValueError("目标数量必须是 1 至 8 的整数。")
        _validate_budget(self.total_budget_min_cents, "最低总预算")
        _validate_budget(self.total_budget_max_cents, "最高总预算")
        if (
            self.total_budget_min_cents is not None
            and self.total_budget_max_cents is not None
            and self.total_budget_max_cents < self.total_budget_min_cents
        ):
            raise ValueError("最高总预算不能小于最低总预算。")
        if not 1 <= len(self.hard_constraints) <= _MAX_CONSTRAINTS:
            raise ValueError("购买目标必须包含 1 至 40 个硬条件。")
        if len(self.preferences) > _MAX_PREFERENCES:
            raise ValueError("购买目标最多包含 30 个偏好。")
        constraints = tuple(
            _validated_constraint(self.component_type, constraint) for constraint in self.hard_constraints
        )
        preferences = tuple(_validated_preference(self.component_type, preference) for preference in self.preferences)
        constraint_keys = {(constraint.key, constraint.operator.value) for constraint in constraints}
        if len(constraint_keys) != len(constraints):
            raise ValueError("同一属性和运算符的硬条件不能重复。")
        if len({preference.key for preference in preferences}) != len(preferences):
            raise ValueError("同一属性不能设置多个偏好。")
        if not self.allowed_option_kinds or len(set(self.allowed_option_kinds)) != len(self.allowed_option_kinds):
            raise ValueError("允许的购买方案类型不能为空或重复。")
        object.__setattr__(
            self,
            "hard_constraints",
            tuple(sorted(constraints, key=lambda item: (item.key, item.operator.value, repr(item.value)))),
        )
        object.__setattr__(self, "preferences", tuple(sorted(preferences, key=lambda item: item.key)))
        object.__setattr__(
            self, "allowed_option_kinds", tuple(sorted(self.allowed_option_kinds, key=lambda kind: kind.value))
        )

    @property
    def canonical_json(self) -> str:
        """返回可用于持久身份的规范购买目标 JSON。"""
        return _canonical_json(
            {
                "version": 1,
                "component_type": self.component_type.value,
                "target_quantity": self.target_quantity,
                "total_budget_min_cents": self.total_budget_min_cents,
                "total_budget_max_cents": self.total_budget_max_cents,
                "hard_constraints": [
                    {
                        "key": constraint.key,
                        "operator": constraint.operator.value,
                        "value": constraint.value,
                        "unit": constraint.unit,
                    }
                    for constraint in self.hard_constraints
                ],
                "preferences": [
                    {
                        "key": preference.key,
                        "desired_value": preference.desired_value,
                        "strength": preference.strength.value,
                        "max_premium_cents": preference.max_premium_cents,
                    }
                    for preference in self.preferences
                ],
                "allowed_option_kinds": [kind.value for kind in self.allowed_option_kinds],
            }
        )

    @property
    def canonical_hash(self) -> str:
        """返回购买目标规范内容的 SHA-256。"""
        return sha256(self.canonical_json.encode("utf-8")).hexdigest()


def attribute_definitions(component_type: ComponentType) -> tuple[AttributeDefinition, ...]:
    """按稳定顺序返回一种部件支持的全部属性定义。"""
    return tuple(definition for definition in _ATTRIBUTE_DEFINITIONS if definition.component_type is component_type)


def extract_compatibility_evidence(
    component_type: ComponentType,
    *,
    title: str,
    description: str,
    source: EvidenceSource = EvidenceSource.DETAIL,
) -> tuple[CompatibilityEvidence, ...]:
    """从已缓存公开文本提取保守的结构化硬件证据。

    这里只接受能够由文本直接证明的值；没有匹配时不推断，调用方会将对应
    方案降级为条件候选。首版对内存提供完整的常见标签字段，其他部件暂不
    进行自由文本猜测。
    """
    if component_type is not ComponentType.MEMORY:
        return ()
    text = unicodedata.normalize("NFKC", f"{title}\n{description}")
    upper = text.upper()
    evidence: list[CompatibilityEvidence] = []

    def add(
        key: str,
        values: tuple[ScalarValue, ...],
        evidence_text: str,
        *,
        conflict: bool = False,
    ) -> None:
        if not values:
            return
        normalized_values = values[0] if len(values) == 1 else values
        evidence.append(
            CompatibilityEvidence(
                attribute_key=key,
                value=normalized_values,
                source=source,
                confidence=EvidenceConfidence.EXPLICIT,
                evidence_text=evidence_text,
                conflict=conflict,
            )
        )

    generations = tuple(dict.fromkeys(f"DDR{match}" for match in re.findall(r"DDR\s*([345])", upper)))
    add(
        "memory.generation",
        generations,
        "商品文本明确标注 DDR 代际",
        conflict=len(generations) > 1,
    )

    form_factors: list[str] = []
    if re.search(r"SO[- ]?DIMM|SODIMM|笔记本内存", upper, re.IGNORECASE):
        form_factors.append("SO-DIMM")
    desktop_form_text = re.sub(r"SO[- ]?DIMM|SODIMM", "", upper, flags=re.IGNORECASE)
    if re.search(r"(?<![A-Z0-9])DIMM(?![A-Z0-9])|台式机内存", desktop_form_text, re.IGNORECASE):
        form_factors.append("DIMM")
    form_values = tuple(dict.fromkeys(form_factors))
    add("memory.form_factor", form_values, "商品文本明确标注内存外形", conflict=len(form_values) > 1)

    capacities = tuple(
        dict.fromkeys(int(match) for match in re.findall(r"(?<!\d)(4|8|16|32|64)\s*(?:GB|G)(?![A-Z0-9])", upper))
    )
    add("memory.capacity_gb", capacities, "商品文本明确标注单条容量", conflict=len(capacities) > 1)

    speeds = tuple(
        dict.fromkeys(
            int(match)
            for match in (
                re.findall(r"DDR\s*[345]\s*[- ]?([0-9]{4,5})(?!\d)", upper)
                + re.findall(r"(?<!\d)([0-9]{4,5})\s*(?:MT/S|MHZ)(?![A-Z0-9])", upper)
            )
        )
    )
    add("memory.jedec_speed_mt_s", speeds, "商品文本明确标注频率", conflict=len(speeds) > 1)

    voltages = tuple(
        dict.fromkeys(float(match) for match in re.findall(r"(?<!\d)([0-9](?:\.[0-9]{1,2})?)\s*V(?![A-Z])", upper))
    )
    add("memory.voltage_v", voltages, "商品文本明确标注工作电压", conflict=len(voltages) > 1)

    ecc_values: list[bool] = []
    if re.search(r"NON[- ]?ECC|非\s*ECC|无\s*ECC", upper):
        ecc_values.append(False)
    if re.search(r"(?<!NON[- ])(?<!非)ECC", upper):
        ecc_values.append(True)
    ecc = tuple(dict.fromkeys(ecc_values))
    add("memory.ecc", ecc, "商品文本明确标注 ECC 属性", conflict=len(ecc) > 1)

    ranks = tuple(dict.fromkeys(f"{rank}R" for rank in re.findall(r"([12])R\s*[X×]\s*(?:8|16)", upper)))
    add("memory.rank", ranks, "商品文本明确标注 Rank", conflict=len(ranks) > 1)
    widths = tuple(dict.fromkeys(f"x{width}" for width in re.findall(r"[12]R\s*[X×]\s*(8|16)", upper)))
    add("memory.device_width", widths, "商品文本明确标注颗粒位宽", conflict=len(widths) > 1)

    part_numbers = tuple(
        match.strip()
        for match in re.findall(
            r"(?:完整?料号|PART\s*NUMBER|PN)\s*[:：]?\s*([A-Z0-9][A-Z0-9._/-]{5,63})",
            upper,
            re.IGNORECASE,
        )
    )
    add("memory.part_number", part_numbers, "商品文本明确标注完整料号", conflict=False)
    return tuple(evidence)


def normalize_offer(
    *,
    title: str,
    description: str = "",
    listed_price_cents: int | None,
    target_quantity: int,
    shipping_cents: int | None = None,
    selected_variant_add_on_cents: int | None = None,
    available_quantity: int | None = None,
    seller_id: str | None = None,
    part_number: str | None = None,
) -> NormalizedOffer:
    """从公开文本和结构化价格中保守归一化一个商品链接。"""
    _validate_offer_input(title, description, listed_price_cents, target_quantity)
    _validate_budget(shipping_cents, "运费")
    _validate_budget(selected_variant_add_on_cents, "规格加价")
    if available_quantity is not None and (
        type(available_quantity) is not int or not 0 <= available_quantity <= 10_000
    ):
        raise ValueError("可用数量无效。")
    normalized_text = unicodedata.normalize("NFKC", f"{title}\n{description}").casefold()
    evidence: list[str] = []
    parsed_shipping = _resolved_shipping(normalized_text, shipping_cents, evidence)
    parsed_add_on = _resolved_add_on(normalized_text, selected_variant_add_on_cents, evidence)
    bundle_quantity = _explicit_bundle_quantity(normalized_text)
    parsed_available = available_quantity
    if parsed_available is None:
        parsed_available = _available_quantity(normalized_text)
    per_unit_price = _PER_UNIT_PRICE_PATTERN.search(normalized_text) is not None
    variant_price = _VARIANT_PRICE_PATTERN.search(normalized_text) is not None
    random_fulfillment = _RANDOM_FULFILLMENT_PATTERN.search(normalized_text) is not None
    single_unit = per_unit_price or _SINGLE_UNIT_PATTERN.search(normalized_text) is not None

    if random_fulfillment:
        offer_kind = OfferKind.RANDOM_FULFILLMENT
        evidence.append("文本明确表示随机发货，料号或颗粒不能保证一致")
    elif variant_price:
        offer_kind = OfferKind.VARIANT_STARTING_PRICE
        evidence.append("页面价属于多规格起步价")
    elif (
        per_unit_price and parsed_available is not None and parsed_available >= target_quantity and target_quantity > 1
    ):
        offer_kind = OfferKind.MULTI_QUANTITY
        evidence.append(f"页面明确为单条价且至少可拍 {target_quantity} 件")
    elif per_unit_price or single_unit:
        offer_kind = OfferKind.SINGLE_UNIT
        evidence.append("页面明确为单条价格")
    elif bundle_quantity is not None:
        offer_kind = OfferKind.EXPLICIT_BUNDLE
        evidence.append(f"页面明确包含 {bundle_quantity} 条")
    else:
        offer_kind = OfferKind.UNKNOWN
        evidence.append("页面未明确标价对应的包含数量")

    included_quantity: int | None
    unit_price: int | None = None
    product_total: int | None = None
    confidence = PriceConfidence.UNCERTAIN
    if offer_kind is OfferKind.VARIANT_STARTING_PRICE:
        included_quantity = (
            target_quantity if parsed_available is not None and parsed_available >= target_quantity else 1
        )
        if listed_price_cents is not None and parsed_add_on is not None:
            unit_price = listed_price_cents + parsed_add_on
            product_total = unit_price * included_quantity
            confidence = PriceConfidence.DERIVED
            evidence.append("已使用明确规格加价计算目标规格价格")
        else:
            evidence.append("缺少目标规格明确加价，不能使用页面最低价")
    elif offer_kind is OfferKind.MULTI_QUANTITY:
        included_quantity = target_quantity
        if listed_price_cents is not None:
            unit_price = listed_price_cents
            product_total = listed_price_cents * target_quantity
            confidence = PriceConfidence.DERIVED
    elif offer_kind is OfferKind.EXPLICIT_BUNDLE:
        included_quantity = bundle_quantity
        if listed_price_cents is not None and bundle_quantity is not None:
            product_total = listed_price_cents
            unit_price = listed_price_cents // bundle_quantity if listed_price_cents % bundle_quantity == 0 else None
            confidence = PriceConfidence.EXPLICIT
    elif offer_kind in {OfferKind.SINGLE_UNIT, OfferKind.RANDOM_FULFILLMENT}:
        included_quantity = 1 if bundle_quantity is None or per_unit_price else bundle_quantity
        if listed_price_cents is not None:
            product_total = listed_price_cents
            if included_quantity == 1:
                unit_price = listed_price_cents
            elif listed_price_cents % included_quantity == 0:
                unit_price = listed_price_cents // included_quantity
            confidence = PriceConfidence.EXPLICIT if not random_fulfillment else PriceConfidence.UNCERTAIN
    else:
        included_quantity = None

    total_min: int | None = product_total
    total_max: int | None = None
    if product_total is not None and parsed_shipping is not None:
        total_min = product_total + parsed_shipping
        total_max = total_min
    elif product_total is not None:
        evidence.append("运费未知，最低总价暂不含运费")
    if offer_kind is OfferKind.UNKNOWN:
        total_min = None
        total_max = None
        unit_price = None
    return NormalizedOffer(
        offer_kind=offer_kind,
        included_quantity_min=included_quantity,
        included_quantity_max=included_quantity,
        available_quantity=parsed_available,
        unit_price_cents=unit_price,
        shipping_cents=parsed_shipping,
        add_on_cents=parsed_add_on,
        total_price_min_cents=total_min,
        total_price_max_cents=total_max,
        price_confidence=confidence,
        seller_id=seller_id,
        part_number=part_number,
        evidence=tuple(evidence),
    )


def _validate_offer_input(
    title: str,
    description: str,
    listed_price_cents: int | None,
    target_quantity: int,
) -> None:
    if type(title) is not str or not title.strip() or len(title) > _MAX_OFFER_TEXT_LENGTH:
        raise ValueError("商品标题必须是非空文本。")
    if type(description) is not str or len(description) > _MAX_OFFER_TEXT_LENGTH:
        raise ValueError("商品描述无效或过长。")
    _validate_budget(listed_price_cents, "页面标价")
    if type(target_quantity) is not int or not 1 <= target_quantity <= 8:
        raise ValueError("报价目标数量必须是 1 至 8。")


def _resolved_shipping(text: str, explicit: int | None, evidence: list[str]) -> int | None:
    if explicit is not None:
        evidence.append("运费来自结构化页面字段")
        return explicit
    match = _SHIPPING_PRICE_PATTERN.search(text)
    if match is not None:
        value = _yuan_to_cents(match.group(1))
        evidence.append("运费来自商品文本")
        return value
    if _FREE_SHIPPING_PATTERN.search(text) is not None:
        evidence.append("商品文本明确包邮")
        return 0
    if _COLLECT_SHIPPING_PATTERN.search(text) is not None:
        evidence.append("商品文本表示运费待定")
    return None


def _resolved_add_on(text: str, explicit: int | None, evidence: list[str]) -> int | None:
    if explicit is not None:
        evidence.append("规格加价来自结构化页面字段")
        return explicit
    match = _ADD_ON_PRICE_PATTERN.search(text)
    if match is None:
        return None
    value = _yuan_to_cents(match.group(1))
    evidence.append("规格加价来自商品文本")
    return value


def _yuan_to_cents(value: str) -> int:
    try:
        cents = Decimal(value) * 100
    except InvalidOperation:
        raise ValueError("价格文本无法解析。") from None
    if not cents.is_finite() or cents < 0 or cents != cents.to_integral_value():
        raise ValueError("价格文本精度无效。")
    integer = int(cents)
    _validate_budget(integer, "文本价格")
    return integer


def _explicit_bundle_quantity(text: str) -> int | None:
    for pattern in (_BUNDLE_CAPACITY_FIRST_PATTERN, _BUNDLE_QUANTITY_FIRST_PATTERN, _BUNDLE_WORD_PATTERN):
        match = pattern.search(text)
        if match is not None:
            return _quantity_token(match.group(1))
    return None


def _available_quantity(text: str) -> int | None:
    match = _AVAILABLE_QUANTITY_PATTERN.search(text)
    return None if match is None else _quantity_token(match.group(1))


def _quantity_token(value: str) -> int:
    return int(value) if value.isascii() and value.isdigit() else _CHINESE_QUANTITIES[value]


@dataclass(frozen=True, slots=True)
class _OptionSeed:
    kind: PurchaseOptionKind
    candidates: tuple[PurchaseCandidate, ...]
    quantities: tuple[int, ...]


def generate_purchase_options(
    goal: PurchaseGoal,
    candidates: tuple[PurchaseCandidate, ...],
) -> tuple[PurchaseOption, ...]:
    """按固定优先级生成、核验并排序完整购买方案。"""
    if len(candidates) > 5_000:
        raise ValueError("单次生成最多接受 5000 个候选商品。")
    ordered = tuple(sorted(candidates, key=lambda item: (-item.item_score, item.item_id)))
    if len({candidate.item_id for candidate in ordered}) != len(ordered):
        raise ValueError("购买候选商品 ID 不能重复。")
    for candidate in ordered:
        _validate_candidate_component(goal.component_type, candidate)

    seeds: list[_OptionSeed] = []
    _append_single_listing_seeds(goal, ordered, seeds)
    _append_same_seller_seeds(goal, ordered, seeds)
    _append_cross_seller_seeds(goal, ordered, seeds)

    options_by_id: dict[str, PurchaseOption] = {}
    for seed in seeds[:_MAX_GENERATED_OPTIONS]:
        option = _build_purchase_option(goal, seed)
        options_by_id.setdefault(option.option_id, option)
    options = list(options_by_id.values())
    known_totals = [
        option.total_price_max_cents
        for option in options
        if option.status is not PurchaseOptionStatus.REJECTED and option.total_price_max_cents is not None
    ]
    cheapest_total = min(known_totals) if known_totals else None
    adjusted = [
        _apply_preference_bonus(goal, option, _seed_candidates(option, seeds), cheapest_total) for option in options
    ]
    adjusted.sort(key=_purchase_option_sort_key)
    return tuple(replace(option, rank_position=index) for index, option in enumerate(adjusted, start=1))


def _append_single_listing_seeds(
    goal: PurchaseGoal,
    candidates: tuple[PurchaseCandidate, ...],
    seeds: list[_OptionSeed],
) -> None:
    for candidate in candidates:
        offer = candidate.offer
        quantity = offer.included_quantity_min
        exact_quantity = quantity is not None and quantity == offer.included_quantity_max == goal.target_quantity
        if (
            PurchaseOptionKind.EXPLICIT_BUNDLE in goal.allowed_option_kinds
            and offer.offer_kind is OfferKind.EXPLICIT_BUNDLE
            and exact_quantity
        ):
            seeds.append(_OptionSeed(PurchaseOptionKind.EXPLICIT_BUNDLE, (candidate,), (1,)))
        can_repeat_single = (
            offer.included_quantity_min == offer.included_quantity_max == 1
            and offer.available_quantity is not None
            and offer.available_quantity >= goal.target_quantity
            and offer.unit_price_cents is not None
        )
        already_contains_target = exact_quantity and offer.offer_kind in {
            OfferKind.MULTI_QUANTITY,
            OfferKind.VARIANT_STARTING_PRICE,
        }
        if PurchaseOptionKind.SAME_LISTING_QUANTITY in goal.allowed_option_kinds and (
            can_repeat_single or already_contains_target
        ):
            purchase_quantity = goal.target_quantity if can_repeat_single else 1
            seeds.append(_OptionSeed(PurchaseOptionKind.SAME_LISTING_QUANTITY, (candidate,), (purchase_quantity,)))


def _append_same_seller_seeds(
    goal: PurchaseGoal,
    candidates: tuple[PurchaseCandidate, ...],
    seeds: list[_OptionSeed],
) -> None:
    if PurchaseOptionKind.SAME_SELLER_MULTIPLE not in goal.allowed_option_kinds:
        return
    by_seller: dict[str, list[PurchaseCandidate]] = {}
    for candidate in candidates:
        if _is_single_offer(candidate.offer) and candidate.offer.seller_id is not None:
            by_seller.setdefault(candidate.offer.seller_id, []).append(candidate)
    for seller_id in sorted(by_seller):
        seller_candidates = by_seller[seller_id]
        if len(seller_candidates) < goal.target_quantity:
            continue
        for selected in combinations(seller_candidates, goal.target_quantity):
            seeds.append(
                _OptionSeed(
                    PurchaseOptionKind.SAME_SELLER_MULTIPLE,
                    tuple(selected),
                    (1,) * goal.target_quantity,
                )
            )
            if len(seeds) >= _MAX_GENERATED_OPTIONS:
                return


def _append_cross_seller_seeds(
    goal: PurchaseGoal,
    candidates: tuple[PurchaseCandidate, ...],
    seeds: list[_OptionSeed],
) -> None:
    if PurchaseOptionKind.CROSS_SELLER_MATCH not in goal.allowed_option_kinds:
        return
    by_part_number: dict[str, list[PurchaseCandidate]] = {}
    for candidate in candidates:
        part_numbers = _explicit_part_numbers(candidate)
        if _is_single_offer(candidate.offer) and len(part_numbers) == 1:
            by_part_number.setdefault(part_numbers[0].casefold(), []).append(candidate)
    for part_number in sorted(by_part_number):
        part_candidates = by_part_number[part_number]
        if len(part_candidates) < goal.target_quantity:
            continue
        for selected in combinations(part_candidates, goal.target_quantity):
            sellers = {candidate.offer.seller_id for candidate in selected}
            if None in sellers or len(sellers) != goal.target_quantity:
                continue
            seeds.append(
                _OptionSeed(
                    PurchaseOptionKind.CROSS_SELLER_MATCH,
                    tuple(selected),
                    (1,) * goal.target_quantity,
                )
            )
            if len(seeds) >= _MAX_GENERATED_OPTIONS:
                return


def _build_purchase_option(goal: PurchaseGoal, seed: _OptionSeed) -> PurchaseOption:
    items = tuple(
        PurchaseOptionItem(item_id=candidate.item_id, quantity=quantity)
        for candidate, quantity in zip(seed.candidates, seed.quantities, strict=True)
    )
    compatibility, compatibility_evidence = _evaluate_option_compatibility(goal, seed.candidates)
    pairing, pairing_mismatch, pairing_evidence = _evaluate_pairing(goal, seed)
    total_min, total_max = _option_total(seed)
    evidence = [*compatibility_evidence, *pairing_evidence]
    quantity = sum(
        (candidate.offer.included_quantity_min or 0) * purchase_quantity
        for candidate, purchase_quantity in zip(seed.candidates, seed.quantities, strict=True)
    )
    rejected_reason: str | None = None
    if quantity != goal.target_quantity:
        rejected_reason = "商品包含数量不能组成目标数量"
    elif compatibility is CompatibilityStatus.FAIL:
        rejected_reason = "存在不满足硬条件的显式证据"
    elif pairing_mismatch:
        rejected_reason = "完整料号明确不一致"
    elif goal.total_budget_max_cents is not None and (
        total_min is not None and total_min > goal.total_budget_max_cents
    ):
        rejected_reason = "最低总价已超过总预算"
    if rejected_reason is not None:
        status = PurchaseOptionStatus.REJECTED
        evidence.append(rejected_reason)
    elif (
        compatibility is CompatibilityStatus.UNKNOWN
        or pairing is not PairingConfidence.EXACT
        or total_min is None
        or total_max is None
        or seed.kind is PurchaseOptionKind.CROSS_SELLER_MATCH
        or any(candidate.offer.offer_kind is OfferKind.RANDOM_FULFILLMENT for candidate in seed.candidates)
    ):
        status = PurchaseOptionStatus.CONDITIONAL
    else:
        status = PurchaseOptionStatus.COMPLETE
    option_id = _option_id(goal, seed)
    base_score = _base_option_score(seed, status, compatibility, total_max, goal)
    return PurchaseOption(
        option_id=option_id,
        rank_position=0,
        option_kind=seed.kind,
        status=status,
        items=items,
        target_quantity=goal.target_quantity,
        total_price_min_cents=total_min,
        total_price_max_cents=total_max,
        compatibility_status=compatibility,
        pairing_confidence=pairing,
        score=base_score,
        evidence=tuple(evidence),
    )


def _evaluate_option_compatibility(
    goal: PurchaseGoal,
    candidates: tuple[PurchaseCandidate, ...],
) -> tuple[CompatibilityStatus, list[str]]:
    status = CompatibilityStatus.PASS
    evidence: list[str] = []
    for candidate in candidates:
        by_key: dict[str, list[CompatibilityEvidence]] = {}
        for item in candidate.compatibility_evidence:
            by_key.setdefault(item.attribute_key, []).append(item)
        for constraint in goal.hard_constraints:
            matches = by_key.get(constraint.key, [])
            explicit = [item for item in matches if item.confidence is EvidenceConfidence.EXPLICIT]
            if any(item.conflict for item in matches):
                evidence.append(f"{candidate.item_id} 的 {constraint.key} 存在冲突证据")
                return CompatibilityStatus.FAIL, evidence
            if not explicit:
                status = CompatibilityStatus.UNKNOWN
                evidence.append(f"{candidate.item_id} 缺少 {constraint.key} 的显式证据")
                continue
            values = [value for item in explicit for value in _evidence_values(item.value)]
            if not all(_constraint_accepts(constraint, value) for value in values):
                evidence.append(f"{candidate.item_id} 的 {constraint.key} 不满足硬条件")
                return CompatibilityStatus.FAIL, evidence
        evidence.append(f"{candidate.item_id} 已核验全部可用硬条件证据")
    return status, evidence


def _evaluate_pairing(
    goal: PurchaseGoal,
    seed: _OptionSeed,
) -> tuple[PairingConfidence, bool, list[str]]:
    if goal.target_quantity == 1:
        return PairingConfidence.EXACT, False, ["单件目标无需跨条配对"]
    if any(candidate.offer.offer_kind is OfferKind.RANDOM_FULFILLMENT for candidate in seed.candidates):
        return PairingConfidence.UNKNOWN, False, ["随机发货不能证明实际收到的料号一致"]
    part_numbers = [_explicit_part_numbers(candidate) for candidate in seed.candidates]
    if seed.kind is PurchaseOptionKind.EXPLICIT_BUNDLE:
        values = part_numbers[0]
        if len(values) < goal.target_quantity:
            return PairingConfidence.UNKNOWN, False, ["套条缺少每根标签上的完整料号"]
        if len({value.casefold() for value in values[: goal.target_quantity]}) != 1:
            return PairingConfidence.UNKNOWN, True, ["套条内完整料号不一致"]
        return PairingConfidence.EXACT, False, ["套条每根标签显示相同完整料号"]
    if seed.kind is PurchaseOptionKind.SAME_LISTING_QUANTITY:
        values = part_numbers[0]
        if len(values) != 1:
            return PairingConfidence.UNKNOWN, False, ["同链接多件缺少唯一完整料号"]
        return PairingConfidence.EXACT, False, ["同链接多件具有明确且唯一的完整料号"]
    if any(len(values) != 1 for values in part_numbers):
        return PairingConfidence.UNKNOWN, False, ["组合商品缺少各自的完整料号"]
    normalized = {values[0].casefold() for values in part_numbers}
    if len(normalized) != 1:
        return PairingConfidence.UNKNOWN, True, ["组合商品的完整料号不一致"]
    if seed.kind is PurchaseOptionKind.CROSS_SELLER_MATCH:
        return PairingConfidence.LIKELY, False, ["跨卖家商品料号相同，但批次和实际交付仍需分别核实"]
    return PairingConfidence.EXACT, False, ["同卖家多个商品具有相同完整料号"]


def _explicit_part_numbers(candidate: PurchaseCandidate) -> tuple[str, ...]:
    values: list[str] = []
    if candidate.offer.part_number is not None:
        values.append(candidate.offer.part_number)
    for evidence in candidate.compatibility_evidence:
        if (
            evidence.attribute_key == "memory.part_number"
            and evidence.confidence is EvidenceConfidence.EXPLICIT
            and not evidence.conflict
        ):
            values.extend(str(value) for value in _evidence_values(evidence.value) if isinstance(value, str))
    if not values:
        return ()
    normalized = tuple(" ".join(value.strip().split()) for value in values if value.strip())
    if candidate.offer.part_number is not None and len(normalized) > 1:
        normalized = tuple(value for index, value in enumerate(normalized) if index != 0 or value not in normalized[1:])
    return normalized


def _option_total(seed: _OptionSeed) -> tuple[int | None, int | None]:
    if len(seed.candidates) == 1:
        candidate = seed.candidates[0]
        purchase_quantity = seed.quantities[0]
        if purchase_quantity == 1:
            return candidate.offer.total_price_min_cents, candidate.offer.total_price_max_cents
        unit_price = candidate.offer.unit_price_cents
        if unit_price is None:
            return None, None
        product_total = unit_price * purchase_quantity
        if candidate.offer.shipping_cents is None:
            return product_total, None
        total = product_total + candidate.offer.shipping_cents
        return total, total
    minima = [candidate.offer.total_price_min_cents for candidate in seed.candidates]
    maxima = [candidate.offer.total_price_max_cents for candidate in seed.candidates]
    total_min = None if any(value is None for value in minima) else sum(value for value in minima if value is not None)
    total_max = None if any(value is None for value in maxima) else sum(value for value in maxima if value is not None)
    return total_min, total_max


def _base_option_score(
    seed: _OptionSeed,
    status: PurchaseOptionStatus,
    compatibility: CompatibilityStatus,
    total_max: int | None,
    goal: PurchaseGoal,
) -> float:
    score = sum(candidate.item_score - candidate.seller_risk_penalty for candidate in seed.candidates) / len(
        seed.candidates
    )
    score += {
        PurchaseOptionKind.EXPLICIT_BUNDLE: 40.0,
        PurchaseOptionKind.SAME_LISTING_QUANTITY: 30.0,
        PurchaseOptionKind.SAME_SELLER_MULTIPLE: 20.0,
        PurchaseOptionKind.CROSS_SELLER_MATCH: 0.0,
    }[seed.kind]
    score += {
        PurchaseOptionStatus.COMPLETE: 60.0,
        PurchaseOptionStatus.CONDITIONAL: 0.0,
        PurchaseOptionStatus.REJECTED: -100.0,
    }[status]
    score += {
        CompatibilityStatus.PASS: 20.0,
        CompatibilityStatus.UNKNOWN: 0.0,
        CompatibilityStatus.FAIL: -50.0,
    }[compatibility]
    if total_max is not None and goal.total_budget_max_cents is not None and total_max <= goal.total_budget_max_cents:
        score += 10.0
    return score


def _apply_preference_bonus(
    goal: PurchaseGoal,
    option: PurchaseOption,
    candidates: tuple[PurchaseCandidate, ...],
    cheapest_total: int | None,
) -> PurchaseOption:
    if option.status is PurchaseOptionStatus.REJECTED:
        return option
    bonus = 0.0
    evidence = list(option.evidence)
    for preference in goal.preferences:
        if not all(_candidate_explicitly_matches_preference(candidate, preference) for candidate in candidates):
            continue
        premium_limit = preference.max_premium_cents
        if premium_limit is None and preference.key == "memory.rank":
            premium_limit = _DEFAULT_RANK_PREMIUM_CENTS
        if premium_limit is not None and (
            cheapest_total is None
            or option.total_price_max_cents is None
            or option.total_price_max_cents > cheapest_total + premium_limit
        ):
            continue
        bonus += preference.strength.weight
        evidence.append(f"满足偏好 {preference.key}，加分 {preference.strength.weight}")
    return replace(option, score=option.score + bonus, evidence=tuple(evidence))


def _candidate_explicitly_matches_preference(
    candidate: PurchaseCandidate,
    preference: HardwarePreference,
) -> bool:
    matches = [
        evidence
        for evidence in candidate.compatibility_evidence
        if evidence.attribute_key == preference.key
        and evidence.confidence is EvidenceConfidence.EXPLICIT
        and not evidence.conflict
    ]
    if not matches:
        return False
    desired = preference.desired_value if isinstance(preference.desired_value, tuple) else (preference.desired_value,)
    return all(value in desired for evidence in matches for value in _evidence_values(evidence.value))


def _constraint_accepts(constraint: HardwareConstraint, value: ScalarValue) -> bool:
    target = constraint.value
    if constraint.operator is ConstraintOperator.EQUALS:
        return not isinstance(target, tuple) and value == target
    if constraint.operator is ConstraintOperator.IN:
        return isinstance(target, tuple) and value in target
    if constraint.operator is ConstraintOperator.NOT_IN:
        return isinstance(target, tuple) and value not in target
    if isinstance(target, tuple) or type(value) not in {int, float} or type(target) not in {int, float}:
        return False
    numeric_value = cast(int | float, value)
    numeric_target = cast(int | float, target)
    if constraint.operator is ConstraintOperator.GREATER_OR_EQUAL:
        return numeric_value >= numeric_target
    return numeric_value <= numeric_target


def _evidence_values(value: ConstraintValue) -> tuple[ScalarValue, ...]:
    return value if isinstance(value, tuple) else (value,)


def _is_single_offer(offer: NormalizedOffer) -> bool:
    return offer.included_quantity_min == offer.included_quantity_max == 1 and offer.unit_price_cents is not None


def _validate_candidate_component(component_type: ComponentType, candidate: PurchaseCandidate) -> None:
    for evidence in candidate.compatibility_evidence:
        definition = ATTRIBUTE_REGISTRY[evidence.attribute_key]
        if definition.component_type is not component_type:
            raise ValueError(f"候选证据 {evidence.attribute_key} 不属于 {component_type.value}。")


def _option_id(goal: PurchaseGoal, seed: _OptionSeed) -> str:
    payload = {
        "goal_hash": goal.canonical_hash,
        "kind": seed.kind.value,
        "items": sorted(
            (candidate.item_id, quantity) for candidate, quantity in zip(seed.candidates, seed.quantities, strict=True)
        ),
    }
    return sha256(_canonical_json(payload).encode("utf-8")).hexdigest()[:32]


def _seed_candidates(option: PurchaseOption, seeds: list[_OptionSeed]) -> tuple[PurchaseCandidate, ...]:
    for seed in seeds:
        if _option_id_from_items(seed.kind, seed.candidates, seed.quantities) == _option_id_from_option(option):
            return seed.candidates
    raise RuntimeError("购买方案缺少生成种子。")


def _option_id_from_items(
    kind: PurchaseOptionKind,
    candidates: tuple[PurchaseCandidate, ...],
    quantities: tuple[int, ...],
) -> tuple[str, tuple[tuple[str, int], ...]]:
    return kind.value, tuple(
        sorted((candidate.item_id, quantity) for candidate, quantity in zip(candidates, quantities, strict=True))
    )


def _option_id_from_option(option: PurchaseOption) -> tuple[str, tuple[tuple[str, int], ...]]:
    return option.option_kind.value, tuple(sorted((item.item_id, item.quantity) for item in option.items))


def _purchase_option_sort_key(option: PurchaseOption) -> tuple[int, float, int, str]:
    status_order = {
        PurchaseOptionStatus.COMPLETE: 0,
        PurchaseOptionStatus.CONDITIONAL: 1,
        PurchaseOptionStatus.REJECTED: 2,
    }[option.status]
    price = option.total_price_min_cents if option.total_price_min_cents is not None else _MAX_BUDGET_CENTS + 1
    return status_order, -option.score, price, option.option_id


def _validated_attribute(component_type: ComponentType, attribute: HardwareAttribute) -> HardwareAttribute:
    definition = _attribute_definition(component_type, attribute.key)
    value = _validated_value(definition, attribute.value)
    unit = _validated_unit(definition, attribute.unit)
    return HardwareAttribute(key=definition.key, value=value, unit=unit)


def _validated_constraint(component_type: ComponentType, constraint: HardwareConstraint) -> HardwareConstraint:
    definition = _attribute_definition(component_type, constraint.key)
    if constraint.operator in {
        ConstraintOperator.GREATER_OR_EQUAL,
        ConstraintOperator.LESS_OR_EQUAL,
    } and definition.kind not in {AttributeKind.INTEGER, AttributeKind.DECIMAL}:
        raise ValueError("范围比较只能用于数值属性。")
    if constraint.operator in {ConstraintOperator.IN, ConstraintOperator.NOT_IN}:
        if not isinstance(constraint.value, tuple) or not constraint.value:
            raise ValueError("集合比较必须提供非空元组。")
        value: ConstraintValue = tuple(_validated_value(definition, item) for item in constraint.value)
    else:
        if isinstance(constraint.value, tuple):
            raise ValueError("非集合比较只能提供单个值。")
        value = _validated_value(definition, constraint.value)
    return HardwareConstraint(
        key=definition.key,
        operator=constraint.operator,
        value=value,
        unit=_validated_unit(definition, constraint.unit),
    )


def _validated_preference(component_type: ComponentType, preference: HardwarePreference) -> HardwarePreference:
    definition = _attribute_definition(component_type, preference.key)
    if isinstance(preference.desired_value, tuple):
        if not preference.desired_value:
            raise ValueError("偏好值集合不能为空。")
        value: ConstraintValue = tuple(_validated_value(definition, item) for item in preference.desired_value)
    else:
        value = _validated_value(definition, preference.desired_value)
    _validate_budget(preference.max_premium_cents, "偏好可接受溢价")
    return HardwarePreference(
        key=definition.key,
        desired_value=value,
        strength=preference.strength,
        max_premium_cents=preference.max_premium_cents,
    )


def _attribute_definition(component_type: ComponentType, key: str) -> AttributeDefinition:
    definition = ATTRIBUTE_REGISTRY.get(key)
    if definition is None:
        raise ValueError(f"未知硬件属性：{key}")
    if definition.component_type is not component_type:
        raise ValueError(f"硬件属性 {key} 不属于 {component_type.value}。")
    return definition


def _validated_value(definition: AttributeDefinition, value: ScalarValue) -> ScalarValue:
    if definition.kind is AttributeKind.BOOLEAN:
        if type(value) is not bool:
            raise TypeError(f"{definition.key} 必须是布尔值。")
        return value
    if definition.kind is AttributeKind.INTEGER:
        if type(value) is not int or value < 0:
            raise TypeError(f"{definition.key} 必须是非负整数。")
        return value
    if definition.kind is AttributeKind.DECIMAL:
        if type(value) not in {int, float, str}:
            raise TypeError(f"{definition.key} 必须是十进制数。")
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise ValueError(f"{definition.key} 必须是有效十进制数。") from None
        if not number.is_finite() or number < 0:
            raise ValueError(f"{definition.key} 必须是非负有限数。")
        return float(number)
    if type(value) is not str:
        raise TypeError(f"{definition.key} 必须是文本。")
    normalized = " ".join(unicodedata.normalize("NFKC", value).strip().split())
    _validate_text(normalized, definition.key)
    if definition.allowed_values:
        by_casefold = {candidate.casefold(): candidate for candidate in definition.allowed_values}
        canonical = by_casefold.get(normalized.casefold())
        if canonical is None:
            raise ValueError(f"{definition.key} 不接受值 {normalized}。")
        return canonical
    return normalized


def _validated_unit(definition: AttributeDefinition, unit: str | None) -> str | None:
    if definition.unit is None:
        if unit is not None:
            raise ValueError(f"{definition.key} 不接受单位。")
        return None
    if unit is None or unit.casefold() != definition.unit.casefold():
        raise ValueError(f"{definition.key} 的单位必须是 {definition.unit}。")
    return definition.unit


def _validate_text(value: str, label: str) -> None:
    if type(value) is not str or not value.strip() or len(value) > _MAX_TEXT_LENGTH:
        raise ValueError(f"{label} 必须是 1 至 {_MAX_TEXT_LENGTH} 个字符的文本。")


def _validate_budget(value: int | None, label: str) -> None:
    if value is None:
        return
    if type(value) is not int or not 0 <= value <= _MAX_BUDGET_CENTS:
        raise ValueError(f"{label}必须是有效的非负整数分值。")


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
