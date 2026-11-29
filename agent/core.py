from __future__ import annotations

import logging
from typing import Any
import uuid

from agent.graph import (
    AnalysisGraphState,
    AnalysisRuntimeDeps,
    build_analysis_graph,
    build_skill_run_summary,
    should_keep_skill_output,
)
from config.prompt_templates import ASK_PROMPT
from services.db import Database
from services.llm_client import LLMClient
from services.mcp_client import SainoMCPClient
from services.preference_parser import PreferenceParser
from services.security import redact_sensitive_text
from skills.registry import SkillRegistry, build_default_registry
from skills.router import SkillRouter


logger = logging.getLogger(__name__)


class SainoAgent:
    def __init__(
        self,
        registry: SkillRegistry | None = None,
        db: Database | None = None,
        llm_client: LLMClient | None = None,
        mcp_client: SainoMCPClient | None = None,
    ) -> None:
        self.db = db or Database()
        self.llm_client = llm_client or LLMClient()
        self.registry = registry or build_default_registry(db=self.db, llm_client=self.llm_client)
        self.mcp_client = mcp_client or SainoMCPClient()
        self.preference_parser = PreferenceParser()
        self.router = SkillRouter(self.registry)
        self.graph = build_analysis_graph()

    def analyze(
        self,
        company_code: str,
        query: str,
        top_k: int = 8,
        preference_note: str = "",
    ) -> dict[str, Any]:
        task_id = str(uuid.uuid4())
        initial_state: AnalysisGraphState = {
            "task_id": task_id,
            "company_code": company_code,
            "query": query,
            "user_query": query,
            "preference_note": preference_note,
            "top_k": top_k,
        }
        runtime_deps = AnalysisRuntimeDeps(
            db=self.db,
            registry=self.registry,
            router=self.router,
            preference_parser=self.preference_parser,
            llm_client=self.llm_client,
            mcp_client=self.mcp_client,
        )

        self.db.upsert_task(task_id, company_code, query, "analyze", "running")

        try:
            final_state = self.graph.invoke(
                initial_state,
                context=runtime_deps,
                config={
                    "callbacks": [],
                    "recursion_limit": 100,
                },
            )
            result = final_state["report_result"]
            self.db.upsert_task(task_id, company_code, query, "analyze", "completed", result)
            return result
        except Exception as exc:
            sanitized_error = redact_sensitive_text(str(exc))
            logger.warning("analysis failed for task %s: %s", task_id, sanitized_error)
            self.db.upsert_task(
                task_id,
                company_code,
                query,
                "analyze",
                "failed",
                {"error": sanitized_error},
            )
            raise

    def ask(self, company_code: str | None, question: str, task_id: str | None = None, top_k: int = 5) -> dict[str, Any]:
        retrieve_skill = self.registry.get("RetrieveSkill")
        context = {"company_code": company_code, "query": question, "user_query": question, "top_k": top_k}
        retrieved = retrieve_skill.run(context)
        evidence = retrieved.get("evidence", [])[:top_k]
        answer = self.llm_client.answer_question(f"{ASK_PROMPT}\n问题：{question}", evidence=evidence)
        return {
            "task_id": task_id,
            "answer": answer,
            "evidence": [
                {
                    "page_no": item.get("page_no", 0),
                    "text": item.get("chunk_text") or item.get("text", ""),
                    "source": item.get("source", ""),
                    "section_title": item.get("section_title", ""),
                    "section_path": item.get("section_path", ""),
                    "relevance_score": item.get("relevance_score", 0),
                    "reason": item.get("reason", ""),
                    "quote": item.get("quote", ""),
                    "evidence_type": item.get("evidence_type", ""),
                    "priority_level": int(item.get("priority_level", 0)),
                }
                for item in evidence
            ],
        }

    @staticmethod
    def _should_keep_output(output: dict[str, Any]) -> bool:
        return should_keep_skill_output(output)

    @staticmethod
    def _skill_run_summary(
        *,
        skill_name: str,
        skill_type: str,
        skill_category: str,
        summary: str,
        confidence: float,
        evidence_count: int,
        findings_count: int = 0,
        recommendations_count: int = 0,
    ) -> dict[str, Any]:
        return dict(
            build_skill_run_summary(
                skill_name=skill_name,
                skill_type=skill_type,
                skill_category=skill_category,
                summary=summary,
                confidence=confidence,
                evidence_count=evidence_count,
                findings_count=findings_count,
                recommendations_count=recommendations_count,
            )
        )
