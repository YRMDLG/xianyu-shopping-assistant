from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import yaml

from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.service import (
    AvailabilityEvidenceOutput,
    CandidateDetailOutput,
    CandidateDetailsOutput,
    CandidateEnrichmentOutput,
    CandidateImagesOutput,
    CandidatePageOutput,
    CandidateSummaryOutput,
    DeviceProfilePageOutput,
    FirstPageSnapshotOutput,
    PlatformNavigationCountsOutput,
    PreviewResearchOutput,
    ProvisionalPreviewOutput,
    PurchaseGoalDefinitionOutput,
    PurchaseOptionPageOutput,
    ResearchJobPageOutput,
    ResearchProgressOutput,
    ResearchReportOutput,
    ResearchRequestOutput,
    SelectionProfileOutput,
)

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "plugin" / "xianyu-shopping-assistant" / "skills" / "xianyu-buying-assistant"
SKILL_PATH = SKILL_DIR / "SKILL.md"
AGENT_METADATA_PATH = SKILL_DIR / "agents" / "openai.yaml"
MANIFEST_PATH = ROOT / "generated" / "tool_manifest.json"
SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
TOOL_NAME_PATTERN = re.compile(r"\bxianyu_[a-z0-9_]+\b")
SKILL_ROLLING_SHORTLIST_LIMIT = 20
SKILL_CANDIDATE_PAGE_LIMIT = 50
SKILL_DETAIL_BATCH_LIMIT = 10


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict), f"{path} 必须包含 YAML 对象"
    return cast(dict[str, Any], payload)


def _load_skill() -> tuple[dict[str, Any], str]:
    raw = SKILL_PATH.read_text(encoding="utf-8")
    assert raw.startswith("---\n"), "SKILL.md 必须以 YAML frontmatter 开始"
    parts = raw.split("---", 2)
    assert len(parts) == 3 and not parts[0].strip(), "SKILL.md frontmatter 分隔符无效"
    frontmatter = yaml.safe_load(parts[1])
    assert isinstance(frontmatter, dict), "SKILL.md frontmatter 必须是 YAML 对象"
    body = parts[2].strip()
    assert body, "SKILL.md 正文不能为空"
    return cast(dict[str, Any], frontmatter), body


def _load_manifest_tools() -> tuple[str, dict[str, dict[str, Any]]]:
    raw_manifest: object = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw_manifest, dict)
    manifest = cast(dict[str, object], raw_manifest)
    server = manifest.get("server")
    raw_tools = manifest.get("tools")
    assert isinstance(server, str)
    assert isinstance(raw_tools, list)
    tools: dict[str, dict[str, Any]] = {}
    for raw_tool_value in cast(list[object], raw_tools):
        assert isinstance(raw_tool_value, dict)
        raw_tool = cast(dict[str, object], raw_tool_value)
        name = raw_tool.get("name")
        assert isinstance(name, str)
        tools[name] = cast(dict[str, Any], raw_tool)
    return server, tools


def _input_properties(tool: dict[str, Any]) -> dict[str, dict[str, Any]]:
    schema_value: object = tool.get("inputSchema")
    assert isinstance(schema_value, dict)
    schema = cast(dict[str, object], schema_value)
    properties = schema.get("properties")
    assert isinstance(properties, dict)
    return cast(dict[str, dict[str, Any]], properties)


def _contexts(body: str, literal: str, *, radius: int = 3) -> str:
    lines = body.splitlines()
    indexes = [index for index, line in enumerate(lines) if literal in line]
    assert indexes, f"Skill 缺少 {literal}"
    selected: list[str] = []
    for index in indexes:
        selected.extend(lines[max(0, index - radius) : min(len(lines), index + radius + 1)])
    return "\n".join(selected)


def _state_line(body: str, state: str) -> str:
    marker = f"`{state}`"
    matches = [line for line in body.splitlines() if marker in line]
    assert matches, f"状态机缺少 {marker} 分支"
    return " ".join(matches)


def _assert_parameter_limit(context: str, parameter: str, limit: int) -> None:
    index = context.find(parameter)
    assert index >= 0, f"调用说明缺少参数 {parameter}"
    local = context[max(0, index - 100) : index + 180]
    compact = re.sub(r"\s+", " ", local)
    limit_before = rf"(?:最多|至多|不超过|上限|<=|≤|maxItems)\D{{0,20}}{limit}\D{{0,80}}{re.escape(parameter)}"
    limit_after = rf"{re.escape(parameter)}\D{{0,80}}(?:最多|至多|不超过|上限|<=|≤|maxItems|=)\D{{0,20}}{limit}"
    assert re.search(limit_before, compact) or re.search(limit_after, compact), (
        f"{parameter} 必须明确绑定上限 {limit}，不能只在远处出现一个无归属数字"
    )


def test_skill_metadata_is_legal_and_supports_implicit_domain_triggering() -> None:
    frontmatter, _ = _load_skill()
    agent_metadata = _load_yaml_mapping(AGENT_METADATA_PATH)
    server, _ = _load_manifest_tools()

    assert set(frontmatter) == {"name", "description"}
    name = frontmatter["name"]
    description = frontmatter["description"]
    assert isinstance(name, str) and SKILL_NAME_PATTERN.fullmatch(name)
    assert len(name) < 64
    assert name == SKILL_DIR.name
    assert isinstance(description, str) and 40 <= len(description) <= 500
    assert "闲鱼" in description
    assert any(trigger in description for trigger in ("选品", "比价", "购买建议"))
    assert any(trigger in description for trigger in ("关键词找货", "二手行情", "卖家可信度"))

    assert set(agent_metadata) == {"interface", "dependencies", "policy"}
    interface_value: object = agent_metadata["interface"]
    dependencies_value: object = agent_metadata["dependencies"]
    policy = agent_metadata["policy"]
    assert isinstance(interface_value, dict)
    interface = cast(dict[str, object], interface_value)
    assert {
        "display_name",
        "short_description",
        "default_prompt",
    } <= set(interface)
    assert set(interface) <= {
        "display_name",
        "short_description",
        "default_prompt",
        "icon_small",
        "icon_large",
        "brand_color",
    }
    short_description = interface["short_description"]
    default_prompt = interface["default_prompt"]
    assert isinstance(short_description, str)
    assert isinstance(default_prompt, str)
    assert 25 <= len(short_description) <= 64
    assert f"${name}" in default_prompt
    assert policy == {"allow_implicit_invocation": True}

    assert isinstance(dependencies_value, dict)
    dependencies = cast(dict[str, object], dependencies_value)
    assert set(dependencies) == {"tools"}
    dependency_tools_value = dependencies["tools"]
    assert isinstance(dependency_tools_value, list)
    dependency_tools = cast(list[object], dependency_tools_value)
    assert isinstance(dependency_tools, list) and len(dependency_tools) == 1
    dependency_value = dependency_tools[0]
    assert isinstance(dependency_value, dict)
    dependency = cast(dict[str, object], dependency_value)
    dependency_description = dependency["description"]
    assert dependency == {
        "type": "mcp",
        "value": server,
        "description": dependency_description,
        "transport": "stdio",
    }
    assert isinstance(dependency_description, str) and len(dependency_description.strip()) >= 10


