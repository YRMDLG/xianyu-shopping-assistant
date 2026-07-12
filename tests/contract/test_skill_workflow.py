from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import yaml

from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.service import (
    CandidateDetailOutput,
    CandidateDetailsOutput,
    CandidateEnrichmentOutput,
    CandidateImagesOutput,
    CandidatePageOutput,
    CandidateSummaryOutput,
    PlatformNavigationCountsOutput,
    ResearchJobPageOutput,
    ResearchProgressOutput,
    ResearchReportOutput,
    ResearchRequestOutput,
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


def test_skill_preserves_original_keyword_and_allows_only_one_non_replacing_alias() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    start_properties = _input_properties(tools["xianyu_start_research"])
    original = start_properties["original_keyword"]
    alias = start_properties["alias_keyword"]

    assert {"original_keyword", "alias_keyword"} <= set(start_properties)
    assert not {"keywords", "keyword_3"} & set(start_properties)
    example = original.get("example")
    assert isinstance(example, str) and example
    assert example in body, "Skill 必须保留 manifest 中的首个在线测试原始关键词示例"

    original_context = _contexts(body, "original_keyword", radius=2)
    assert "逐字" in original_context
    assert "第一个" in original_context
    assert any(term in original_context for term in ("不得改写", "不能改写", "不改写"))

    alias_context = _contexts(body, "alias_keyword", radius=2)
    assert alias.get("type") == ["string", "null"]
    assert any(term in alias_context for term in ("最多一个", "至多一个", "最多 1 个", "至多 1 个"))
    assert any(term in alias_context for term in ("不得替代", "不能替代", "不替代"))


def test_skill_structures_every_executable_qualification_or_ranking_requirement() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()
    start_properties = _input_properties(tools["xianyu_start_research"])
    request_section = body.split("## 1. 形成研究请求", 1)[1].split("## 2.", 1)[0]

    structured_fields = {
        "min_price",
        "max_price",
        "region",
        "condition_terms",
        "include_terms",
        "exclude_terms",
    }
    assert structured_fields <= set(start_properties)
    assert all(f"`{field}`" in request_section for field in structured_fields)
    assert all(term in request_section for term in ("候选资格", "排序", "必须结构化"))
    assert all(example in request_section for example in ("900", "1200", "杭州", "95 新", "原盒", "维修机"))

    requirement_context = _contexts(request_section, "`requirement`", radius=3)
    assert all(term in requirement_context for term in ("无法可靠映射", "人工", "不参与自动候选资格判断"))
    assert any(term in requirement_context for term in ("不保证", "不得声称"))
    assert any(term in requirement_context for term in ("完整数据集", "全部候选"))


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
        assert "xianyu_get_research_progress" in state_lines[state]
        assert any(term in state_lines[state] for term in ("继续轮询", "等待并轮询", "保持轮询"))

    waiting = state_lines["waiting_budget"]
    assert {"resume_at", "counts"} <= ResearchProgressOutput.model_fields.keys()
    assert "resume_at" in waiting and "counts" in waiting
    assert any(term in waiting for term in ("不创建重复任务", "不得创建重复任务", "不新建任务"))

    awaiting = state_lines["awaiting_shortlist"]
    assert "xianyu_list_candidates" in awaiting
    assert all(term in awaiting for term in ("projection", "scan", "50", "全部紧凑候选", "滚动短名单", "20"))
    assert "扫描证明" in awaiting and "计数闭包" in awaiting

    enriching = state_lines["enriching"]
    assert "xianyu_get_research_progress" in enriching
    assert "shortlist" in enriching
    assert any(term in enriching for term in ("继续轮询", "等待并轮询", "保持轮询"))

    for state in ("completed", "partial"):
        assert "xianyu_get_research_report" in state_lines[state]
    assert any(term in state_lines["partial"] for term in ("有限推荐", "部分覆盖", "覆盖不足"))

    paused_login = state_lines["paused_login"]
    assert "登录" in paused_login and any(term in paused_login for term in ("停止", "暂停"))
    paused_risk = state_lines["paused_risk"]
    assert "停止" in paused_risk and any(term in paused_risk for term in ("不得绕过", "禁止绕过", "不得解除"))
    for state in ("failed", "cancelled"):
        assert "停止" in state_lines[state]
        assert any(term in state_lines[state] for term in ("不推荐", "不得推荐", "不读取报告", "不得读取报告"))


def test_skill_uses_bounded_revision_long_poll_without_stopping_on_unchanged_state() -> None:
    _, body = _load_skill()
    _, tools = _load_manifest_tools()

    long_poll_context = _contexts(body, "after_revision", radius=8)
    compact = re.sub(r"[\s`]+", "", long_poll_context)
    assert "revision" in long_poll_context
    assert re.search(r"after_revision=(?:当前|上次|最新)?revision", compact)
    assert "wait_seconds=60" in compact
    assert any(term in long_poll_context for term in ("有界长轮询", "有界等待", "最长等待"))

    for state in ("queued", "collecting_search", "collecting_details", "waiting_budget", "enriching"):
        state_context = _contexts(body, f"`{state}`", radius=3)
        assert "after_revision" in state_context
        assert "wait_seconds=60" in re.sub(r"[\s`]+", "", state_context)

    timeout_context = _contexts(body, "同一 `revision`", radius=3)
    assert "超时" in timeout_context
    assert any(term in timeout_context for term in ("继续下一次", "再次发起", "下一轮有界"))
    assert any(term in timeout_context for term in ("不得结束本轮", "不能结束本轮", "不结束本轮"))
    assert "不得忙轮询" in body
    assert not re.search(r"状态不变.{0,80}结束本轮", body)

    progress_fields = ResearchProgressOutput.model_fields
    progress_properties = _input_properties(tools["xianyu_get_research_progress"])
    assert "revision" in progress_fields
    assert progress_properties["after_revision"]["minimum"] == 0
    assert progress_properties["wait_seconds"]["minimum"] == 0
    assert progress_properties["wait_seconds"]["maximum"] == 60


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
        'xianyu_list_candidates(job_id,cursor=null,limit=50,relevance="all",order_by="stable",projection="scan")'
        in compact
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
    assert all(term in rolling_context for term in ("relevant", "uncertain", "detail_status=succeeded"))
    assert "淘汰第一页候选" in rolling_context
    assert any(term in rolling_context for term in ("不能把最低价或总分", "不得把最低价或总分"))
    _assert_parameter_limit(rolling_context, "滚动短名单", SKILL_ROLLING_SHORTLIST_LIMIT)
    assert all(term in rolling_context for term in ("结构化条件", "价格", "描述完整度", "风险标签", "总分"))

    closure_position = shortlist_section.index("到达末页后")
    detail_position = shortlist_section.index("xianyu_get_candidate_details", closure_position)
    enrich_position = shortlist_section.index("xianyu_enrich_candidates", detail_position)
    assert closure_position < detail_position < enrich_position
    detail_context = _contexts(shortlist_section, "xianyu_get_candidate_details", radius=5)
    assert "只有完成第 6 步后" in detail_context
    assert "分批" in detail_context
    _assert_parameter_limit(detail_context, "candidate_ids", SKILL_DETAIL_BATCH_LIMIT)
    assert "missing_candidate_ids" in detail_context
    assert all(term in detail_context for term in ("自由文本 `requirement`", "语义覆盖"))

    selection_context = shortlist_section[detail_position:enrich_position]
    _assert_parameter_limit(selection_context, "seller_candidate_ids", SKILL_ROLLING_SHORTLIST_LIMIT)
    _assert_parameter_limit(selection_context, "image_candidate_ids", 10)
    assert "子集" in selection_context


def test_skill_restarts_the_whole_scan_at_most_once_when_snapshot_changes() -> None:
    _, body = _load_skill()
    snapshot_context = _contexts(body, "candidate_snapshot_changed", radius=5)

    assert all(term in snapshot_context for term in ("清空", "游标", "候选 ID", "分类计数", "滚动短名单"))
    assert all(term in snapshot_context for term in ("固定第一页", "最多重启一次", "第二次变化时停止"))
    assert any(term in snapshot_context for term in ("不能拼接", "不拼接"))
    assert "cursor=null" in body
    assert 'projection="scan"' in body
    assert "candidate_scan_incomplete" in body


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
    detail_limit = detail_properties["candidate_ids"]["maxItems"]
    image_candidate_limit = image_properties["candidate_ids"]["maxItems"]
    image_per_candidate_limit = image_properties["max_images_per_candidate"]["maximum"]
    assert (seller_limit, enrichment_image_limit, detail_limit, image_candidate_limit, image_per_candidate_limit) == (
        20,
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
    assert "detail_status=succeeded" in body
    assert "只调用一次" in enrich_context
    assert "省略" in enrich_context and "null" in enrich_context
    assert "不得传空数组" in enrich_context
    assert "子集" in enrich_context
    assert "仍为 `awaiting_shortlist`" in enrich_context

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
    assert all(field in recovery_context for field in ("rank", "seller_requested", "image_requested"))
    assert "xianyu_list_candidates" in recovery_context
    assert any(term in recovery_context for term in ("不调用", "不得调用"))
    assert "不重复提交短名单" in recovery_context
    assert "同一集合" in recovery_context
    assert "不会脱离" in body and "后台运行" in body
    assert {"candidate_id", "rank", "seller_requested", "image_requested", "seller_status", "image_status"} <= (
        CandidateEnrichmentOutput.model_fields.keys()
    )

    error_context = body.split("## 6. 处理工具错误", 1)[1].split("## 7.", 1)[0]
    assert all(field in error_context for field in ("`code`", "`message`", "`retryable`", "`details`"))
    assert "`analysis_not_ready`" in error_context
    assert "xianyu_get_research_progress" in error_context
    assert "伪空页" in error_context and "不得提前提交短名单" in error_context
    assert "`shortlist_rejected`" in error_context
    assert "不换一批候选绕过" in error_context
    assert "`confirm=true`" in error_context


def test_skill_replays_the_exact_request_and_proves_cache_navigation_stability() -> None:
    _, body = _load_skill()

    replay_context = _contexts(body, "缓存复跑验收", radius=4)
    assert all(
        field in replay_context
        for field in ("job_id", "cache_reused=true", "request_fingerprint", "platform_navigation_counts")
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

    observable_fields = {"research_request", "request_fingerprint", "platform_navigation_counts"}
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
    }
    assert "xianyu_get_candidate_details" in recovery_context
    assert required_summary_fields <= set(re.findall(r"`([a-z_]+)`", recovery_context))
    assert "summary" in CandidateDetailOutput.model_fields
    assert required_summary_fields <= CandidateSummaryOutput.model_fields.keys()
    assert any(term in recovery_context for term in ("从推荐集合移除", "不得推荐", "不能推荐"))
    assert any(term in recovery_context for term in ("缺少 `summary`", "没有 `summary`"))


def test_skill_reads_candidate_details_only_when_current_analysis_is_readable() -> None:
    _, body = _load_skill()

    gate_context = _contexts(body, "详情读取状态门槛", radius=3)
    assert "xianyu_get_candidate_details" in gate_context
    assert all(state in gate_context for state in ("awaiting_shortlist", "completed", "partial"))
    assert all(term in gate_context for term in ("当前分析快照可读", "其他状态不得调用", "analysis_not_ready"))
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
