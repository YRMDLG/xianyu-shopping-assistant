from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from xianyu_shopping_assistant.purchase import (
    ATTRIBUTE_REGISTRY,
    CompatibilityEvidence,
    CompatibilityStatus,
    ComponentType,
    ConstraintOperator,
    DeviceProfile,
    EvidenceConfidence,
    EvidenceSource,
    HardwareAttribute,
    HardwareConstraint,
    HardwarePreference,
    OfferKind,
    PairingConfidence,
    PreferenceStrength,
    PriceConfidence,
    PurchaseCandidate,
    PurchaseGoal,
    PurchaseOptionKind,
    PurchaseOptionStatus,
    attribute_definitions,
    extract_compatibility_evidence,
    generate_purchase_options,
    normalize_offer,
)


def _fa506iv_profile(*, reversed_attributes: bool = False) -> DeviceProfile:
    attributes = (
        HardwareAttribute("memory.generation", "DDR4"),
        HardwareAttribute("memory.form_factor", "so-dimm"),
        HardwareAttribute("memory.jedec_speed_mt_s", 3200, "mt/S"),
        HardwareAttribute("memory.voltage_v", "1.20", "v"),
        HardwareAttribute("memory.ecc", False),
        HardwareAttribute("memory.available_slots", 2),
    )
    return DeviceProfile(
        profile_id="asus-fa506iv-memory",
        display_name="华硕 FA506IV 内存",
        device_model="ASUS TUF Gaming A15 FA506IV",
        component_type=ComponentType.MEMORY,
        attributes=tuple(reversed(attributes)) if reversed_attributes else attributes,
    )


def _memory_goal(*, reversed_constraints: bool = False) -> PurchaseGoal:
    constraints = (
        HardwareConstraint("memory.generation", ConstraintOperator.EQUALS, "DDR4"),
        HardwareConstraint("memory.form_factor", ConstraintOperator.EQUALS, "SO-DIMM"),
        HardwareConstraint("memory.capacity_gb", ConstraintOperator.EQUALS, 16, "GB"),
        HardwareConstraint("memory.jedec_speed_mt_s", ConstraintOperator.GREATER_OR_EQUAL, 3200, "MT/s"),
        HardwareConstraint("memory.voltage_v", ConstraintOperator.EQUALS, 1.2, "V"),
        HardwareConstraint("memory.ecc", ConstraintOperator.EQUALS, False),
    )
    return PurchaseGoal(
        component_type=ComponentType.MEMORY,
        target_quantity=2,
        total_budget_max_cents=60_000,
        hard_constraints=tuple(reversed(constraints)) if reversed_constraints else constraints,
        preferences=(
            HardwarePreference(
                "memory.device_width",
                "x8",
                strength=PreferenceStrength.STRONG,
                max_premium_cents=4_000,
            ),
            HardwarePreference("memory.rank", ("2R", "1R"), strength=PreferenceStrength.WEAK),
        ),
        allowed_option_kinds=(
            PurchaseOptionKind.EXPLICIT_BUNDLE,
            PurchaseOptionKind.SAME_LISTING_QUANTITY,
            PurchaseOptionKind.SAME_SELLER_MULTIPLE,
        ),
    )


def test_registry_contains_memory_storage_and_network_attributes() -> None:
    assert {definition.component_type for definition in ATTRIBUTE_REGISTRY.values()} == set(ComponentType)
    assert "memory.form_factor" in ATTRIBUTE_REGISTRY
    assert "storage.protocol" in ATTRIBUTE_REGISTRY
    assert "network.keying" in ATTRIBUTE_REGISTRY
    assert all(attribute_definitions(component_type) for component_type in ComponentType)


def test_device_profile_normalizes_registered_values_and_identity() -> None:
    first = _fa506iv_profile()
    second = _fa506iv_profile(reversed_attributes=True)

    assert first.attributes == second.attributes
    assert first.canonical_json == second.canonical_json
    assert first.canonical_hash == second.canonical_hash
    assert len(first.canonical_hash) == 64
    assert next(item for item in first.attributes if item.key == "memory.form_factor").value == "SO-DIMM"
    assert next(item for item in first.attributes if item.key == "memory.voltage_v").value == 1.2

    with pytest.raises(FrozenInstanceError):
        first.display_name = "changed"  # type: ignore[misc]