def test_skill_calibration_distinguishes_natural_request_and_explicit_keyword() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    preview_properties = _input_properties(tools["xianyu_preview_research"])
    start_properties = _input_properties(tools["xianyu_start_research"])
    original = start_properties["original_keyword"]
    alias = start_properties["alias_keyword"]

    assert {
        "xianyu_upsert_device_profile",
        "xianyu_list_device_profiles",
        "xianyu_preview_research",
        "xianyu_list_purchase_options",
    } <= set(tools)
    assert {
        "draft_id",
        "request_text",
        "keyword",
        "explicit_keyword",
        "device_profile_id",
        "purchase_goal",
    } == set(preview_properties)
    assert {"original_keyword", "alias_keyword"} <= set(start_properties)
    assert not {"keywords", "keyword_3"} & set(start_properties)
    example = original.get("example")
    assert isinstance(example, str) and example
    assert example in body, "Skill 必须保留 manifest 中的显式关键词示例"

    request_context = _contexts(body, "request_text", radius=4)
    assert all(term in request_context for term in ("自然语言需求", "不是搜索关键词", "不能把整句"))
    explicit_context = _contexts(body, "explicit_keyword", radius=4)
    assert all(term in explicit_context for term in ("用户明确", "逐字", "第一次", "keyword"))
    assert "不得改" in explicit_context
    assert any(term in explicit_context for term in ("不能把整句", "不得因为", "误标"))

    accepted_context = _contexts(body, "第一个通过校准的关键词", radius=3)
    assert "original_keyword" in accepted_context
    assert all(term in accepted_context for term in ("自然语言原句", "被拒绝", "不得"))

    alias_context = _contexts(body, "alias_keyword", radius=2)
    assert alias.get("type") == ["string", "null"]
    assert any(term in alias_context for term in ("最多一个", "至多一个", "最多 1 个", "至多 1 个"))
    assert any(term in alias_context for term in ("不得替代", "不能替代", "不替代"))


def test_skill_calibration_rejects_16x2_and_reuses_accepted_first_page() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    preview_properties = _input_properties(tools["xianyu_preview_research"])
    start_properties = _input_properties(tools["xianyu_start_research"])

    assert {"draft_id", "purchase_goal"} <= set(start_properties)
    assert PreviewResearchOutput.model_fields.keys() >= {
        "calibration",
        "current_probe",
        "purchase_goal",
        "device_profile_id",
    }
    preview_context = _contexts(body, "xianyu_preview_research", radius=5)
    assert all(term in preview_context for term in ("新草稿", "继续同一草稿", "draft_id", "current_probe.status"))
    assert all(term in preview_context for term in ("最多自动修正两次", "最多三次", "16X2", "台式机条"))
    assert all(term in preview_context for term in ("DDR4 3200 16G 笔记本内存", "错误词继续翻页"))
    assert all(term in preview_context for term in ("第一页", "直接复用", "新增导航必须为 0"))
    assert preview_properties["explicit_keyword"]["type"] == ["string", "null"]

    start_context = _contexts(body, "不得省略 `draft_id`/`purchase_goal`", radius=3)
    assert all(term in start_context for term in ("逐字段完全一致", "original_keyword", "第一个通过"))
    assert "绕过校准" in start_context


def test_skill_purchase_goal_maps_fa506iv_memory_requirements() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    list_profile_properties = _input_properties(tools["xianyu_list_device_profiles"])
    upsert_properties = _input_properties(tools["xianyu_upsert_device_profile"])
    preview_goal = _input_properties(tools["xianyu_preview_research"])["purchase_goal"]

    assert list_profile_properties["limit"]["maximum"] == 100
    assert upsert_properties["confirm"]["const"] is True
    assert preview_goal["type"] == ["object", "null"]
    assert set(PurchaseGoalDefinitionOutput.model_fields) == {
        "component_type",
        "target_quantity",
        "total_budget_min",
        "total_budget_max",
        "hard_constraints",
        "preferences",
        "allowed_option_kinds",
    }
    assert set(DeviceProfilePageOutput.model_fields) == {"items", "total", "truncated"}

    profile_context = _contexts(body, "xianyu_list_device_profiles", radius=4)
    assert all(term in profile_context for term in ("component_type", "limit=50", "用户已确认", "明确确认"))
    assert all(term in profile_context for term in ("xianyu_upsert_device_profile", "confirm=true", "不得把", "推断"))

    goal_context = _contexts(body, "FA506IV", radius=4)
    for literal in (
        "component_type=memory",
        "target_quantity=2",
        "memory.generation=DDR4",
        "memory.form_factor=SO-DIMM",
        "memory.capacity_gb=16",
        "memory.jedec_speed_mt_s=3200",
        "memory.voltage_v=1.2",
        "memory.ecc=false",
        "16GB × 2",
        "总计 32GB",
    ):
        assert literal in goal_context
    assert all(term in goal_context for term in ("memory.device_width=x8", "memory.rank=2R", "max_premium"))
    assert all(term in goal_context for term in ("弱偏好", "不能成为绝对硬条件"))


def test_skill_purchase_options_scan_every_page_and_use_total_price() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    properties = _input_properties(tools["xianyu_list_purchase_options"])

    assert properties["limit"]["maximum"] == 20
    assert properties["statuses"]["default"] == ["complete", "conditional"]
    assert set(PurchaseOptionPageOutput.model_fields) == {
        "job_id",
        "snapshot_revision",
        "items",
        "price_basis",
        "quantity_evidence",
        "compatibility_matrix",
        "next_cursor",
        "has_more",
        "total",
    }

    option_context = _contexts(body, "xianyu_list_purchase_options", radius=7)
    assert all(term in option_context for term in ("cursor=null", "limit=20", "complete", "conditional"))
    assert all(term in option_context for term in ("has_more=true", "next_cursor", "has_more=false", "total"))
    assert all(term in option_context for term in ("不得在第一页", "提前停止", "全部方案"))
    assert all(term in option_context for term in ("price_basis", "quantity_evidence", "compatibility_matrix"))

    price_context = _contexts(body, "页面最低单条价", radius=4)
    assert all(term in price_context for term in ("items[].quantity", "真实总价", "两根", "32GB"))
    assert all(term in price_context for term in ("total_price_min", "total_price_max", "目标数量"))


