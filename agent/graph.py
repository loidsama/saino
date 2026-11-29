from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from agent.planning import build_analysis_plan
from models.schemas import PreferenceProfile
from services.db import Database
from services.llm_client import LLMClient
from services.mcp_client import SainoMCPClient
from services.preference_parser import PreferenceParser
from services.security import redact_sensitive_text
from skills.evidence_ranking import dedupe_evidence
from skills.registry import SkillRegistry
from skills.router import SkillRouter


logger = logging.getLogger(__name__)


class EvidencePackState(TypedDict, total=False):
    query: str
    aspect: str
    query_variants: list[str]
    items: list[dict[str, Any]]
    coverage_summary: str


class PlanSubtaskState(TypedDict):
    key: str
    title: str
    goal: str
    aspect: str
    query_focus: str


class RoutingDecisionState(TypedDict, total=False):
    analysis_aspects: list[str]
    aspect_skill_map: dict[str, list[str]]
    enabled_skill_ids: list[str]
    suppressed_aspects: list[str]
    document_signals: list[str]
    route_reasons: list[dict[str, str]]
    dropped_aspects: list[str]


class TopicAnalysisResultState(TypedDict):
    subtask: PlanSubtaskState
    evidence_pack: EvidencePackState
    outputs: list[dict[str, Any]]


class SkillRunState(TypedDict):
    name: str
    skill_type: str
    skill_category: str
    summary: str
    confidence: float
    evidence_count: int
    findings_count: int
    recommendations_count: int


class ActivatedSkillsState(TypedDict):
    generic: list[str]
    custom: list[str]


class MCPTraceState(TypedDict):
    invoked: bool
    server_name: str
    tool_name: str
    called_aspects: list[str]
    evidence_count: int
    empty_count: int
    failures: list[str]
    circuit_open: bool


class RiskAggregateState(TypedDict, total=False):
    total_score: int
    risk_score: int
    risk_level: str
    top_deductions: list[str]
    score_note: str
    matched_evidence: list[dict[str, Any]]
    rationale: str


class AnalysisGraphState(TypedDict, total=False):
    """Pure data state for the enterprise health check StateGraph.

    Database handles, LLM clients, MCP clients, and credentials NEVER enter this state.
    """

    task_id: str
    company_code: str
    query: str
    user_query: str
    preference_note: str
    top_k: int
    industry: str

    evidence_pack: EvidencePackState
    evidence: list[dict[str, Any]]

    preference_profile: dict[str, Any]
    routing: RoutingDecisionState
    analysis_plan: list[PlanSubtaskState]

    current_topic_index: int
    current_topic_pack: EvidencePackState
    mcp_trace: MCPTraceState

    analysis_results: list[TopicAnalysisResultState]
    custom_skill_outputs: dict[str, dict[str, Any]]
    skill_runs: list[SkillRunState]
    activated_skills: ActivatedSkillsState

    validation_outputs: list[dict[str, Any]]
    score_dimension_outputs: list[dict[str, Any]]
    risk: RiskAggregateState
    explained: dict[str, Any]
    report_result: dict[str, Any]


@dataclass(frozen=True)
class AnalysisRuntimeDeps:
    """Runtime-only dependencies injected via LangGraph Runtime context."""

    db: Database
    registry: SkillRegistry
    router: SkillRouter
    preference_parser: PreferenceParser
    llm_client: LLMClient
    mcp_client: SainoMCPClient | None = None


def should_keep_skill_output(output: dict[str, Any]) -> bool:
    return bool(
        output.get("summary")
        or output.get("findings")
        or output.get("recommendations")
        or output.get("evidence_refs")
        or output.get("pending_checks")
    )


def build_skill_run_summary(
    *,
    skill_name: str,
    skill_type: str,
    skill_category: str,
    summary: str,
    confidence: float,
    evidence_count: int,
    findings_count: int = 0,
    recommendations_count: int = 0,
) -> SkillRunState:
    return {
        "name": skill_name,
        "skill_type": skill_type,
        "skill_category": skill_category,
        "summary": summary,
        "confidence": round(confidence, 2),
        "evidence_count": evidence_count,
        "findings_count": findings_count,
        "recommendations_count": recommendations_count,
    }


