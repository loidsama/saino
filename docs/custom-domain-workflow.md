# Custom Domain Workflow

## 1. Existing document workflow

The Saino report workflow handles narrative corporate disclosure analysis:

1. The user uploads company, research, or industry documents through `/documents/upload` (see [data/README.md](../data/README.md)).
2. `DocumentUploadService` stores the files and calls `DataIngestSkill`.
3. Parsed pages and evidence chunks are persisted into SQLite.
4. `SainoAgent.analyze()` runs the LangGraph `StateGraph` pipeline (`retrieve_global -> parse_preferences -> route_and_plan -> topic loop with optional Streamable HTTP MCP enrichment -> validate_results -> score_dimensions -> aggregate_risk -> compose_final_report`).
5. The frontend reads the report result through `/analyze`, `/reports/{task_id}`, and the export endpoints.

For schema-aware tabular datasets and read-only text-to-SQL generation, Saino provides the custom-domain workflow below.

## 2. Custom-domain dataset & SQL workflow

1. The user uploads CSV, TSV, or JSON files through `/custom-domain/datasets/upload`.
2. `CustomDomainDatasetService` stores each dataset under `data/raw/custom/<domain_key>/datasets`.
3. The service profiles the dataset schema, including row count, column count, inferred types, sample values, nullable ratio, and uniqueness hints.
4. If `generate_skill=true`, `CustomDomainSkillService` builds a dedicated `DomainSkillProfile` for the uploaded dataset scope and caches it in `domain_skill_profile`.
5. When the user submits a question through `/custom-domain/sql/generate`, `SQLGenerationService` loads the profiled datasets, resolves the matching skill profile, and generates safe read-only SQL.

`dataset upload -> schema profiling -> dedicated skill generation -> SQL workflow`

## 3. Model credential lifecycle & fallback behavior

`CustomDomainSkillService` and `SQLGenerationService` share the process-wide `RuntimeCredentialManager` through `LLMClient` (for configuring or deleting model credentials, follow the single authoritative guide in [README.md](../README.md#模型-api-配置与隐私说明)):

1. **When a verified model credential is active** (configured via the UI in default `LLM_CONFIG_MODE=ui`, or via `LLM_CONFIG_MODE=env`):
   - Both skill-profile generation (`generate_skill=true`) and `/custom-domain/sql/generate` dynamically acquire the current runtime credential on each request.
   - Replacing Key A with Key B immediately switches subsequent custom-domain LLM requests to Key B.
2. **When model configuration is unconfigured or deleted (`一键删除`)**:
   - `LLMClient.is_ready` immediately evaluates to `False`; neither `CustomDomainSkillService` nor `SQLGenerationService` sends any outbound request or reuses a deleted credential.
   - Uncached skill-profile generation deterministically falls back to heuristic schema profiling (`source="heuristic"`), and `/custom-domain/sql/generate` deterministically falls back to safe read-only template SQL over the profiled columns.

## 4. SQL generation guardrails

- Supports `sqlite`-style read-only SQL generation (`SELECT` / `WITH`).
- Rejects mutating or administrative verbs such as `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `ATTACH`, and `PRAGMA`.
- Verifies that generated SQL only references tables present in the profiled dataset scope; otherwise falls back to the deterministic read-only template.

## 5. Persistence tables

Three SQLite tables store custom-domain metadata (never model credentials):

- `domain_dataset`
- `domain_dataset_column`
- `domain_skill_profile`

All three tables are cleared when `DELETE /system/cache` is invoked.