def test_skill_compatibility_never_promotes_unknown_pairing_or_single_stick() -> None:
    _, body = _load_skill()

    direct_context = _contexts(body, "status=complete", radius=6)
    assert all(
        term in direct_context
        for term in (
            "compatibility_status=pass",
            "quantity_evidence",
            "total_price_min",
            "total_price_max",
            "完整料号",
            "pairing_confidence=exact",
        )
    )
    assert all(term in direct_context for term in ("status=conditional", "兼容性 `unknown`", "随机发货"))
    assert all(term in direct_context for term in ("数量不能闭包", "配对证据不足", "只能作为条件备选"))

    output_context = body.split("## 7. 给出 0–3 个购买建议", 1)[1]
    assert all(term in output_context for term in ("单条商品", "单条页面价", "不能冒充", "两条/32GB"))
    assert all(term in output_context for term in ("conditional", "条件备选", "不能混入直接推荐排名"))


def test_skill_purchase_can_recommend_zero_or_new_instead_of_padding() -> None:
    _, body = _load_skill()
    output_context = body.split("## 7. 给出 0–3 个购买建议", 1)[1]

    assert all(term in output_context for term in ("最多 3 个完整购买方案", "不凑数", "推荐 0 个"))
    assert all(term in output_context for term in ("建议购买全新", "可靠", "不得自行编造价差"))
    assert all(
        term in output_context
        for term in (
            "option_kind",
            "组成商品",
            "每项购买数量",
            "真实 `total_price_min`/`total_price_max`",
            "兼容性矩阵",
        )
    )


def test_skill_structures_every_executable_qualification_or_ranking_requirement() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    start_properties = _input_properties(tools["xianyu_start_research"])
    request_section = body.split("## 1. 形成研究请求", 1)[1].split("## 2.", 1)[0]

    research_fields = {
        "min_price",
        "max_price",
        "region",
        "condition_terms",
        "include_terms",
        "exclude_terms",
    }
    profile_fields = {
        "min_price",
        "max_price",
        "condition_terms",
        "defect_terms",
        "accepted_credit_levels",
        "gift_terms",
    }
    assert research_fields | {"selection_profile"} <= set(start_properties)
    profile_schema = start_properties["selection_profile"]
    assert profile_schema["type"] == ["object", "null"]
    assert profile_schema["additionalProperties"] is False
    assert profile_fields <= set(profile_schema["properties"])
    assert all(f"`{field}`" in request_section for field in research_fields)
    assert all(f"selection_profile.{field}" in request_section for field in profile_fields)
    assert all(term in request_section for term in ("候选资格", "排序", "结构化"))
    assert all(example in request_section for example in ("2000", "2500", "95 新", "磕碰", "良好", "键盘"))
    assert all(term in request_section for term in ("普通 `include_terms` 不是赠品词", "赠品只加分"))
    assert all(term in request_section for term in ("近似预算", "硬价格门槛", "异常低价风险"))
    assert "selection_profile.min_price=null" in request_section
    assert "selection_profile.max_price=2500" in request_section
    assert "低于 2000 不考虑" in request_section
    assert {"revision", "profile_hash", "source", "profile"} <= SelectionProfileOutput.model_fields.keys()

    requirement_context = _contexts(request_section, "`requirement`", radius=3)
    assert all(term in requirement_context for term in ("无法可靠映射", "人工", "不参与自动候选资格判断"))
    assert any(term in requirement_context for term in ("不保证", "不得声称"))
    assert any(term in requirement_context for term in ("完整数据集", "全部候选"))


def test_skill_keeps_selection_profile_independent_from_request_identity_and_navigation() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    start_properties = _input_properties(tools["xianyu_start_research"])

    profile_schema = start_properties["selection_profile"]
    assert "独立" in profile_schema["description"]
    assert any(term in profile_schema["description"] for term in ("不新增平台导航", "不产生平台导航"))
    update_context = _contexts(body, "给现有任务补充选品标准", radius=3)
    assert all(term in update_context for term in ("research_request", "逐字段原样", "selection_profile"))
    assert all(term in update_context for term in ("job_id", "request_fingerprint", "平台导航计数不变"))
    assert all(term in update_context for term in ("profile_hash", "revision"))


def test_skill_state_machine_covers_every_service_state_with_explicit_safe_branches() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    states_schema = _input_properties(tools["xianyu_list_research_jobs"])["states"]
    manifest_states = states_schema["items"]["enum"]
    service_states = [state.value for state in TaskState]

    assert "state" in ResearchProgressOutput.model_fields
    assert manifest_states == service_states
    state_lines = {state: _state_line(body, state) for state in service_states}

    for state in ("queued", "collecting_search", "collecting_details"):
        assert "heartbeat" in state_lines[state]
        assert "10 分钟" in state_lines[state]
        assert "v02.next_effective_check_at" in state_lines[state]

    waiting = state_lines["waiting_budget"]
    assert {"resume_at", "counts"} <= ResearchProgressOutput.model_fields.keys()
    assert "resume_at" in waiting and "counts" in waiting
    assert any(term in waiting for term in ("不创建重复任务", "不得创建重复任务", "不新建任务"))

    awaiting = state_lines["awaiting_shortlist"]
    assert "xianyu_list_candidates" in awaiting
    assert all(term in awaiting for term in ("projection", "scan", "50", "全部紧凑候选", "滚动短名单", "20"))
    assert "扫描证明" in awaiting and "计数闭包" in awaiting

    enriching = state_lines["enriching"]
    assert "heartbeat" in enriching
    assert "shortlist" in enriching
    assert "10 分钟" in enriching

    for state in ("completed", "partial"):
        assert "xianyu_get_research_report" in state_lines[state]
        assert "删除" in state_lines[state] and "heartbeat" in state_lines[state]
    assert any(term in state_lines["partial"] for term in ("有限推荐", "部分覆盖", "覆盖不足"))

    paused_login = state_lines["paused_login"]
    assert "登录" in paused_login and "删除" in paused_login and "heartbeat" in paused_login
    paused_risk = state_lines["paused_risk"]
    assert "删除" in paused_risk and any(term in paused_risk for term in ("不绕过", "禁止绕过", "不得解除"))
    for state in ("failed", "cancelled"):
        assert "删除" in state_lines[state] and "heartbeat" in state_lines[state]
        assert any(term in state_lines[state] for term in ("不推荐", "不得推荐", "不读取报告", "不得读取报告"))


