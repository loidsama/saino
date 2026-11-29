from fastapi.testclient import TestClient

from api import server
from config.settings import reset_settings_cache
from services.custom_domain import CustomDomainDatasetService, CustomDomainSkillService, SQLGenerationService


client = TestClient(server.app)


class FakeLLMClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.is_ready = True

    def generate_json(self, prompt: str):
        if not self._responses:
            raise AssertionError("unexpected llm call")
        return self._responses.pop(0)


def test_custom_domain_upload_generates_skill(temp_db, work_tmp_dir, monkeypatch):
    raw_dir = work_tmp_dir / "data" / "raw"
    monkeypatch.setenv("DATA_RAW_DIR", str(raw_dir))
    reset_settings_cache()

    fake_llm = FakeLLMClient(
        [
            {
                "skill_name": "Retail Sales Skill",
                "domain_focus": "Retail analytics",
                "problem_statement": "Translate retail questions to SQL.",
                "key_entities": ["orders"],
                "metrics": ["sales_amount"],
                "dimensions": ["region"],
                "join_hints": ["Join on order_id when needed."],
                "filter_hints": ["Filter by order_date for time windows."],
                "business_rules": ["Use uploaded metrics only."],
                "sql_guardrails": ["Read-only SQL only."],
                "requires_external_context": False,
                "network_enrichment_plan": [],
            }
        ]
    )

    original_db = server.db
    original_dataset_service = server.custom_domain_dataset_service
    original_skill_service = server.custom_domain_skill_service
    original_sql_service = server.sql_generation_service

    dataset_service = CustomDomainDatasetService(db=temp_db)
    skill_service = CustomDomainSkillService(db=temp_db, llm_client=fake_llm)
    sql_service = SQLGenerationService(db=temp_db, dataset_service=dataset_service, skill_service=skill_service, llm_client=fake_llm)

    server.db = temp_db
    server.custom_domain_dataset_service = dataset_service
    server.custom_domain_skill_service = skill_service
    server.sql_generation_service = sql_service

    try:
        response = client.post(
            "/custom-domain/datasets/upload",
            data={
                "domain_key": "retail_demo",
                "generate_skill": "true",
                "allow_network_enrichment": "false",
            },
            files={
                "files": (
                    "sales.csv",
                    "order_id,region,sales_amount\n1,East,120\n2,West,200\n3,East,80\n".encode("utf-8"),
                    "text/csv",
                )
            },
        )

        assert response.status_code == 200
        body = response.json()["data"]
        assert body["uploaded_count"] == 1
        assert body["generated_skill_profile"]["skill_name"] == "Retail Sales Skill"
        assert body["datasets"][0]["row_count"] == 3
        assert body["datasets"][0]["columns"][0]["column_name"] == "order_id"
    finally:
        server.db = original_db
        server.custom_domain_dataset_service = original_dataset_service
        server.custom_domain_skill_service = original_skill_service
        server.sql_generation_service = original_sql_service
        reset_settings_cache()


def test_generate_custom_domain_sql_returns_skill_profile(temp_db, work_tmp_dir, monkeypatch):
    raw_dir = work_tmp_dir / "data" / "raw"
    monkeypatch.setenv("DATA_RAW_DIR", str(raw_dir))
    reset_settings_cache()

    fake_llm = FakeLLMClient(
        [
            {
                "skill_name": "Retail Sales Skill",
                "domain_focus": "Retail analytics",
                "problem_statement": "Translate retail questions to SQL.",
                "key_entities": ["orders"],
                "metrics": ["sales_amount"],
                "dimensions": ["region"],
                "join_hints": ["Join on order_id when needed."],
                "filter_hints": ["Filter by order_date for time windows."],
                "business_rules": ["Use uploaded metrics only."],
                "sql_guardrails": ["Read-only SQL only."],
                "requires_external_context": False,
                "network_enrichment_plan": [],
            },
            {
                "sql": "",
                "used_tables": [],
                "assumptions": ["sales_amount is the revenue measure."],
                "validation_notes": ["Used profiled schema only."],
            },
        ]
    )

    original_db = server.db
    original_dataset_service = server.custom_domain_dataset_service
    original_skill_service = server.custom_domain_skill_service
    original_sql_service = server.sql_generation_service

    dataset_service = CustomDomainDatasetService(db=temp_db)
    skill_service = CustomDomainSkillService(db=temp_db, llm_client=fake_llm)
    sql_service = SQLGenerationService(db=temp_db, dataset_service=dataset_service, skill_service=skill_service, llm_client=fake_llm)

    server.db = temp_db
    server.custom_domain_dataset_service = dataset_service
    server.custom_domain_skill_service = skill_service
    server.sql_generation_service = sql_service

    try:
        upload_response = client.post(
            "/custom-domain/datasets/upload",
            data={"domain_key": "retail_demo"},
            files={
                "files": (
                    "sales.csv",
                    "order_id,region,sales_amount\n1,East,120\n2,West,200\n3,East,80\n".encode("utf-8"),
                    "text/csv",
                )
            },
        )
        assert upload_response.status_code == 200
        table_name = upload_response.json()["data"]["datasets"][0]["table_name"]

        fake_llm._responses[1]["sql"] = (
            f"SELECT region, SUM(sales_amount) AS total_sales_amount "
            f"FROM {table_name} GROUP BY region ORDER BY total_sales_amount DESC LIMIT 20;"
        )
        fake_llm._responses[1]["used_tables"] = [table_name]

        response = client.post(
            "/custom-domain/sql/generate",
            json={
                "domain_key": "retail_demo",
                "question": "Summarize sales_amount by region",
                "dialect": "sqlite",
                "allow_skill_generation": True,
                "allow_network_enrichment": False,
            },
        )

        assert response.status_code == 200
        body = response.json()["data"]
        assert body["skill_profile"]["skill_name"] == "Retail Sales Skill"
        assert body["used_tables"] == [table_name]
        assert "SUM(sales_amount)" in body["sql"]
        assert body["datasets_considered"]
    finally:
        server.db = original_db
        server.custom_domain_dataset_service = original_dataset_service
        server.custom_domain_skill_service = original_skill_service
        server.sql_generation_service = original_sql_service
        reset_settings_cache()