def _skill_context(state: AnalysisGraphState) -> dict[str, Any]:
    return {
        "task_id": state["task_id"],
        "company_code": state["company_code"],
        "query": state["query"],
        "user_query": state["user_query"],
        "preference_note": state["preference_note"],
        "top_k": state["top_k"],
        "evidence_pack": state.get("evidence_pack", {}),
        "evidence": state.get("evidence", []),
        "preference_profile": state.get("preference_profile", {}),
        "routing": state.get("routing", {}),
        "analysis_plan": state.get("analysis_plan", []),
        "analysis_results": state.get("analysis_results", []),
        "custom_skill_outputs": state.get("custom_skill_outputs", {}),
        "validation_outputs": state.get("validation_outputs", []),
        "score_dimension_outputs": state.get("score_dimension_outputs", []),
        "risk": state.get("risk", {}),
        "skill_runs": state.get("skill_runs", []),
        "activated_skills": state.get("activated_skills", {"generic": [], "custom": []}),
    }


def retrieve_global_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    task_id = state["task_id"]
    company_code = state["company_code"]

    retrieve_skill = deps.registry.get("RetrieveSkill")
    global_pack = retrieve_skill.run(
        {
            "task_id": task_id,
            "company_code": company_code,
            "query": state["query"],
            "user_query": state["user_query"],
            "preference_note": state["preference_note"],
            "top_k": state["top_k"],
        }
    )
    deps.db.log_skill(
        task_id,
        retrieve_skill.skill_name,
        retrieve_skill.skill_type,
        "success",
        global_pack["evidence_pack"].get("coverage_summary", ""),
    )

    company_row = deps.db.fetchone("SELECT industry FROM company WHERE company_code = ?", (company_code,))
    industry = company_row["industry"] if company_row and company_row["industry"] else "generic"

    skill_runs: list[SkillRunState] = [
        build_skill_run_summary(
            skill_name=retrieve_skill.skill_name,
            skill_type=retrieve_skill.skill_type,
            skill_category=retrieve_skill.skill_category,
            summary=global_pack["evidence_pack"].get("coverage_summary", ""),
            confidence=1.0,
            evidence_count=len(global_pack.get("evidence", [])),
        )
    ]

    return {
        "industry": industry,
        "evidence_pack": global_pack["evidence_pack"],
        "evidence": global_pack.get("evidence", []),
        "analysis_results": [],
        "custom_skill_outputs": {},
        "skill_runs": skill_runs,
        "activated_skills": {
            "generic": [retrieve_skill.skill_name],
            "custom": [],
        },
        "mcp_trace": {
            "invoked": False,
            "server_name": "",
            "tool_name": "",
            "called_aspects": [],
            "evidence_count": 0,
            "empty_count": 0,
            "failures": [],
            "circuit_open": False,
        },
    }


def parse_preferences_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    profile = deps.preference_parser.parse(
        preference_note=state["preference_note"],
        query=state["query"],
        llm_client=deps.llm_client,
    )
    return {
        "preference_profile": profile.model_dump(),
    }


def route_and_plan_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    profile = PreferenceProfile.model_validate(state.get("preference_profile") or {})
    industry = state.get("industry", "generic")
    routing = deps.router.build_route(
        context=_skill_context(state),
        industry=industry,
        preference_profile=profile,
    )
    analysis_plan = build_analysis_plan(
        query=state["query"],
        industry=industry,
        selected_aspects=routing["analysis_aspects"],
    )
    return {
        "routing": routing,
        "analysis_plan": analysis_plan,
        "current_topic_index": 0,
    }


def route_after_plan(state: AnalysisGraphState) -> str:
    if state.get("analysis_plan"):
        return "retrieve_topic_evidence"
    return "finalize_topic_loop"


def retrieve_topic_evidence_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    idx = state.get("current_topic_index", 0)
    subtask = state["analysis_plan"][idx]
    retrieve_skill = deps.registry.get("RetrieveSkill")

    subtask_context = {
        **_skill_context(state),
        "subtask": subtask,
        "query": subtask["query_focus"],
        "top_k": max(4, state["top_k"]),
    }
    subtask_pack = retrieve_skill.run(subtask_context)
    return {
        "current_topic_pack": subtask_pack["evidence_pack"],
    }