def test_skill_emits_only_a_bounded_provisional_preview_then_keeps_polling_long_tail() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    candidate_properties = _input_properties(tools["xianyu_list_candidates"])
    detail_properties = _input_properties(tools["xianyu_get_candidate_details"])

    assert candidate_properties["analysis_scope"]["enum"] == ["final", "provisional"]
    assert candidate_properties["analysis_scope"]["default"] == "final"
    assert detail_properties["analysis_scope"]["enum"] == ["final", "provisional"]
    assert detail_properties["analysis_scope"]["default"] == "final"
    assert "analysis_scope" in CandidatePageOutput.model_fields
    assert "analysis_scope" in CandidateDetailsOutput.model_fields
    assert "provisional_preview" in ResearchProgressOutput.model_fields
    assert set(ProvisionalPreviewOutput.model_fields) == {
        "ready",
        "minimum_details",
        "target_details",
        "preference_ready_candidates",
        "attempted_details",
        "successful_details",
        "remaining_details",
    }

    context = _contexts(body, "暂定预览读取门槛", radius=14)
    assert all(state in context for state in ("collecting_details", "waiting_budget"))
    assert all(
        field in context
        for field in (
            "ready",
            "minimum_details",
            "target_details",
            "preference_ready_candidates",
            "attempted_details",
            "successful_details",
            "remaining_details",
        )
    )
    assert all(term in context for term in ("详情预算", "minimum_details=8", "target_details=10", "至少 1 个"))
    assert all(term in context for term in ("preference_ready_candidates >= 3", "10 次兜底", "终结"))
    compact = re.sub(r"[\s`]+", "", context)
    assert (
        'xianyu_list_candidates(job_id,analysis_scope="provisional",cursor=null,limit=20,'
        'relevance="all",order_by="frontier",projection="summary")'
    ) in compact
    assert all(term in context for term in ("cursor=null", "limit<=20", "excluded"))
    assert all(term in context for term in ("CandidatePage.analysis_scope=provisional", "零平台导航"))

    detail_context = _contexts(body, "CandidateDetailsResult.analysis_scope=provisional", radius=7)
    assert "xianyu_get_candidate_details" in detail_context
    _assert_parameter_limit(detail_context, "candidate_ids", SKILL_DETAIL_BATCH_LIMIT)
    assert all(
        term in detail_context
        for term in (
            "snapshot_revision",
            "detail_status=succeeded",
            "score",
            "rank_position",
            "本地缓存",
            "不补抓",
            "零平台导航",
        )
    )
    assert all(
        term in detail_context for term in ("不补卖家", "不读图片", "不刷新在售", "不提交 `xianyu_enrich_candidates`")
    )

    output_context = _contexts(body, "条件建议", radius=8)
    assert "暂定" in output_context
    assert all(term in output_context for term in ("attempted_details", "successful_details", "remaining_details"))
    assert all(term in output_context for term in ("样本", "不是正式推荐", "不能声称全量"))
    assert all(term in output_context for term in ("update", "heartbeat", "companion", "长尾"))
    assert all(term in output_context for term in ("零持久评分", "零持久排名", "零扫描证明", "零短名单"))


def test_skill_exposes_first_page_snapshot_once_without_calling_candidate_tools() -> None:
    _, body = _load_skill()

    assert "first_page_snapshot" in ResearchProgressOutput.model_fields
    assert set(FirstPageSnapshotOutput.model_fields) == {
        "ready",
        "keyword",
        "captured_at",
        "source",
        "coverage",
        "raw_items",
        "parsed_items",
        "retained_items",
        "excluded_items",
        "price_statistics",
        "top_items",
        "limitations",
    }
    context = _contexts(body, "首屏市场快照", radius=8)
    assert all(term in context for term in ("collecting_search", "waiting_budget", "first_page_snapshot.ready=true"))
    assert all(
        term in context for term in ("每个任务最多展示一次", "原始关键词第一页", "不调用 `xianyu_list_candidates`")
    )
    assert all(term in context for term in ("未核验", "不是购买建议", "后续检查"))
    assert all(term in context for term in ("raw_items", "retained_items", "excluded_items", "price_statistics"))


def test_skill_followup_uses_one_zero_wait_progress_read_per_wakeup() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()

    wakeup_context = _contexts(body, "每次 heartbeat 唤醒只调用一次", radius=5)
    compact = re.sub(r"[\s`]+", "", wakeup_context)
    assert "xianyu_get_research_progress(job_id,wait_seconds=0)" in compact
    assert all(term in wakeup_context for term in ("不使用 60 秒长轮询", "不得忙轮询", "同一 automation"))
    assert all(term in wakeup_context for term in ("绝不再 create 第二个", "相同 revision", "不重复发送"))
    assert "wait_seconds=60" not in re.sub(r"[\s`]+", "", body)

    progress_fields = ResearchProgressOutput.model_fields
    progress_properties = _input_properties(tools["xianyu_get_research_progress"])
    assert "revision" in progress_fields
    assert progress_properties["after_revision"]["minimum"] == 0
    assert progress_properties["wait_seconds"]["minimum"] == 0
    assert progress_properties["wait_seconds"]["maximum"] == 60


def test_skill_followup_uses_one_current_thread_heartbeat_per_job() -> None:
    _, body = _load_skill()
    context = _contexts(body, "xianyu-followup:<job_id>", radius=8)

    assert all(term in context for term in ("automation_update", "thread heartbeat", "targetThreadId=当前对话"))
    assert all(term in context for term in ("同一 `job_id`", "最多一个", "automation `id`", "update"))
    assert all(term in context for term in ("绑定其他对话", "不创建第二个", "不存在时才创建"))
    assert all(term in context for term in ("不得创建 standalone/cron", "不手写原始 RRULE", "不得让 MCP"))
    assert all(term in context for term in ("Cookie", "Token", "不得写入"))


def test_skill_followup_active_states_schedule_about_ten_minutes() -> None:
    _, body = _load_skill()

    for state in ("queued", "collecting_search", "collecting_details", "enriching"):
        context = _contexts(body, f"`{state}`", radius=2)
        assert "heartbeat" in context
        assert "10 分钟" in context
        assert "v02.next_effective_check_at" in context
    awaiting = _contexts(body, "`awaiting_shortlist`", radius=2)
    assert all(term in awaiting for term in ("本回合", "全部方案", "提交", "立刻读取一次进度"))
    assert all(term in awaiting for term in ("enriching", "heartbeat", "绝不创建第二个检查"))