def test_purchase_goal_separates_hard_constraints_from_rank_preferences() -> None:
    goal = _memory_goal()

    assert goal.target_quantity == 2
    assert {constraint.key for constraint in goal.hard_constraints} >= {
        "memory.capacity_gb",
        "memory.form_factor",
        "memory.ecc",
    }
    width = next(preference for preference in goal.preferences if preference.key == "memory.device_width")
    rank = next(preference for preference in goal.preferences if preference.key == "memory.rank")
    assert width.strength.weight == 30
    assert width.max_premium_cents == 4_000
    assert rank.strength.weight == 10
    assert all(constraint.key not in {"memory.rank", "memory.device_width"} for constraint in goal.hard_constraints)


def test_purchase_goal_identity_is_independent_of_input_order() -> None:
    first = _memory_goal()
    second = _memory_goal(reversed_constraints=True)

    assert first.canonical_json == second.canonical_json
    assert first.canonical_hash == second.canonical_hash


@pytest.mark.parametrize(
    "factory",
    [
        lambda: DeviceProfile(
            profile_id="Bad ID",
            display_name="test",
            device_model="test",
            component_type=ComponentType.MEMORY,
            attributes=(HardwareAttribute("memory.ecc", False),),
        ),
        lambda: DeviceProfile(
            profile_id="wrong-component",
            display_name="test",
            device_model="test",
            component_type=ComponentType.MEMORY,
            attributes=(HardwareAttribute("storage.protocol", "NVMe"),),
        ),
        lambda: DeviceProfile(
            profile_id="duplicate",
            display_name="test",
            device_model="test",
            component_type=ComponentType.MEMORY,
            attributes=(HardwareAttribute("memory.ecc", False), HardwareAttribute("memory.ecc", False)),
        ),
        lambda: PurchaseGoal(
            component_type=ComponentType.MEMORY,
            target_quantity=0,
            hard_constraints=(HardwareConstraint("memory.ecc", ConstraintOperator.EQUALS, False),),
        ),
        lambda: PurchaseGoal(
            component_type=ComponentType.MEMORY,
            target_quantity=2,
            hard_constraints=(
                HardwareConstraint("memory.form_factor", ConstraintOperator.GREATER_OR_EQUAL, "SO-DIMM"),
            ),
        ),
        lambda: PurchaseGoal(
            component_type=ComponentType.MEMORY,
            target_quantity=2,
            hard_constraints=(HardwareConstraint("memory.capacity_gb", ConstraintOperator.EQUALS, True, "GB"),),
        ),
    ],
)
def test_profile_and_goal_reject_unknown_or_ambiguous_values(factory: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        assert callable(factory)
        factory()


def test_offer_explicit_bundle_uses_bundle_total_not_page_price_twice() -> None:
    offer = normalize_offer(
        title="三星 DDR4 3200 16GB×2 套条",
        description="两条同料号，320 元整套包邮",
        listed_price_cents=32_000,
        target_quantity=2,
    )

    assert offer.offer_kind is OfferKind.EXPLICIT_BUNDLE
    assert (offer.included_quantity_min, offer.included_quantity_max) == (2, 2)
    assert offer.unit_price_cents == 16_000
    assert (offer.total_price_min_cents, offer.total_price_max_cents) == (32_000, 32_000)
    assert offer.price_confidence is PriceConfidence.EXPLICIT


def test_offer_single_price_can_derive_two_item_total_only_with_quantity_evidence() -> None:
    offer = normalize_offer(
        title="三星 DDR4 3200 16G 笔记本内存",
        description="单条价 160 元，有 2 条同料号，可拍 2 件，包邮",
        listed_price_cents=16_000,
        target_quantity=2,
    )

    assert offer.offer_kind is OfferKind.MULTI_QUANTITY
    assert offer.available_quantity == 2
    assert offer.included_quantity_min == 2
    assert offer.unit_price_cents == 16_000
    assert (offer.total_price_min_cents, offer.total_price_max_cents) == (32_000, 32_000)
    assert offer.price_confidence is PriceConfidence.DERIVED


def test_offer_variant_add_on_requires_explicit_target_variant_price() -> None:
    known = normalize_offer(
        title="笔记本内存多规格可选",
        description="页面为起步价，16G 规格加价 50 元，库存 2 条，包邮",
        listed_price_cents=10_000,
        target_quantity=2,
    )
    unknown = normalize_offer(
        title="笔记本内存多规格可选",
        description="页面为最低规格价格，具体咨询",
        listed_price_cents=1_000,
        target_quantity=2,
    )

    assert known.offer_kind is OfferKind.VARIANT_STARTING_PRICE
    assert known.unit_price_cents == 15_000
    assert (known.total_price_min_cents, known.total_price_max_cents) == (30_000, 30_000)
    assert known.price_confidence is PriceConfidence.DERIVED
    assert unknown.offer_kind is OfferKind.VARIANT_STARTING_PRICE
    assert unknown.unit_price_cents is None
    assert unknown.total_price_min_cents is None
    assert unknown.total_price_max_cents is None
    assert unknown.price_confidence is PriceConfidence.UNCERTAIN


def test_offer_random_fulfillment_is_never_promoted_to_exact_pairing_price() -> None:
    offer = normalize_offer(
        title="DDR4 3200 16G 单条",
        description="同容量随机发货，不挑颗粒和料号，包邮",
        listed_price_cents=12_000,
        target_quantity=2,
        available_quantity=10,
    )

    assert offer.offer_kind is OfferKind.RANDOM_FULFILLMENT
    assert offer.price_confidence is PriceConfidence.UNCERTAIN
    assert offer.included_quantity_min == 1
    assert any("随机发货" in evidence for evidence in offer.evidence)


def test_offer_unknown_quantity_does_not_treat_page_minimum_as_total() -> None:
    offer = normalize_offer(
        title="三星 DDR4 3200 16G 笔记本内存",
        description="成色见图，运费 12.5 元",
        listed_price_cents=15_000,
        target_quantity=2,
    )

    assert offer.offer_kind is OfferKind.UNKNOWN
    assert offer.shipping_cents == 1_250
    assert offer.unit_price_cents is None
    assert offer.total_price_min_cents is None
    assert offer.total_price_max_cents is None
    assert offer.price_confidence is PriceConfidence.UNCERTAIN


def test_offer_known_product_price_with_unknown_shipping_has_open_upper_bound() -> None:
    offer = normalize_offer(
        title="海力士 DDR4 3200 16G 单条",
        listed_price_cents=14_000,
        target_quantity=1,
    )

    assert offer.offer_kind is OfferKind.SINGLE_UNIT
    assert offer.total_price_min_cents == 14_000
    assert offer.total_price_max_cents is None
    assert any("运费未知" in evidence for evidence in offer.evidence)


def test_memory_detail_text_extracts_explicit_fa506iv_compatibility_and_two_labels() -> None:
    evidence = extract_compatibility_evidence(
        ComponentType.MEMORY,
        title="三星 DDR4 3200 16GB×2 SO-DIMM 套条",
        description=("1.2V Non-ECC，2Rx8。完整料号: M471A2G43AB2-CWE；完整料号: M471A2G43AB2-CWE，两根标签均可见。"),
    )
    by_key = {item.attribute_key: item for item in evidence}

    assert by_key["memory.generation"].value == "DDR4"
    assert by_key["memory.form_factor"].value == "SO-DIMM"
    assert by_key["memory.capacity_gb"].value == 16
    assert by_key["memory.jedec_speed_mt_s"].value == 3200
    assert by_key["memory.voltage_v"].value == 1.2
    assert by_key["memory.ecc"].value is False
    assert by_key["memory.rank"].value == "2R"
    assert by_key["memory.device_width"].value == "x8"
    assert by_key["memory.part_number"].value == (
        "M471A2G43AB2-CWE",
        "M471A2G43AB2-CWE",
    )


def test_memory_detail_text_marks_conflicting_form_factor_as_incompatible_evidence() -> None:
    evidence = extract_compatibility_evidence(
        ComponentType.MEMORY,
        title="DDR4 3200 16G SO-DIMM 笔记本内存",
        description="卖家同时写了台式机 DIMM，请按标签人工确认。",
    )
    form_factor = next(item for item in evidence if item.attribute_key == "memory.form_factor")

    assert form_factor.value == ("SO-DIMM", "DIMM")
    assert form_factor.conflict is True


def _memory_compatibility_evidence(
    *,
    part_numbers: tuple[str, ...] = (),
    form_factor: str = "SO-DIMM",
    rank: str = "1R",
    width: str = "x8",
) -> tuple[CompatibilityEvidence, ...]:
    values: list[tuple[str, object, str]] = [
        ("memory.generation", "DDR4", "标签显示 DDR4"),
        ("memory.form_factor", form_factor, f"标签与外形显示 {form_factor}"),
        ("memory.capacity_gb", 16, "标签显示 16GB"),
        ("memory.jedec_speed_mt_s", 3200, "标签显示 DDR4-3200"),
        ("memory.voltage_v", 1.2, "规格页显示 1.2V"),
        ("memory.ecc", False, "规格页显示 Non-ECC"),
        ("memory.rank", rank, f"标签显示 {rank}"),
        ("memory.device_width", width, f"料号资料显示 {width}"),
    ]
    evidence = [
        CompatibilityEvidence(
            attribute_key=key,
            value=value,  # type: ignore[arg-type]
            source=EvidenceSource.IMAGE,
            confidence=EvidenceConfidence.EXPLICIT,
            evidence_text=text,
        )
        for key, value, text in values
    ]
    if part_numbers:
        evidence.append(
            CompatibilityEvidence(
                attribute_key="memory.part_number",
                value=part_numbers,
                source=EvidenceSource.IMAGE,
                confidence=EvidenceConfidence.EXPLICIT,
                evidence_text="标签完整料号可见",
            )
        )
    return tuple(evidence)


def _same_listing_candidate(
    item_id: str,
    *,
    price_cents: int,
    part_number: str | None,
    random_fulfillment: bool = False,
    form_factor: str = "SO-DIMM",
    rank: str = "1R",
) -> PurchaseCandidate:
    description = "单条价，有 2 条可拍，包邮"
    if random_fulfillment:
        description += "，料号随机发货"
    offer = normalize_offer(
        title="三星 DDR4 3200 16G 笔记本内存",
        description=description,
        listed_price_cents=price_cents,
        target_quantity=2,
        seller_id=f"seller-{item_id}",
        part_number=part_number,
    )
    return PurchaseCandidate(
        item_id=item_id,
        offer=offer,
        compatibility_evidence=_memory_compatibility_evidence(form_factor=form_factor, rank=rank),
        item_score=80.0,
    )


def test_fa506iv_compatibility_and_same_listing_option_are_complete() -> None:
    options = generate_purchase_options(
        _memory_goal(),
        (
            _same_listing_candidate(
                "fa506iv-compatible",
                price_cents=16_000,
                part_number="M471A2G43AB2-CWE",
            ),
        ),
    )

    assert len(options) == 1
    option = options[0]
    assert option.status is PurchaseOptionStatus.COMPLETE
    assert option.compatibility_status is CompatibilityStatus.PASS
    assert option.pairing_confidence is PairingConfidence.EXACT
    assert option.option_kind is PurchaseOptionKind.SAME_LISTING_QUANTITY
    assert (option.total_price_min_cents, option.total_price_max_cents) == (32_000, 32_000)
    assert option.items[0].quantity == 1


def test_compatibility_failure_cannot_be_rescued_by_high_item_score() -> None:
    incompatible = _same_listing_candidate(
        "desktop-dimm",
        price_cents=10_000,
        part_number="M378A2K43CB1-CWE",
        form_factor="DIMM",
    )
    incompatible = PurchaseCandidate(
        item_id=incompatible.item_id,
        offer=incompatible.offer,
        compatibility_evidence=incompatible.compatibility_evidence,
        item_score=10_000.0,
    )

    option = generate_purchase_options(_memory_goal(), (incompatible,))[0]

    assert option.status is PurchaseOptionStatus.REJECTED
    assert option.compatibility_status is CompatibilityStatus.FAIL


def test_option_missing_part_number_or_random_fulfillment_stays_conditional() -> None:
    missing = generate_purchase_options(
        _memory_goal(),
        (_same_listing_candidate("missing-part", price_cents=15_000, part_number=None),),
    )[0]
    random = generate_purchase_options(
        _memory_goal(),
        (
            _same_listing_candidate(
                "random-part",
                price_cents=12_000,
                part_number="M471A2G43AB2-CWE",
                random_fulfillment=True,
            ),
        ),
    )[0]

    assert missing.status is PurchaseOptionStatus.CONDITIONAL
    assert missing.pairing_confidence is PairingConfidence.UNKNOWN
    assert random.status is PurchaseOptionStatus.CONDITIONAL
    assert random.pairing_confidence is PairingConfidence.UNKNOWN


def test_option_explicit_bundle_requires_each_module_part_number() -> None:
    offer = normalize_offer(
        title="三星 DDR4 3200 16GB×2 套条",
        description="两条打包，包邮",
        listed_price_cents=31_000,
        target_quantity=2,
        seller_id="bundle-seller",
    )
    complete = PurchaseCandidate(
        item_id="bundle-complete",
        offer=offer,
        compatibility_evidence=_memory_compatibility_evidence(part_numbers=("M471A2G43AB2-CWE", "M471A2G43AB2-CWE")),
    )
    conditional = PurchaseCandidate(
        item_id="bundle-conditional",
        offer=offer,
        compatibility_evidence=_memory_compatibility_evidence(part_numbers=("M471A2G43AB2-CWE",)),
    )

    options = generate_purchase_options(_memory_goal(), (complete, conditional))
    by_item = {option.items[0].item_id: option for option in options}

    assert by_item["bundle-complete"].status is PurchaseOptionStatus.COMPLETE
    assert by_item["bundle-conditional"].status is PurchaseOptionStatus.CONDITIONAL


def test_option_same_seller_mismatched_part_numbers_is_rejected() -> None:
    def candidate(item_id: str, part_number: str) -> PurchaseCandidate:
        return PurchaseCandidate(
            item_id=item_id,
            offer=normalize_offer(
                title="三星 DDR4 3200 16G 单条",
                description="单条出售，包邮",
                listed_price_cents=15_000,
                target_quantity=2,
                seller_id="same-seller",
                part_number=part_number,
            ),
            compatibility_evidence=_memory_compatibility_evidence(),
        )

    option = generate_purchase_options(
        _memory_goal(),
        (candidate("memory-a", "M471A2G43AB2-CWE"), candidate("memory-b", "HMA82GS6DJR8N-XN")),
    )[0]

    assert option.option_kind is PurchaseOptionKind.SAME_SELLER_MULTIPLE
    assert option.status is PurchaseOptionStatus.REJECTED
    assert any("料号不一致" in evidence for evidence in option.evidence)


def test_option_cross_seller_exact_part_is_low_priority_conditional() -> None:
    goal = PurchaseGoal(
        component_type=ComponentType.MEMORY,
        target_quantity=2,
        hard_constraints=_memory_goal().hard_constraints,
        allowed_option_kinds=(PurchaseOptionKind.CROSS_SELLER_MATCH,),
    )

    def candidate(item_id: str, seller_id: str) -> PurchaseCandidate:
        return PurchaseCandidate(
            item_id=item_id,
            offer=normalize_offer(
                title="三星 DDR4 3200 16G 单条",
                description="单条出售，包邮",
                listed_price_cents=15_000,
                target_quantity=2,
                seller_id=seller_id,
                part_number="M471A2G43AB2-CWE",
            ),
            compatibility_evidence=_memory_compatibility_evidence(),
        )

    option = generate_purchase_options(goal, (candidate("a", "seller-a"), candidate("b", "seller-b")))[0]

    assert option.option_kind is PurchaseOptionKind.CROSS_SELLER_MATCH
    assert option.status is PurchaseOptionStatus.CONDITIONAL
    assert option.pairing_confidence is PairingConfidence.LIKELY


def test_option_2rx8_preference_only_scores_within_price_premium() -> None:
    base_goal = _memory_goal()
    goal = PurchaseGoal(
        component_type=base_goal.component_type,
        target_quantity=base_goal.target_quantity,
        hard_constraints=base_goal.hard_constraints,
        preferences=(
            HardwarePreference(
                "memory.rank",
                "2R",
                strength=PreferenceStrength.STRONG,
                max_premium_cents=2_000,
            ),
        ),
        allowed_option_kinds=(PurchaseOptionKind.SAME_LISTING_QUANTITY,),
    )
    cheap_1rx8 = _same_listing_candidate("cheap-1rx8", price_cents=15_000, part_number="PART-A", rank="1R")
    expensive_2rx8 = _same_listing_candidate(
        "expensive-2rx8",
        price_cents=16_500,
        part_number="PART-B",
        rank="2R",
    )

    options = generate_purchase_options(goal, (cheap_1rx8, expensive_2rx8))

    assert options[0].items[0].item_id == "cheap-1rx8"
    expensive = next(option for option in options if option.items[0].item_id == "expensive-2rx8")
    assert not any("memory.rank" in evidence and "加分" in evidence for evidence in expensive.evidence)