def should_call_mcp(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> str:
    mcp_client = runtime.context.mcp_client
    mcp_trace = state.get("mcp_trace") or {}
    if mcp_client is None or not mcp_client.is_enabled or mcp_trace.get("circuit_open"):
        return "analyze_topic"

    idx = state.get("current_topic_index", 0)
    plan = state.get("analysis_plan") or []
    if idx >= len(plan):
        return "analyze_topic"

    aspect = plan[idx]["key"]
    if not mcp_client.should_enrich_aspect(aspect):
        return "analyze_topic"
    return "call_mcp_tool"


def call_mcp_tool_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    mcp_client = deps.mcp_client
    if mcp_client is None:
        return {}

    idx = state.get("current_topic_index", 0)
    subtask = state["analysis_plan"][idx]
    aspect = subtask["key"]

    outcome = mcp_client.fetch_topic_supplement(
        company_code=state["company_code"],
        aspect=aspect,
        topic_title=subtask.get("title", ""),
    )
    if not outcome.invoked:
        return {}

    trace = dict(state["mcp_trace"])
    trace["invoked"] = True
    if outcome.server_name:
        trace["server_name"] = outcome.server_name
    if outcome.tool_name:
        trace["tool_name"] = outcome.tool_name

    skill_log_name = (
        f"MCP:{outcome.server_name}/{outcome.tool_name}"
        if outcome.tool_name
        else f"MCP:{outcome.server_name or 'external'}"
    )

    topic_pack = dict(state.get("current_topic_pack") or {})
    existing_items = list(topic_pack.get("items") or [])

    if outcome.status == "success" and outcome.evidence_items:
        merged_items = dedupe_evidence([*existing_items, *outcome.evidence_items])
        topic_pack["items"] = merged_items
        called_aspects = list(trace.get("called_aspects") or [])
        if aspect not in called_aspects:
            called_aspects.append(aspect)
        trace["called_aspects"] = called_aspects
        trace["evidence_count"] = int(trace.get("evidence_count", 0)) + len(outcome.evidence_items)
        deps.db.log_skill(state["task_id"], skill_log_name, "mcp", "success", outcome.message)
    elif outcome.status == "empty":
        trace["empty_count"] = int(trace.get("empty_count", 0)) + 1
        deps.db.log_skill(state["task_id"], skill_log_name, "mcp", "success", outcome.message)
    else:
        failures = list(trace.get("failures") or [])
        if outcome.message and outcome.message not in failures:
            failures.append(outcome.message)
        trace["failures"] = failures
        if outcome.transport_failed:
            trace["circuit_open"] = True
        deps.db.log_skill(state["task_id"], skill_log_name, "mcp", "failed", outcome.message)

    return {
        "current_topic_pack": topic_pack,
        "mcp_trace": trace,
    }


def analyze_topic_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    task_id = state["task_id"]
    idx = state.get("current_topic_index", 0)
    subtask = state["analysis_plan"][idx]
    topic_pack = state.get("current_topic_pack") or {"items": []}

    subtask_context = {
        **_skill_context(state),
        "subtask": subtask,
        "query": subtask["query_focus"],
        "top_k": max(4, state["top_k"]),
        "evidence_pack": topic_pack,
        "evidence": list(topic_pack.get("items") or []),
    }

    routing = state.get("routing") or {}
    allowed_skill_ids = set((routing.get("aspect_skill_map") or {}).get(subtask["key"], []))

    outputs: list[dict[str, Any]] = []
    skill_runs = list(state.get("skill_runs") or [])
    custom_outputs = dict(state.get("custom_skill_outputs") or {})
    activated = state.get("activated_skills") or {"generic": [], "custom": []}
    activated_generic = list(activated.get("generic") or [])
    activated_custom = list(activated.get("custom") or [])

    for skill in deps.registry.matching(
        subtask_context,
        skill_category="analysis",
        allowed_skill_ids=allowed_skill_ids or None,
    ):
        try:
            output = skill.run(subtask_context)
        except Exception as exc:
            sanitized = redact_sensitive_text(str(exc))
            logger.warning("skill %s failed on subtask %s: %s", skill.skill_name, subtask["key"], sanitized)
            deps.db.log_skill(task_id, skill.skill_name, skill.skill_type, "failed", sanitized)
            continue

        if not should_keep_skill_output(output):
            continue

        outputs.append(output)
        deps.db.log_skill(
            task_id,
            skill.skill_name,
            skill.skill_type,
            "success",
            f"{subtask['key']} | {output.get('summary', '')[:120]}",
        )
        skill_runs.append(
            build_skill_run_summary(
                skill_name=skill.skill_name,
                skill_type=skill.skill_type,
                skill_category=skill.skill_category,
                summary=output.get("summary", ""),
                confidence=float(output.get("confidence", 0)),
                evidence_count=len(output.get("evidence_refs", [])),
                findings_count=len(output.get("findings", [])),
                recommendations_count=len(output.get("recommendations", [])),
            )
        )
        if skill.skill_type == "custom":
            custom_outputs[skill.skill_name] = output
            if skill.skill_name not in activated_custom:
                activated_custom.append(skill.skill_name)
        elif skill.skill_name not in activated_generic:
            activated_generic.append(skill.skill_name)

    analysis_results = list(state.get("analysis_results") or [])
    analysis_results.append(
        {
            "subtask": subtask,
            "evidence_pack": topic_pack,
            "outputs": outputs,
        }
    )

    return {
        "analysis_results": analysis_results,
        "custom_skill_outputs": custom_outputs,
        "skill_runs": skill_runs,
        "activated_skills": {
            "generic": activated_generic,
            "custom": activated_custom,
        },
        "current_topic_index": idx + 1,
    }


def route_after_topic(state: AnalysisGraphState) -> str:
    idx = state.get("current_topic_index", 0)
    plan = state.get("analysis_plan") or []
    if idx < len(plan):
        return "retrieve_topic_evidence"
    return "finalize_topic_loop"


def finalize_topic_loop_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    del runtime
    trace = state.get("mcp_trace") or {}
    if not trace.get("invoked"):
        return {}

    server_name = trace.get("server_name") or "external"
    tool_name = trace.get("tool_name") or ""
    run_name = f"MCP:{server_name}/{tool_name}" if tool_name else f"MCP:{server_name}"
    evidence_count = int(trace.get("evidence_count", 0))
    called_aspects = trace.get("called_aspects") or []
    failures = trace.get("failures") or []

    if evidence_count > 0:
        summary = (
            f"已通过 MCP 服务 {server_name} 调用工具 {tool_name}（主题：{', '.join(called_aspects)}），"
            f"补充 {evidence_count} 条可引用外部证据。"
        )
        if failures:
            summary += f" 部分主题未完成：{failures[0]}"
        confidence = 0.82
    elif failures:
        summary = f"MCP 外部工具未完成（{failures[0]}），已继续使用本地证据完成报告。"
        confidence = 0.0
    else:
        summary = f"已调用 MCP 工具 {server_name}/{tool_name}，未返回可引用内容，继续使用本地证据。"
        confidence = 0.4

    skill_runs = list(state.get("skill_runs") or [])
    skill_runs.append(
        build_skill_run_summary(
            skill_name=run_name,
            skill_type="mcp",
            skill_category="external_tool",
            summary=summary,
            confidence=confidence,
            evidence_count=evidence_count,
        )
    )
    return {"skill_runs": skill_runs}


def validate_results_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    task_id = state["task_id"]
    context = _skill_context(state)

    validation_outputs: list[dict[str, Any]] = []
    skill_runs = list(state.get("skill_runs") or [])
    activated = state.get("activated_skills") or {"generic": [], "custom": []}
    activated_generic = list(activated.get("generic") or [])

    for skill in deps.registry.matching(context, skill_category="validation"):
        try:
            output = skill.run(context)
        except Exception as exc:
            sanitized = redact_sensitive_text(str(exc))
            logger.warning("validation skill %s failed: %s", skill.skill_name, sanitized)
            deps.db.log_skill(task_id, skill.skill_name, skill.skill_type, "failed", sanitized)
            continue

        validation_outputs.append(output)
        deps.db.log_skill(task_id, skill.skill_name, skill.skill_type, "success", output.get("summary", ""))
        skill_runs.append(
            build_skill_run_summary(
                skill_name=skill.skill_name,
                skill_type=skill.skill_type,
                skill_category=skill.skill_category,
                summary=output.get("summary", ""),
                confidence=float(output.get("confidence", 0)),
                evidence_count=len(output.get("evidence_refs", [])),
                findings_count=len(output.get("findings", [])),
                recommendations_count=len(output.get("recommendations", [])),
            )
        )
        if skill.skill_name not in activated_generic:
            activated_generic.append(skill.skill_name)

    return {
        "validation_outputs": validation_outputs,
        "skill_runs": skill_runs,
        "activated_skills": {
            "generic": activated_generic,
            "custom": list(activated.get("custom") or []),
        },
    }


def score_dimensions_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    task_id = state["task_id"]
    context = _skill_context(state)

    score_dimension_outputs: list[dict[str, Any]] = []
    skill_runs = list(state.get("skill_runs") or [])
    activated = state.get("activated_skills") or {"generic": [], "custom": []}
    activated_generic = list(activated.get("generic") or [])

    for skill in deps.registry.matching(context, skill_category="score_dimension"):
        try:
            output = skill.run(context)
        except Exception as exc:
            sanitized = redact_sensitive_text(str(exc))
            logger.warning("score dimension skill %s failed: %s", skill.skill_name, sanitized)
            deps.db.log_skill(task_id, skill.skill_name, skill.skill_type, "failed", sanitized)
            continue

        score_dimension_outputs.append(output)
        deps.db.log_skill(task_id, skill.skill_name, skill.skill_type, "success", output.get("summary", ""))
        skill_runs.append(
            build_skill_run_summary(
                skill_name=skill.skill_name,
                skill_type=skill.skill_type,
                skill_category=skill.skill_category,
                summary=output.get("summary", ""),
                confidence=float(output.get("confidence", 0)),
                evidence_count=len(output.get("evidence_refs", [])),
                findings_count=len(output.get("negative_factors", [])),
                recommendations_count=len(output.get("positive_factors", [])),
            )
        )
        if skill.skill_name not in activated_generic:
            activated_generic.append(skill.skill_name)

    return {
        "score_dimension_outputs": score_dimension_outputs,
        "skill_runs": skill_runs,
        "activated_skills": {
            "generic": activated_generic,
            "custom": list(activated.get("custom") or []),
        },
    }


def aggregate_risk_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    task_id = state["task_id"]
    context = _skill_context(state)

    risk_skill = deps.registry.get("RiskScoreSkill")
    risk = risk_skill.run(context)
    deps.db.log_skill(task_id, risk_skill.skill_name, risk_skill.skill_type, "success", risk.get("rationale", ""))
    deps.db.execute(
        "INSERT INTO risk_result(task_id, risk_level, risk_score, matched_signals) VALUES(?, ?, ?, ?)",
        (task_id, risk["risk_level"], risk["risk_score"], ",".join(risk.get("top_deductions", []))),
    )

    skill_runs = list(state.get("skill_runs") or [])
    skill_runs.append(
        build_skill_run_summary(
            skill_name=risk_skill.skill_name,
            skill_type=risk_skill.skill_type,
            skill_category=risk_skill.skill_category,
            summary=risk.get("rationale", ""),
            confidence=0.84,
            evidence_count=len(risk.get("matched_evidence", [])),
            findings_count=len(risk.get("top_deductions", [])),
        )
    )

    activated = state.get("activated_skills") or {"generic": [], "custom": []}
    activated_generic = list(activated.get("generic") or [])
    if risk_skill.skill_name not in activated_generic:
        activated_generic.append(risk_skill.skill_name)

    return {
        "risk": risk,
        "skill_runs": skill_runs,
        "activated_skills": {
            "generic": activated_generic,
            "custom": list(activated.get("custom") or []),
        },
    }


def compose_final_report_node(state: AnalysisGraphState, runtime: Runtime[AnalysisRuntimeDeps]) -> dict[str, Any]:
    deps = runtime.context
    task_id = state["task_id"]

    # Preserve exact reference semantics expected by compose_report:
    # diagnostics count pre-composer skill_runs, then ExplainSkill is appended to skill_runs & activated_skills.
    skill_runs = list(state.get("skill_runs") or [])
    activated = state.get("activated_skills") or {"generic": [], "custom": []}
    activated_generic = list(activated.get("generic") or [])
    activated_custom = list(activated.get("custom") or [])
    activated_dict: ActivatedSkillsState = {
        "generic": activated_generic,
        "custom": activated_custom,
    }

    context = {
        **_skill_context(state),
        "skill_runs": skill_runs,
        "activated_skills": activated_dict,
    }

    explain_skill = deps.registry.get("ExplainSkill")
    explained = explain_skill.run(context)

    skill_runs.append(
        build_skill_run_summary(
            skill_name=explain_skill.skill_name,
            skill_type=explain_skill.skill_type,
            skill_category=explain_skill.skill_category,
            summary="已完成报告整合与统一结构输出。",
            confidence=0.88,
            evidence_count=len(explained.get("evidence", [])),
            findings_count=len(explained.get("findings", [])),
            recommendations_count=len(explained.get("recommendations", [])),
        )
    )
    deps.db.log_skill(task_id, explain_skill.skill_name, explain_skill.skill_type, "success", "report_generated")
    if explain_skill.skill_name not in activated_generic:
        activated_generic.append(explain_skill.skill_name)

    risk = state["risk"]
    top_k = state["top_k"]
    result = {
        "task_id": task_id,
        "company_code": state["company_code"],
        "query": state["query"],
        "report_title": explained.get("report_title", "企业体检报告"),
        "summary": explained["summary"],
        "total_score": risk.get("total_score", risk["risk_score"]),
        "risk_score": risk["risk_score"],
        "risk_level": risk["risk_level"],
        "findings": explained["findings"],
        "evidence": explained.get("evidence", [])[: max(8, top_k)],
        "recommendations": explained["recommendations"],
        "activated_skills": {
            "generic": list(activated_generic),
            "custom": list(activated_custom),
        },
        "custom_skill_outputs": dict(state.get("custom_skill_outputs") or {}),
        "report_sections": explained["report_sections"],
        "analysis_plan": list(state.get("analysis_plan") or []),
        "verification_notes": explained.get("verification_notes", []),
        "skill_runs": list(skill_runs),
        "report_payload": explained.get("report_payload", {}),
        "preference_profile": dict(state.get("preference_profile") or {}),
        "available_exports": ["json", "markdown", "html", "pdf"],
    }

    return {
        "skill_runs": skill_runs,
        "activated_skills": activated_dict,
        "explained": explained,
        "report_result": result,
    }


def build_analysis_graph():
    builder = StateGraph(AnalysisGraphState, context_schema=AnalysisRuntimeDeps)

    builder.add_node("retrieve_global", retrieve_global_node)
    builder.add_node("parse_preferences", parse_preferences_node)
    builder.add_node("route_and_plan", route_and_plan_node)
    builder.add_node("retrieve_topic_evidence", retrieve_topic_evidence_node)
    builder.add_node("call_mcp_tool", call_mcp_tool_node)
    builder.add_node("analyze_topic", analyze_topic_node)
    builder.add_node("finalize_topic_loop", finalize_topic_loop_node)
    builder.add_node("validate_results", validate_results_node)
    builder.add_node("score_dimensions", score_dimensions_node)
    builder.add_node("aggregate_risk", aggregate_risk_node)
    builder.add_node("compose_final_report", compose_final_report_node)

    builder.add_edge(START, "retrieve_global")
    builder.add_edge("retrieve_global", "parse_preferences")
    builder.add_edge("parse_preferences", "route_and_plan")
    builder.add_conditional_edges(
        "route_and_plan",
        route_after_plan,
        {
            "retrieve_topic_evidence": "retrieve_topic_evidence",
            "finalize_topic_loop": "finalize_topic_loop",
        },
    )
    builder.add_conditional_edges(
        "retrieve_topic_evidence",
        should_call_mcp,
        {
            "call_mcp_tool": "call_mcp_tool",
            "analyze_topic": "analyze_topic",
        },
    )
    builder.add_edge("call_mcp_tool", "analyze_topic")
    builder.add_conditional_edges(
        "analyze_topic",
        route_after_topic,
        {
            "retrieve_topic_evidence": "retrieve_topic_evidence",
            "finalize_topic_loop": "finalize_topic_loop",
        },
    )
    builder.add_edge("finalize_topic_loop", "validate_results")
    builder.add_edge("validate_results", "score_dimensions")
    builder.add_edge("score_dimensions", "aggregate_risk")
    builder.add_edge("aggregate_risk", "compose_final_report")
    builder.add_edge("compose_final_report", END)

    # Disable persistent checkpointer and external stores by default.
    return builder.compile(checkpointer=None, store=None)