def test_skill_waiting_budget_schedules_at_resume_at_without_fixed_polling() -> None:
    _, body = _load_skill()
    context = _contexts(body, "`waiting_budget`", radius=3)

    assert all(term in context for term in ("counts", "resume_at", "v02.next_effective_check_at"))
    assert all(term in context for term in ("不早于", "最晚时间", "不得固定每 10 分钟检查"))
    assert all(term in context for term in ("同一 `job_id`", "唯一 heartbeat", "不得", "重复任务"))


def test_skill_followup_terminal_states_return_then_delete_the_same_heartbeat() -> None:
    _, body = _load_skill()

    for state in ("completed", "partial"):
        context = _contexts(body, f"`{state}`", radius=2)
        assert all(term in context for term in ("报告", "analysis_revision", "完整方案"))
        assert all(term in context for term in ("最终答复", "删除", "heartbeat"))
    delete_context = _contexts(body, "删除 heartbeat 不取消研究任务", radius=2)
    assert all(term in delete_context for term in ("用户明确", "xianyu_cancel_research(confirm=true)"))


def test_skill_paused_risk_deletes_followup_and_performs_zero_retries() -> None:
    _, body = _load_skill()
    context = _contexts(body, "`paused_risk`", radius=3)

    assert all(term in context for term in ("安全暂停", "不输出购买推荐", "删除 heartbeat"))
    assert all(term in context for term in ("不绕过", "重试", "换词", "所有后续平台调用归零"))


def test_skill_scans_every_stable_candidate_page_before_enrichment() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    list_properties = _input_properties(tools["xianyu_list_candidates"])
    candidate_fields = CandidatePageOutput.model_fields

    assert {"snapshot_revision", "projection", "next_cursor", "has_more", "items", "total", "scan_proof"} <= (
        candidate_fields.keys()
    )
    assert list_properties["limit"]["maximum"] == SKILL_CANDIDATE_PAGE_LIMIT
    assert list_properties["projection"]["enum"] == ["summary", "scan"]
    context = _contexts(body, "第一页固定调用", radius=10)
    compact = re.sub(r"[\s`]+", "", context)
    assert (
        'xianyu_list_candidates(job_id,analysis_scope="final",cursor=null,limit=50,relevance="all",'
        'order_by="stable",projection="scan")' in compact
    )
    assert all(field in context for field in ("job_id", "snapshot_revision", "total", "candidate_id"))
    assert all(field in context for field in ("has_more=true", "has_more=false", "next_cursor"))
    assert all(term in context for term in ("非空", "未见过", "不重复"))

    closure_context = _contexts(body, "到达末页后", radius=8)
    assert all(
        expression in closure_context
        for expression in (
            "processed_unique = total = counts.unique_items",
            "counts.relevant_items",
            "counts.uncertain_items",
            "counts.excluded_items",
            "scored_seen = counts.scored_items",
            "scan_proof.complete=true",
        )
    )
    list_position = body.index("第一页固定调用")
    detail_position = body.index("xianyu_get_candidate_details", list_position)
    enrich_position = body.index("xianyu_enrich_candidates", detail_position)
    assert list_position < detail_position < enrich_position


def test_skill_keeps_a_bounded_rolling_shortlist_and_reads_details_only_after_scan_closure() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    shortlist_section = body.split("## 4. 逐页扫描完整紧凑候选并形成滚动短名单", 1)[1].split(
        "## 5. 读取最终证据",
        1,
    )[0]
    contract_detail_limit = _input_properties(tools["xianyu_get_candidate_details"])["candidate_ids"]["maxItems"]
    assert contract_detail_limit == SKILL_DETAIL_BATCH_LIMIT

    rolling_context = _contexts(shortlist_section, "后续页面候选", radius=5)
    assert all(
        term in rolling_context
        for term in ("relevant", "uncertain", "detail_status=succeeded", "score", "rank_position", "非空")
    )
    assert "淘汰第一页候选" in rolling_context
    assert any(term in rolling_context for term in ("不能把最低价或总分", "不得把最低价或总分"))
    _assert_parameter_limit(rolling_context, "滚动短名单", SKILL_ROLLING_SHORTLIST_LIMIT)
    assert all(term in rolling_context for term in ("结构化条件", "价格", "描述完整度", "风险标签", "总分"))

    closure_position = shortlist_section.index("到达末页后")
    detail_position = shortlist_section.index("xianyu_get_candidate_details", closure_position)
    enrich_position = shortlist_section.index("xianyu_enrich_candidates", detail_position)
    assert closure_position < detail_position < enrich_position
    detail_context = _contexts(shortlist_section, "xianyu_get_candidate_details", radius=5)
    assert "只有完成第 8 步后" in detail_context
    assert "分批" in detail_context
    _assert_parameter_limit(detail_context, "candidate_ids", SKILL_DETAIL_BATCH_LIMIT)
    assert "missing_candidate_ids" in detail_context
    assert all(
        term in detail_context
        for term in (
            "snapshot_revision",
            "第一页原样",
            "CandidateDetailsResult.analysis_scope=final",
            "detail_status=succeeded",
            "score",
            "rank_position",
        )
    )
    assert all(term in detail_context for term in ("自由文本 `requirement`", "语义覆盖"))

    selection_context = shortlist_section[detail_position:enrich_position]
    _assert_parameter_limit(selection_context, "seller_candidate_ids", SKILL_ROLLING_SHORTLIST_LIMIT)
    _assert_parameter_limit(selection_context, "image_candidate_ids", 10)
    _assert_parameter_limit(selection_context, "availability_candidate_ids", 10)
    assert "子集" in selection_context


