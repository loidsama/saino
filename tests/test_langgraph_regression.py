from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from agent.core import SainoAgent
from agent.graph import AnalysisRuntimeDeps, build_skill_run_summary, should_keep_skill_output
from agent.planning import build_analysis_plan
from api import server
from models.schemas import AnalyzeResponse
from services.db import Database
from services.llm_client import LLMClient
from services.mcp_client import MCPClientConfig, SainoMCPClient
from services.preference_parser import PreferenceParser
from skills.base import BaseSkill
from skills.registry import SkillRegistry, build_default_registry
from skills.router import SkillRouter


class FixedPreferenceLLM:
    """Deterministic stub returning fixed JSON for preference parsing."""

    def __init__(self, response_json: dict[str, Any]) -> None:
        self._response_json = copy.deepcopy(response_json)
        self.calls: list[str] = []
        self.is_ready = True
        self.last_error = None

    def generate_json(self, prompt: str) -> dict[str, Any]:
        self.calls.append(prompt)
        return copy.deepcopy(self._response_json)


def seed_synthetic_company_evidence(db: Database, company_code: str = "900001") -> None:
    """Insert strictly synthetic company metadata and paginated evidence chunks."""
    db.execute(
        "INSERT INTO company(company_code, company_name, industry) VALUES(?, ?, ?)",
        (company_code, "星河测试科技（合成样本）", "game"),
    )
    db.execute(
        """
        INSERT INTO report_meta(doc_id, company_code, company_name, report_type, filename, source_path, total_pages, title)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("syn-doc-annual", company_code, "星河测试科技", "annual_report", "synthetic_annual_2025.pdf", "", 30, "合成年度报告"),
    )
    db.execute(
        """
        INSERT INTO report_meta(doc_id, company_code, company_name, report_type, filename, source_path, total_pages, title)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("syn-doc-res", company_code, "星河测试科技", "research_report", "synthetic_research_q1.pdf", "", 10, "合成跟踪研报"),
    )

    chunks = [
        (
            "syn-doc-annual",
            company_code,
            "annual_report",
            6,
            "公司主营业务聚焦自研产品研发与全球发行，核心业务结构清晰，管理层讨论明确了年度经营抓手。",
            "合成年报",
            "公司概况",
            "第三节/公司概况",
        ),
        (
            "syn-doc-annual",
            company_code,
            "annual_report",
            12,
            "报告期内营业收入同比增长14.5%，扣非净利润同比增长8.2%，但销售费用率阶段性承压，利润持续性仍需观察。",
            "合成年报",
            "财务分析",
            "第四节/财务分析/收入与利润",
        ),
        (
            "syn-doc-annual",
            company_code,
            "annual_report",
            18,
            "经营活动产生的现金流量净额同比增长11.0%，货币资金充足，短期偿债压力可控，投资活动现金流存在一定波动。",
            "合成年报",
            "现金流情况",
            "第四节/财务分析/现金流",
        ),
        (
            "syn-doc-annual",
            company_code,
            "annual_report",
            24,
            "公司治理结构完善，内控审计未见重大缺陷，但行业版号与合规监管要求仍需持续跟踪。",
            "合成年报",
            "公司治理与风险",
            "第五节/治理与合规",
        ),
        (
            "syn-doc-res",
            company_code,
            "research_report",
            3,
            "两款重点新品已完成测试并取得版号，预计下半年上线承接老产品流水波动，海外区域发行同步推进。",
            "合成研报",
            "产品储备与运营",
            "产品管线/上线节奏",
        ),
        (
            "syn-doc-res",
            company_code,
            "research_report",
            5,
            "行业需求温和恢复，AI 工具链提升研发效率，但买量竞争仍然存在。",
            "合成研报",
            "行业趋势",
            "行业环境/技术与竞争",
        ),
    ]
    for doc_id, code, rtype, page_no, text, source, sec_title, sec_path in chunks:
        db.execute(
            """
            INSERT INTO evidence_chunk(
                doc_id, company_code, report_type, page_no, chunk_text, source, section_title, section_path, char_count
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (doc_id, code, rtype, page_no, text, source, sec_title, sec_path, len(text)),
        )


def run_legacy_sequential_reference(
    *,
    db: Database,
    llm_client: Any,
    company_code: str,
    query: str,
    top_k: int,
    preference_note: str,
) -> dict[str, Any]:
    """Exact pre-migration imperative sequence used as the golden regression baseline."""
    registry = build_default_registry(db=db, llm_client=llm_client)
    router = SkillRouter(registry)
    preference_parser = PreferenceParser()

    task_id = "reference-task-id"
    context: dict[str, Any] = {
        "task_id": task_id,
        "company_code": company_code,
        "query": query,
        "user_query": query,
        "preference_note": preference_note,
        "top_k": top_k,
    }

    retrieve_skill = registry.get("RetrieveSkill")
    global_pack = retrieve_skill.run(context)
    context.update(global_pack)

    company_row = db.fetchone("SELECT industry FROM company WHERE company_code = ?", (company_code,))
    industry = company_row["industry"] if company_row and company_row["industry"] else "generic"

    preference_profile = preference_parser.parse(
        preference_note=preference_note,
        query=query,
        llm_client=llm_client,
    )
    context["preference_profile"] = preference_profile.model_dump()

    routing = router.build_route(context=context, industry=industry, preference_profile=preference_profile)
    context["routing"] = routing

    analysis_plan = build_analysis_plan(
        query=query,
        industry=industry,
        selected_aspects=routing["analysis_aspects"],
    )
    context["analysis_plan"] = analysis_plan

    analysis_results: list[dict[str, Any]] = []
    custom_outputs: dict[str, Any] = {}
    skill_runs: list[dict[str, Any]] = [
        dict(
            build_skill_run_summary(
                skill_name=retrieve_skill.skill_name,
                skill_type=retrieve_skill.skill_type,
                skill_category=retrieve_skill.skill_category,
                summary=global_pack["evidence_pack"].get("coverage_summary", ""),
                confidence=1.0,
                evidence_count=len(global_pack.get("evidence", [])),
            )
        )
    ]
    activated_generic = [retrieve_skill.skill_name]
    activated_custom: list[str] = []

    for subtask in analysis_plan:
        subtask_context = {
            **context,
            "subtask": subtask,
            "query": subtask["query_focus"],
            "top_k": max(4, top_k),
        }
        subtask_pack = retrieve_skill.run(subtask_context)
        subtask_context.update(subtask_pack)

        allowed_skill_ids = set(routing["aspect_skill_map"].get(subtask["key"], []))
        outputs: list[dict[str, Any]] = []
        for skill in registry.matching(
            subtask_context,
            skill_category="analysis",
            allowed_skill_ids=allowed_skill_ids or None,
        ):
            output = skill.run(subtask_context)
            if not should_keep_skill_output(output):
                continue
            outputs.append(output)
            skill_runs.append(
                dict(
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
            )
            if skill.skill_type == "custom":
                custom_outputs[skill.skill_name] = output
                if skill.skill_name not in activated_custom:
                    activated_custom.append(skill.skill_name)
            elif skill.skill_name not in activated_generic:
                activated_generic.append(skill.skill_name)

        analysis_results.append(
            {
                "subtask": subtask,
                "evidence_pack": subtask_pack["evidence_pack"],
                "outputs": outputs,
            }
        )

    context["analysis_results"] = analysis_results
    context["custom_skill_outputs"] = custom_outputs

    validation_outputs: list[dict[str, Any]] = []
    for skill in registry.matching(context, skill_category="validation"):
        output = skill.run(context)
        validation_outputs.append(output)
        skill_runs.append(
            dict(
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
        )
        if skill.skill_name not in activated_generic:
            activated_generic.append(skill.skill_name)
    context["validation_outputs"] = validation_outputs

    score_dimension_outputs: list[dict[str, Any]] = []
    for skill in registry.matching(context, skill_category="score_dimension"):
        output = skill.run(context)
        score_dimension_outputs.append(output)
        skill_runs.append(
            dict(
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
        )
        if skill.skill_name not in activated_generic:
            activated_generic.append(skill.skill_name)
    context["score_dimension_outputs"] = score_dimension_outputs

    risk_skill = registry.get("RiskScoreSkill")
    risk = risk_skill.run(context)
    context["risk"] = risk
    skill_runs.append(
        dict(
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
    )
    if risk_skill.skill_name not in activated_generic:
        activated_generic.append(risk_skill.skill_name)

    context["skill_runs"] = skill_runs
    context["activated_skills"] = {
        "generic": activated_generic,
        "custom": activated_custom,
    }

    explain_skill = registry.get("ExplainSkill")
    explained = explain_skill.run(context)
    skill_runs.append(
        dict(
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
    )
    if explain_skill.skill_name not in activated_generic:
        activated_generic.append(explain_skill.skill_name)

    return {
        "task_id": task_id,
        "company_code": company_code,
        "query": query,
        "report_title": explained.get("report_title", "企业体检报告"),
        "summary": explained["summary"],
        "total_score": risk.get("total_score", risk["risk_score"]),
        "risk_score": risk["risk_score"],
        "risk_level": risk["risk_level"],
        "findings": explained["findings"],
        "evidence": explained.get("evidence", [])[: max(8, top_k)],
        "recommendations": explained["recommendations"],
        "activated_skills": {
            "generic": activated_generic,
            "custom": activated_custom,
        },
        "custom_skill_outputs": custom_outputs,
        "report_sections": explained["report_sections"],
        "analysis_plan": analysis_plan,
        "verification_notes": explained.get("verification_notes", []),
        "skill_runs": skill_runs,
        "report_payload": explained.get("report_payload", {}),
        "preference_profile": preference_profile.model_dump(),
        "available_exports": ["json", "markdown", "html", "pdf"],
    }


def test_langgraph_regression_matches_baseline_and_preserves_exports(temp_db: Database):
    seed_synthetic_company_evidence(temp_db, company_code="900001")
    fixed_pref_json = {
        "report_style": "standard",
        "focus_priority": "finance_first",
        "preferred_topics": ["finance", "cashflow", "product"],
        "suppressed_topics": [],
        "tone_preference": "investment_research",
        "summary_first": True,
        "evidence_strictness": "standard",
        "preferred_output_emphasis": ["summary", "score", "finance"],
        "domain_hint": "game",
        "user_intent_raw": "重点关注利润兑现与现金流匹配，同时看新品承接。",
        "confidence": 0.89,
    }

    baseline_llm = FixedPreferenceLLM(fixed_pref_json)
    candidate_llm = FixedPreferenceLLM(fixed_pref_json)
    disabled_mcp = SainoMCPClient(config=MCPClientConfig(enabled=False))

    expected = run_legacy_sequential_reference(
        db=temp_db,
        llm_client=baseline_llm,
        company_code="900001",
        query="请生成企业体检报告",
        top_k=8,
        preference_note="重点关注利润兑现与现金流匹配，同时看新品承接。",
    )
    expected_normalized = AnalyzeResponse(**expected).model_dump()
    expected_normalized.pop("task_id", None)

    agent = SainoAgent(db=temp_db, llm_client=candidate_llm, mcp_client=disabled_mcp)

    original_db = server.db
    original_agent = server.agent
    server.db = temp_db
    server.agent = agent
    api_client = TestClient(server.app)

    try:
        resp = api_client.post(
            "/analyze",
            json={
                "company_code": "900001",
                "query": "请生成企业体检报告",
                "top_k": 8,
                "preference_note": "重点关注利润兑现与现金流匹配，同时看新品承接。",
            },
        )
        assert resp.status_code == 200
        actual = resp.json()["data"]
        task_id = actual["task_id"]
        assert task_id

        actual_normalized = copy.deepcopy(actual)
        actual_normalized.pop("task_id", None)

        # Verify exact parity across skill order, 4D scores, risk level, citations, and report_payload.
        assert actual_normalized["activated_skills"] == expected_normalized["activated_skills"]
        assert actual_normalized["skill_runs"] == expected_normalized["skill_runs"]
        assert actual_normalized["total_score"] == expected_normalized["total_score"]
        assert actual_normalized["risk_score"] == expected_normalized["risk_score"]
        assert actual_normalized["risk_level"] == expected_normalized["risk_level"]
        assert [(e["source"], e["page_no"]) for e in actual_normalized["evidence"]] == [
            (e["source"], e["page_no"]) for e in expected_normalized["evidence"]
        ]
        assert actual_normalized["report_sections"] == expected_normalized["report_sections"]
        assert actual_normalized["report_payload"] == expected_normalized["report_payload"]
        assert actual_normalized == expected_normalized

        # Verify single task_id, single risk_result row, and non-duplicated skill logs.
        task_rows = temp_db.fetchall("SELECT task_id, status FROM analysis_task WHERE company_code = '900001'")
        assert len(task_rows) == 1
        assert task_rows[0]["task_id"] == task_id
        assert task_rows[0]["status"] == "completed"

        risk_rows = temp_db.fetchall("SELECT task_id FROM risk_result WHERE task_id = ?", (task_id,))
        assert len(risk_rows) == 1

        # Verify history & all export endpoints (JSON, Markdown, HTML, PDF).
        recent_resp = api_client.get("/reports/recent")
        assert recent_resp.status_code == 200
        assert any(item["task_id"] == task_id and item["status"] == "completed" for item in recent_resp.json()["data"])

        detail_resp = api_client.get(f"/reports/{task_id}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["data"]["status"] == "completed"

        md_resp = api_client.get(f"/reports/{task_id}/markdown")
        assert md_resp.status_code == 200
        assert "# 企业体检报告" in md_resp.text

        html_resp = api_client.get(f"/reports/{task_id}/html")
        assert html_resp.status_code == 200
        assert "<html" in html_resp.text

        pdf_resp = api_client.get(f"/reports/{task_id}/pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.content.startswith(b"%PDF")
    finally:
        server.db = original_db
        server.agent = original_agent


def test_graph_state_excludes_runtime_clients_and_credentials(temp_db: Database):
    seed_synthetic_company_evidence(temp_db, company_code="900001")
    llm_client = LLMClient()
    mcp_client = SainoMCPClient(config=MCPClientConfig(enabled=False))
    agent = SainoAgent(db=temp_db, llm_client=llm_client, mcp_client=mcp_client)

    forbidden_types = (Database, LLMClient, SainoMCPClient, SkillRegistry, SkillRouter)

    def assert_pure_data(obj: Any) -> None:
        assert not isinstance(obj, forbidden_types)
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert "api_key" not in str(k).lower()
                assert "auth_token" not in str(k).lower()
                assert_pure_data(v)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                assert_pure_data(item)

    deps = AnalysisRuntimeDeps(
        db=temp_db,
        registry=agent.registry,
        router=agent.router,
        preference_parser=agent.preference_parser,
        llm_client=llm_client,
        mcp_client=mcp_client,
    )
    snapshots = list(
        agent.graph.stream(
            {
                "task_id": "state-purity-task",
                "company_code": "900001",
                "query": "请生成企业体检报告",
                "user_query": "请生成企业体检报告",
                "preference_note": "",
                "top_k": 6,
            },
            context=deps,
            stream_mode="values",
            config={"callbacks": [], "recursion_limit": 100},
        )
    )
    assert len(snapshots) >= 6
    for snap in snapshots:
        assert_pure_data(snap)


def test_partial_skill_failure_vs_whole_task_failure_semantics(temp_db: Database):
    seed_synthetic_company_evidence(temp_db, company_code="900001")

    class BrokenTopicSkill(BaseSkill):
        skill_id = "broken_topic_skill"
        skill_name = "BrokenTopicSkill"
        skill_type = "custom"
        skill_category = "analysis"
        target_aspects = ("overview",)
        priority = 99

        def run(self, context: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("local_skill_boom")

    registry = build_default_registry(db=temp_db)
    registry.register(BrokenTopicSkill())
    agent = SainoAgent(
        registry=registry,
        db=temp_db,
        mcp_client=SainoMCPClient(config=MCPClientConfig(enabled=False)),
    )

    # 1) Partial skill failure: report still completes and logs failed skill.
    result = agent.analyze("900001", "请生成企业体检报告")
    failed_logs = temp_db.fetchall(
        "SELECT skill_name, status FROM skill_execution_log WHERE task_id = ? AND skill_name = 'BrokenTopicSkill'",
        (result["task_id"],),
    )
    assert len(failed_logs) == 1
    assert failed_logs[0]["status"] == "failed"
    assert temp_db.get_task(result["task_id"])["status"] == "completed"

    # 2) Whole-task failure when a required aggregation step fails.
    class BrokenRiskSkill(BaseSkill):
        skill_id = "risk_score_aggregate"
        skill_name = "RiskScoreSkill"
        skill_type = "generic"
        skill_category = "score_aggregate"

        def run(self, context: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("fatal_risk_aggregation_error")

    broken_registry = SkillRegistry()
    for s in build_default_registry(db=temp_db).all():
        if s.skill_name != "RiskScoreSkill":
            broken_registry.register(s)
    broken_registry.register(BrokenRiskSkill())

    failing_agent = SainoAgent(
        registry=broken_registry,
        db=temp_db,
        mcp_client=SainoMCPClient(config=MCPClientConfig(enabled=False)),
    )
    with pytest.raises(RuntimeError, match="fatal_risk_aggregation_error"):
        failing_agent.analyze("900001", "请生成企业体检报告")

    failed_tasks = temp_db.fetchall(
        "SELECT status, result_json FROM analysis_task WHERE company_code = '900001' AND status = 'failed'"
    )
    assert len(failed_tasks) == 1