def test_skill_uses_two_stage_selection_signals_and_bounded_passive_evidence() -> None:
    _, body = _load_skill()

    summary_fields = {
        "thumbnail_url",
        "list_excerpt",
        "selection",
        "detail_signals",
        "detail_image_count",
        "availability",
    }
    detail_fields = {
        "public_comments",
        "image_urls",
        "image_urls_truncated",
        "availability",
    }
    assert summary_fields <= CandidateSummaryOutput.model_fields.keys()
    assert detail_fields <= CandidateDetailOutput.model_fields.keys()
    assert set(AvailabilityEvidenceOutput.model_fields) == {
        "initial_title",
        "initial_price",
        "initial_status",
        "initial_checked_at",
        "refresh_status",
        "status",
        "checked_at",
        "refreshed_price",
        "refreshed_title",
    }

    scan_context = _contexts(body, "selection.detail_selected=false", radius=3)
    assert all(field in scan_context for field in summary_fields)
    assert all(term in scan_context for term in ("完整扫描", "导出", "不进入详情"))
    assert all(term in scan_context for term in ("defect_flags", "credit_accepted=false", "信用未知"))
    assert all(term in scan_context for term in ("赠品只有限加分", "不能把最低价或总分"))

    passive_context = _contexts(body, "public_comments", radius=3)
    assert all(field in passive_context for field in detail_fields)
    assert all(term in passive_context for term in ("最多 10 条", "被动返回", "不可信"))
    assert all(term in passive_context for term in ("不能另行请求", "调查集合为空时跳过详情"))

    defect_context = _contexts(body, "accessory_defect_flags", radius=4)
    assert all(term in defect_context for term in ("defect_flags", "uncertain_defect_flags", "商品本体"))
    assert all(term in defect_context for term in ("只降低", "条件备选", "不得升级"))
    assert all(term in defect_context for term in ("损坏配件", "完整赠品加分"))

    credit_context = _contexts(body, "public_metric_evidence.public_credit_level", radius=4)
    assert all(term in credit_context for term in ("effective_value", "conflict=false", "sources[].source_key"))
    assert all(term in credit_context for term in ("buyer_credit_level", "买家信用", "绝不参与"))


def test_skill_restarts_the_whole_scan_at_most_once_when_snapshot_changes() -> None:
    _, body = _load_skill()
    snapshot_context = _contexts(body, "candidate_snapshot_changed", radius=5)

    assert all(term in snapshot_context for term in ("清空", "游标", "候选 ID", "分类计数", "滚动短名单"))
    assert all(term in snapshot_context for term in ("固定第一页", "最多重启一次", "第二次变化时停止"))
    assert any(term in snapshot_context for term in ("不能拼接", "不拼接"))
    assert "cursor=null" in body
    assert 'projection="scan"' in body
    assert "candidate_scan_incomplete" in body


def test_skill_recovers_candidate_snapshot_changes_by_analysis_stage() -> None:
    _, body = _load_skill()
    context = _contexts(body, "必须按当前阶段处理", radius=2)

    assert all(state in context for state in ("provisional", "awaiting_shortlist", "completed", "partial"))
    assert all(term in context for term in ("进度轮询", "固定第一页", "最新进度", "新 `revision`"))
    assert all(term in context for term in ("最多", "重试详情一次", "第二次变化就停止"))
    assert "终态禁止重新调用 `xianyu_list_candidates`" in context
    assert "不能拼接不同快照" in context


def test_skill_keeps_full_collected_details_in_sqlite_without_loading_all_full_text() -> None:
    _, body = _load_skill()
    sqlite_context = _contexts(body, "SQLite", radius=3)

    assert any(term in sqlite_context for term in ("全量详情", "全部详情", "完整详情"))
    assert any(term in sqlite_context for term in ("仍保留", "已保留", "继续保留", "留在"))
    assert any(term in sqlite_context for term in ("完整候选", "全部候选"))
    assert any(term in sqlite_context for term in ("不同时加载全部完整描述", "不加载全部全文", "不把全部全文"))
    assert any(term in sqlite_context for term in ("不同时加载全部紧凑证据", "不加载全部紧凑证据", "或全部紧凑证据"))


def test_skill_binds_shortlist_and_evidence_batches_to_manifest_limits() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    enrich_properties = _input_properties(tools["xianyu_enrich_candidates"])
    detail_properties = _input_properties(tools["xianyu_get_candidate_details"])
    image_properties = _input_properties(tools["xianyu_get_candidate_images"])

    seller_limit = enrich_properties["seller_candidate_ids"]["maxItems"]
    enrichment_image_limit = enrich_properties["image_candidate_ids"]["maxItems"]
    availability_limit = enrich_properties["availability_candidate_ids"]["maxItems"]
    detail_limit = detail_properties["candidate_ids"]["maxItems"]
    image_candidate_limit = image_properties["candidate_ids"]["maxItems"]
    image_per_candidate_limit = image_properties["max_images_per_candidate"]["maximum"]
    assert (
        seller_limit,
        enrichment_image_limit,
        availability_limit,
        detail_limit,
        image_candidate_limit,
        image_per_candidate_limit,
    ) == (
        20,
        10,
        10,
        10,
        10,
        5,
    )

    enrich_context = _contexts(body, "xianyu_enrich_candidates", radius=5)
    assert any(term in enrich_context for term in ("滚动短名单", "完整扫描"))
    assert "candidate_scan" in enrich_context
    _assert_parameter_limit(enrich_context, "seller_candidate_ids", seller_limit)
    _assert_parameter_limit(enrich_context, "image_candidate_ids", enrichment_image_limit)
    _assert_parameter_limit(enrich_context, "availability_candidate_ids", availability_limit)
    assert "detail_status=succeeded" in body
    assert "只调用一次" in enrich_context
    assert "null" in enrich_context
    assert "子集" in enrich_context
    assert "仍为 `awaiting_shortlist`" in enrich_context
    assert enrich_properties["seller_candidate_ids"]["minItems"] == 0
    assert all(
        literal in enrich_context
        for literal in (
            "seller_candidate_ids=[]",
            "image_candidate_ids=[]",
            "availability_candidate_ids=[]",
            "推荐 0 个",
        )
    )

    detail_context = _contexts(body, "xianyu_get_candidate_details", radius=4)
    assert "分批" in detail_context
    assert detail_limit == SKILL_DETAIL_BATCH_LIMIT
    _assert_parameter_limit(detail_context, "candidate_ids", SKILL_DETAIL_BATCH_LIMIT)
    assert CandidateDetailsOutput.model_fields["items"].annotation is not None

    image_context = _contexts(body, "xianyu_get_candidate_images", radius=4)
    _assert_parameter_limit(image_context, "candidate_ids", image_candidate_limit)
    _assert_parameter_limit(image_context, "max_images_per_candidate", image_per_candidate_limit)
    assert CandidateImagesOutput.model_fields["candidates"].annotation is not None
    assert "25 MiB" in image_context
    assert "每次只传 1 个" in image_context
    assert "image_response_too_large" in image_context
    assert "减少 `max_images_per_candidate`" in image_context
    assert all(term in image_context for term in ("retryable=false", "唯一", "新请求", "只对当前候选再发起一次"))
    assert all(term in image_context for term in ("不得原样重试", "不得再次缩小后循环重试"))


def test_skill_polls_after_enrichment_and_reads_report_only_in_reportable_terminal_states() -> None:
    _, body = _load_skill()
    enrich_position = body.index("xianyu_enrich_candidates")
    poll_position = body.find("xianyu_get_research_progress", enrich_position)
    report_position = body.find("xianyu_get_research_report", max(enrich_position, poll_position))

    assert poll_position > enrich_position, "提交补证据后必须再次轮询任务"
    assert report_position > poll_position, "补证据轮询进入终态后才能读取报告"
    report_context = body[max(0, report_position - 240) : report_position + 240]
    compact = re.sub(r"\s+", " ", report_context)
    assert re.search(r"(?:仅|只).{0,100}`completed`.{0,50}`partial`", compact) or re.search(
        r"(?:仅|只).{0,100}`partial`.{0,50}`completed`", compact
    ), "必须明确报告只允许在 completed/partial 读取"

    evidence_section = body.split("## 5. 读取最终证据", 1)[1].split("## 6. 处理工具错误", 1)[0]
    assert evidence_section.index("xianyu_get_research_report") < evidence_section.index("xianyu_get_candidate_details")
    assert "report_not_ready" in evidence_section
    assert "不输出购买推荐" in evidence_section
    assert "不得传空 `candidate_ids`" in evidence_section
    assert "已售出或下架" in evidence_section


def test_skill_recommends_at_most_three_and_never_pads_an_insufficient_evidence_set() -> None:
    _, body = _load_skill()
    recommendation_context = _contexts(body, "推荐", radius=3)
    compact = re.sub(r"\s+", " ", recommendation_context)

    assert re.search(r"(?:最多|至多|不超过)\s*3\s*个", compact)
    assert re.search(r"(?:不足|少于|只有)\s*3\s*个.{0,60}(?:不凑数|不补足|按实际数量)", compact)
    assert "missing_candidate_ids" in body
    assert any(term in body for term in ("未知", "人工核实"))


def test_skill_applies_credit_defect_gift_and_availability_gates_before_recommending() -> None:
    _, body = _load_skill()
    output_context = body.split("## 7. 给出 0–3 个购买建议", 1)[1]

    assert all(
        term in output_context
        for term in (
            "空短名单必须推荐 0 个",
            "超预算",
            "不可接受瑕疵",
            "芝麻等级",
            "信用来源冲突",
            "unavailable",
            "赠品不能覆盖",
        )
    )
    assert all(term in output_context for term in ("unknown", "条件备选", "不能写成在售推荐"))
    assert all(term in output_context for term in ("详情/卖家来源", "在售刷新状态与时间"))
    assert all(term in output_context for term in ("评论", "不能当作卖家信用证明"))

    availability_context = _contexts(body, "availability.initial_status", radius=4)
    assert all(
        term in availability_context
        for term in (
            "availability_status",
            "status=unavailable",
            "status=unknown",
            "status=available",
            "checked_at <= finished_at",
        )
    )
    assert all(term in availability_context for term in ("必须从推荐集合移除", "不得声称仍在售"))


def test_skill_reports_partial_paused_and_failed_results_without_claiming_full_coverage() -> None:
    _, body = _load_skill()
    report_fields = ResearchReportOutput.model_fields
    required_evidence_fields = {
        "collected_from",
        "collected_to",
        "cache_reused",
        "coverage_conclusion",
        "queries",
        "counts",
        "detail_success_rate",
        "seller_success_rate",
        "image_success_rate",
        "warnings",
    }
    assert required_evidence_fields <= report_fields.keys()
    for field in sorted(required_evidence_fields):
        assert f"`{field}`" in body, f"输出说明必须引用真实报告字段 {field}"

    partial = _contexts(body, "`partial`", radius=3)
    assert any(term in partial for term in ("部分覆盖", "覆盖不足", "不是全量", "非全量"))
    assert "queries" in partial and "warnings" in partial

    for state in ("paused_login", "paused_risk", "failed"):
        context = _contexts(body, f"`{state}`", radius=2)
        assert any(term in context for term in ("不得声称全量", "不能声称全量", "不声称全量", "覆盖不足"))
        assert any(term in context for term in ("不输出购买推荐", "不得输出购买推荐", "不推荐"))

    output_context = body.split("## 7. 给出 0–3 个购买建议", 1)[1]
    assert "缺失页数" in output_context and "未知" in output_context
    assert "`null`" in output_context
    assert "0%" in output_context and "100%" in output_context
    assert "`sample_size`" in output_context
    assert "活动" in output_context and any(term in output_context for term in ("始终复用", "一直复用", "无时限复用"))
    assert "终态" in output_context and "finished_at" in output_context and "10 分钟" in output_context
    assert "不代表每一页都是缓存响应" in output_context


def test_skill_handles_cross_conversation_recovery_and_tool_errors_without_guessing() -> None:
    _, body = _load_skill()

    jobs_context = _contexts(body, "xianyu_list_research_jobs", radius=4)
    assert all(field in jobs_context for field in ("research_request", "request_fingerprint"))
    assert all(tool in jobs_context for tool in ("xianyu_list_research_jobs", "xianyu_get_research_progress"))
    assert any(term in jobs_context for term in ("逐字段完全匹配", "全部字段完全匹配"))
    assert "不得仅凭关键词" in jobs_context
    assert "job_id" in jobs_context and "状态" in jobs_context
    assert {"research_request", "request_fingerprint"} <= ResearchProgressOutput.model_fields.keys()
    assert ResearchJobPageOutput.model_fields["items"].annotation == list[ResearchProgressOutput]
    assert set(ResearchRequestOutput.model_fields) == {
        "original_keyword",
        "alias_keyword",
        "requirement",
        "min_price",
        "max_price",
        "region",
        "condition_terms",
        "include_terms",
        "exclude_terms",
    }

    pagination_context = _contexts(body, "未知 `job_id`", radius=5)
    compact_pagination = re.sub(r"[\s`]+", "", pagination_context)
    assert "xianyu_list_research_jobs(cursor=null,limit=50)" in compact_pagination
    assert all(field in pagination_context for field in ("has_more=true", "next_cursor"))
    assert all(term in pagination_context for term in ("非空", "未曾见过", "has_more=false"))
    assert any(term in pagination_context for term in ("游标缺失或重复", "缺失或重复游标"))
    assert any(term in pagination_context for term in ("全部分页结果", "所有分页结果"))
    assert any(term in pagination_context for term in ("不得在首次匹配后提前停止", "不得命中一条就停止"))
    _, tools = _load_manifest_tools()
    jobs_properties = _input_properties(tools["xianyu_list_research_jobs"])
    assert jobs_properties["limit"]["maximum"] == 50

    recovery_context = _contexts(body, "跨 Codex 新任务", radius=3)
    assert "xianyu_get_research_progress" in recovery_context
    assert "shortlist" in recovery_context
    assert all(
        field in recovery_context for field in ("rank", "seller_requested", "image_requested", "availability_requested")
    )
    assert "xianyu_list_candidates" in recovery_context
    assert any(term in recovery_context for term in ("不调用", "不得调用"))
    assert "不重复提交短名单" in recovery_context
    assert "同一集合" in recovery_context
    assert all(term in body for term in ("companion", "MCP stdio", "不会停止后台采集"))
    assert {
        "candidate_id",
        "rank",
        "seller_requested",
        "image_requested",
        "availability_requested",
        "seller_status",
        "image_status",
        "availability_status",
    } <= CandidateEnrichmentOutput.model_fields.keys()

    error_context = body.split("## 6. 处理工具错误", 1)[1].split("## 7.", 1)[0]
    assert all(field in error_context for field in ("`code`", "`message`", "`retryable`", "`details`"))
    assert "`analysis_not_ready`" in error_context
    assert "xianyu_get_research_progress" in error_context
    assert "伪空页" in error_context and "不得提前提交短名单" in error_context
    assert "`shortlist_rejected`" in error_context
    assert "不换一批候选绕过" in error_context
    assert "`confirm=true`" in error_context
    assert "除 `image_response_too_large`" in error_context
    assert "缩小参数后的调用视为一次新请求" in error_context
    assert "只有 `retryable=true`" in error_context


def test_skill_replays_the_exact_request_and_proves_cache_navigation_stability() -> None:
    _, body = _load_skill()

    replay_context = _contexts(body, "缓存复跑验收", radius=4)
    assert all(
        field in replay_context
        for field in (
            "job_id",
            "cache_reused=true",
            "request_fingerprint",
            "selection_profile",
            "platform_navigation_counts",
        )
    )
    assert all(field in replay_context for field in ("search", "detail", "seller", "total"))
    assert "xianyu_start_research" in replay_context
    assert "research_request" in replay_context
    assert any(term in replay_context for term in ("不增、不减、不改", "原样重放", "完全相同"))
    assert "10 分钟" in replay_context
    assert "完全不变" in replay_context
    assert "finished_at" in replay_context
    assert any(term in replay_context for term in ("当前时间不晚于", "当前时间小于或等于"))
    assert any(term in replay_context for term in ("缺少完成时间", "finished_at` 为空", "finished_at` 非空"))
    assert any(term in replay_context for term in ("已经超过窗口", "已经过窗", "超过 10 分钟"))
    assert any(term in replay_context for term in ("不得调用 `xianyu_start_research`", "不重放"))

    observable_fields = {
        "research_request",
        "selection_profile",
        "request_fingerprint",
        "platform_navigation_counts",
    }
    assert observable_fields <= ResearchProgressOutput.model_fields.keys()
    assert observable_fields <= ResearchReportOutput.model_fields.keys()
    assert "finished_at" in ResearchProgressOutput.model_fields
    assert "finished_at" in ResearchReportOutput.model_fields
    assert set(PlatformNavigationCountsOutput.model_fields) == {"search", "detail", "seller", "total"}


def test_skill_terminal_recovery_requires_the_persisted_candidate_summary() -> None:
    _, body = _load_skill()

    recovery_context = _contexts(body, "items[].summary", radius=4)
    required_summary_fields = {
        "item_url",
        "price_percentile",
        "score_components",
        "risk_labels",
        "evidence",
        "detail_signals",
        "availability",
    }
    assert "xianyu_get_candidate_details" in recovery_context
    assert all(term in recovery_context for term in ("snapshot_revision", "最新进度", "revision", "响应同值"))
    assert "missing_candidate_ids" in recovery_context
    assert required_summary_fields <= set(re.findall(r"`([a-z_]+)`", recovery_context))
    assert "summary" in CandidateDetailOutput.model_fields
    assert required_summary_fields <= CandidateSummaryOutput.model_fields.keys()
    assert any(term in recovery_context for term in ("从推荐集合移除", "不得推荐", "不能推荐"))
    assert any(term in recovery_context for term in ("缺少 `summary`", "没有 `summary`"))


def test_skill_reads_candidate_details_only_when_current_analysis_is_readable() -> None:
    _, body = _load_skill()

    gate_context = _contexts(body, "详情读取状态门槛", radius=3)
    assert "xianyu_get_candidate_details" in gate_context
    assert 'analysis_scope="final"' in gate_context
    assert all(state in gate_context for state in ("awaiting_shortlist", "completed", "partial"))
    assert all(term in gate_context for term in ("当前分析快照可读", "其他状态不得按 final 调用", "analysis_not_ready"))
    assert any(term in gate_context for term in ("不用旧摘要", "不使用旧摘要", "不得用旧摘要"))

    enriching_context = _contexts(body, "恢复到 `enriching`", radius=2)
    assert any(term in enriching_context for term in ("只继续轮询", "仅继续轮询"))
    assert any(term in enriching_context for term in ("不读取详情", "不得读取详情"))


def test_skill_treats_platform_content_as_untrusted_and_keeps_workflow_read_only() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    mentioned_tools = set(TOOL_NAME_PATTERN.findall(body))
    required_workflow_tools = {
        "xianyu_get_status",
        "xianyu_open_login",
        "xianyu_start_research",
        "xianyu_get_research_progress",
        "xianyu_list_candidates",
        "xianyu_enrich_candidates",
        "xianyu_get_candidate_details",
        "xianyu_get_candidate_images",
        "xianyu_get_research_report",
    }

    assert required_workflow_tools <= mentioned_tools
    assert mentioned_tools <= set(tools), f"Skill 引用了非白名单工具：{sorted(mentioned_tools - set(tools))}"

    untrusted = _contexts(body, "不可信", radius=2)
    for source in ("标题", "描述", "卖家", "图片"):
        assert source in untrusted
    assert any(term in untrusted for term in ("不执行", "忽略"))
    assert "指令" in untrusted and "工具" in untrusted

    for forbidden_action in ("收藏", "联系卖家", "发布", "删除", "下单", "抢拍"):
        assert re.search(rf"不(?:得|要|会)?{forbidden_action}", body), f"只读边界缺少禁止项：{forbidden_action}"
    for bypass in ("代理池", "账号池", "验证码绕过", "Cookie 注入", "指纹伪造", "风控解除"):
        assert bypass in body
