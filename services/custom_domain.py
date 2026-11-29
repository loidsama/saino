from __future__ import annotations

import csv
import hashlib
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import UploadFile

from config.settings import BASE_DIR, get_settings
from services.db import Database
from services.llm_client import LLMClient
from services.security import sanitize_public_path


MAX_DATASET_FILES_PER_REQUEST = 20
MAX_DATASET_FILE_BYTES = 50 * 1024 * 1024

ALLOWED_DATASET_EXTENSIONS = {
    ".csv": "CSV",
    ".tsv": "TSV",
    ".json": "JSON",
}

PROHIBITED_SQL_TOKENS = {
    "insert",
    "update",
    "delete",
    "drop",
    "alter",
    "create",
    "replace",
    "truncate",
    "attach",
    "detach",
    "pragma",
    "vacuum",
    "merge",
    "grant",
    "revoke",
    "commit",
    "rollback",
}


class CustomDomainDatasetService:
    def __init__(self, db: Database | None = None) -> None:
        self.settings = get_settings()
        self.db = db or Database()

    @property
    def allowed_extensions(self) -> list[str]:
        return list(ALLOWED_DATASET_EXTENSIONS.keys())

    @property
    def allowed_file_types(self) -> list[str]:
        return [ALLOWED_DATASET_EXTENSIONS[ext] for ext in self.allowed_extensions]

    @property
    def accept_extensions(self) -> list[str]:
        return list(self.allowed_extensions)

    async def save_and_profile(self, *, files: list[UploadFile], domain_key: str) -> list[dict[str, Any]]:
        raw_domain = (domain_key or "").strip()
        if any(ch in raw_domain for ch in ("/", "\\", ":", "\x00")) or ".." in raw_domain:
            raise ValueError("domain_key contains invalid path characters")
        normalized_domain_key = self._normalize_domain_key(raw_domain)
        if not normalized_domain_key:
            raise ValueError("domain_key is required")
        if len(files) > MAX_DATASET_FILES_PER_REQUEST:
            raise ValueError(f"at most {MAX_DATASET_FILES_PER_REQUEST} dataset files allowed per upload")

        raw_root = self.settings.data_raw_dir.resolve()
        target_dir = (raw_root / "custom" / normalized_domain_key / "datasets").resolve()
        if not target_dir.is_relative_to(raw_root):
            raise ValueError("dataset target directory out of bounds")
        target_dir.mkdir(parents=True, exist_ok=True)

        uploaded_items: list[dict[str, Any]] = []
        for file in files:
            if not file.filename:
                continue
            suffix = Path(file.filename).suffix.lower()
            if suffix not in self.allowed_extensions:
                raise ValueError(f"unsupported dataset type: {suffix or 'unknown'}")

            safe_name = self._safe_filename(file.filename)
            destination = self._resolve_unique_path(target_dir / safe_name).resolve()
            if not destination.is_relative_to(target_dir):
                raise ValueError("dataset destination path out of bounds")

            content = await file.read(MAX_DATASET_FILE_BYTES + 1)
            if len(content) > MAX_DATASET_FILE_BYTES:
                raise ValueError(f"dataset file exceeds {MAX_DATASET_FILE_BYTES // (1024 * 1024)}MB limit")
            destination.write_bytes(content)
            uploaded_items.append(self._profile_and_store(domain_key=normalized_domain_key, source_path=destination))

        return uploaded_items

    def list_datasets(self, *, domain_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = """
            SELECT
                dataset_id,
                domain_key,
                dataset_name,
                table_name,
                file_type,
                source_path,
                row_count,
                column_count,
                summary_json,
                created_at
            FROM domain_dataset
        """
        params: list[Any] = []
        if domain_key:
            sql += " WHERE domain_key = ?"
            params.append(self._normalize_domain_key(domain_key))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        base_dirs = (self.settings.data_raw_dir.parent.parent, BASE_DIR)
        items: list[dict[str, Any]] = []
        for row in self.db.fetchall(sql, params):
            item = dict(row)
            item["source_path"] = sanitize_public_path(item.get("source_path"), base_dirs=base_dirs)
            item["summary"] = self._safe_json_loads(item.pop("summary_json", "{}"), default={})
            item["columns"] = self._load_columns(item["dataset_id"])
            items.append(item)
        return items

    def _profile_and_store(self, *, domain_key: str, source_path: Path) -> dict[str, Any]:
        rows = self._load_records(source_path)
        dataset_id = str(uuid.uuid4())
        table_name = self._build_table_name(source_path.stem, dataset_id)
        column_profiles, preview_rows = self._profile_rows(rows)
        base_dirs = (self.settings.data_raw_dir.parent.parent, BASE_DIR)
        stored_source_path = sanitize_public_path(source_path, base_dirs=base_dirs)

        summary = {
            "preview_rows": preview_rows,
            "column_names": [column["column_name"] for column in column_profiles],
            "inferred_primary_keys": [
                column["column_name"] for column in column_profiles if column["unique_ratio"] >= 0.98 and not column["nullable"]
            ],
        }

        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO domain_dataset(
                    dataset_id, domain_key, dataset_name, table_name, file_type, source_path, row_count, column_count, summary_json
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dataset_id,
                    domain_key,
                    source_path.name,
                    table_name,
                    source_path.suffix.lower().lstrip("."),
                    stored_source_path,
                    len(rows),
                    len(column_profiles),
                    json.dumps(summary, ensure_ascii=False),
                ),
            )
            conn.executemany(
                """
                INSERT INTO domain_dataset_column(
                    dataset_id, column_name, inferred_type, nullable, unique_ratio, sample_values_json
                )
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        dataset_id,
                        column["column_name"],
                        column["inferred_type"],
                        1 if column["nullable"] else 0,
                        column["unique_ratio"],
                        json.dumps(column["sample_values"], ensure_ascii=False),
                    )
                    for column in column_profiles
                ],
            )
            conn.commit()

        row = self.db.fetchone(
            """
            SELECT
                dataset_id,
                domain_key,
                dataset_name,
                table_name,
                file_type,
                source_path,
                row_count,
                column_count,
                summary_json,
                created_at
            FROM domain_dataset
            WHERE dataset_id = ?
            """,
            (dataset_id,),
        )
        item = dict(row) if row else {}
        item["summary"] = self._safe_json_loads(item.pop("summary_json", "{}"), default={})
        item["columns"] = self._load_columns(dataset_id)
        return item

    def _load_columns(self, dataset_id: str) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            """
            SELECT column_name, inferred_type, nullable, unique_ratio, sample_values_json
            FROM domain_dataset_column
            WHERE dataset_id = ?
            ORDER BY id ASC
            """,
            (dataset_id,),
        )
        return [
            {
                "column_name": row["column_name"],
                "inferred_type": row["inferred_type"],
                "nullable": bool(row["nullable"]),
                "unique_ratio": float(row["unique_ratio"] or 0),
                "sample_values": self._safe_json_loads(row["sample_values_json"], default=[]),
            }
            for row in rows
        ]

    def _load_records(self, source_path: Path) -> list[dict[str, Any]]:
        suffix = source_path.suffix.lower()
        if suffix in {".csv", ".tsv"}:
            delimiter = "," if suffix == ".csv" else "\t"
            with source_path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle, delimiter=delimiter)
                return [self._normalize_row(row or {}) for row in reader]

        if suffix == ".json":
            payload = json.loads(source_path.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
                items = payload["rows"]
            elif isinstance(payload, list):
                items = payload
            elif isinstance(payload, dict):
                items = [payload]
            else:
                raise ValueError("json dataset must be an object or a list of objects")

            rows: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("json dataset rows must be objects")
                rows.append(self._normalize_row(item))
            return rows

        raise ValueError(f"unsupported dataset type: {suffix or 'unknown'}")

    def _profile_rows(self, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        column_names: list[str] = []
        for row in rows:
            for key in row.keys():
                if key not in column_names:
                    column_names.append(key)

        preview_rows = rows[:3]
        profiles: list[dict[str, Any]] = []
        for column_name in column_names:
            values = [row.get(column_name) for row in rows]
            non_empty = [value for value in values if value not in (None, "")]
            distinct_values = []
            seen = set()
            for value in non_empty:
                if value in seen:
                    continue
                seen.add(value)
                distinct_values.append(value)
            profiles.append(
                {
                    "column_name": column_name,
                    "inferred_type": self._infer_type(non_empty),
                    "nullable": len(non_empty) != len(values),
                    "unique_ratio": round((len(seen) / len(non_empty)) if non_empty else 0.0, 4),
                    "sample_values": distinct_values[:5],
                }
            )

        return profiles, preview_rows

    @staticmethod
    def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
        normalized: dict[str, Any] = {}
        for key, value in row.items():
            normalized_key = str(key).strip() or "column"
            normalized[normalized_key] = CustomDomainDatasetService._normalize_value(value)
        return normalized

    @staticmethod
    def _normalize_value(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        text = str(value).strip()
        if not text:
            return None
        if text.lower() in {"null", "none", "nan", "na", "n/a"}:
            return None
        return text

    @staticmethod
    def _infer_type(values: list[str]) -> str:
        if not values:
            return "text"
        lowered = [value.lower() for value in values]
        if all(value in {"true", "false", "yes", "no", "0", "1"} for value in lowered):
            return "boolean"
        if all(re.fullmatch(r"[+-]?\d+", value) for value in values):
            return "integer"
        if all(re.fullmatch(r"[+-]?\d+(\.\d+)?", value) for value in values):
            return "float"
        if all(CustomDomainDatasetService._looks_like_date(value) for value in values):
            return "date"
        return "text"

    @staticmethod
    def _looks_like_date(value: str) -> bool:
        candidate = value.strip().replace("Z", "+00:00")
        for date_format in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                datetime.strptime(candidate, date_format)
                return True
            except ValueError:
                continue
        try:
            datetime.fromisoformat(candidate)
        except ValueError:
            return False
        return True

    @staticmethod
    def _normalize_domain_key(domain_key: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]+", "-", domain_key.strip().lower()).strip("-_")

    @staticmethod
    def _safe_filename(filename: str) -> str:
        name = Path(filename).name
        stem = re.sub(r"[^\w\-.()\u4e00-\u9fff]+", "_", Path(name).stem).strip("._") or "dataset"
        return f"{stem}{Path(name).suffix.lower()}"

    @staticmethod
    def _resolve_unique_path(base_path: Path) -> Path:
        if not base_path.exists():
            return base_path
        counter = 2
        while True:
            candidate = base_path.with_name(f"{base_path.stem}_{counter}{base_path.suffix}")
            if not candidate.exists():
                return candidate
            counter += 1

    @staticmethod
    def _build_table_name(stem: str, dataset_id: str) -> str:
        safe_stem = re.sub(r"[^a-zA-Z0-9_]+", "_", stem.strip().lower()).strip("_") or "dataset"
        return f"{safe_stem}_{dataset_id.replace('-', '')[:8]}"

    @staticmethod
    def _safe_json_loads(raw_text: str | None, *, default: Any) -> Any:
        if not raw_text:
            return default
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError:
            return default


class CustomDomainSkillService:
    def __init__(self, db: Database | None = None, llm_client: LLMClient | None = None) -> None:
        self.db = db or Database()
        self.llm_client = llm_client or LLMClient()

    def get_or_create_skill_profile(
        self,
        *,
        domain_key: str,
        datasets: list[dict[str, Any]],
        allow_network_enrichment: bool = False,
        allow_generation: bool = True,
    ) -> dict[str, Any]:
        if not datasets:
            raise ValueError("at least one dataset is required to build a skill profile")

        normalized_domain_key = CustomDomainDatasetService._normalize_domain_key(domain_key)
        dataset_scope = self._build_dataset_scope(datasets)
        cached = self.db.fetchone(
            """
            SELECT skill_id, skill_spec_json
            FROM domain_skill_profile
            WHERE domain_key = ? AND dataset_scope = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (normalized_domain_key, dataset_scope),
        )
        if cached:
            return self._deserialize_skill_profile(dict(cached))

        if not allow_generation:
            raise ValueError("no cached skill profile found for the selected dataset scope")

        profile = self._build_profile(
            domain_key=normalized_domain_key,
            datasets=datasets,
            dataset_scope=dataset_scope,
            allow_network_enrichment=allow_network_enrichment,
        )
        self.db.execute(
            """
            INSERT INTO domain_skill_profile(skill_id, domain_key, dataset_scope, skill_name, skill_spec_json)
            VALUES(?, ?, ?, ?, ?)
            """,
            (
                profile["skill_id"],
                normalized_domain_key,
                dataset_scope,
                profile["skill_name"],
                json.dumps(profile, ensure_ascii=False),
            ),
        )
        return profile

    def _build_profile(
        self,
        *,
        domain_key: str,
        datasets: list[dict[str, Any]],
        dataset_scope: str,
        allow_network_enrichment: bool,
    ) -> dict[str, Any]:
        if self.llm_client.is_ready:
            try:
                return self._build_profile_with_llm(
                    domain_key=domain_key,
                    datasets=datasets,
                    dataset_scope=dataset_scope,
                    allow_network_enrichment=allow_network_enrichment,
                )
            except Exception:
                pass
        return self._build_profile_heuristically(
            domain_key=domain_key,
            datasets=datasets,
            dataset_scope=dataset_scope,
            allow_network_enrichment=allow_network_enrichment,
        )

    def _build_profile_with_llm(
        self,
        *,
        domain_key: str,
        datasets: list[dict[str, Any]],
        dataset_scope: str,
        allow_network_enrichment: bool,
    ) -> dict[str, Any]:
        dataset_brief = []
        for dataset in datasets:
            dataset_brief.append(
                {
                    "dataset_name": dataset["dataset_name"],
                    "table_name": dataset["table_name"],
                    "row_count": dataset.get("row_count", 0),
                    "columns": [
                        {
                            "name": column["column_name"],
                            "type": column["inferred_type"],
                            "samples": column.get("sample_values", [])[:3],
                        }
                        for column in dataset.get("columns", [])
                    ],
                }
            )

        prompt = (
            "You are generating a dataset-specific SQL skill profile.\n"
            "Return one JSON object only.\n"
            "The JSON must contain these keys: "
            "skill_name, domain_focus, problem_statement, key_entities, metrics, dimensions, "
            "join_hints, filter_hints, business_rules, sql_guardrails, "
            "requires_external_context, network_enrichment_plan.\n"
            f"Domain key: {domain_key}\n"
            f"Allow network enrichment: {str(allow_network_enrichment).lower()}\n"
            f"Dataset scope: {dataset_scope}\n"
            f"Dataset summary: {json.dumps(dataset_brief, ensure_ascii=False)}\n"
            "Focus on text-to-SQL generation. Use concise lists. Do not include markdown."
        )
        payload = self.llm_client.generate_json(prompt)
        return self._sanitize_profile_payload(
            domain_key=domain_key,
            dataset_scope=dataset_scope,
            payload=payload,
            source="llm",
            fallback_datasets=datasets,
            allow_network_enrichment=allow_network_enrichment,
        )

    def _build_profile_heuristically(
        self,
        *,
        domain_key: str,
        datasets: list[dict[str, Any]],
        dataset_scope: str,
        allow_network_enrichment: bool,
    ) -> dict[str, Any]:
        numeric_columns: list[str] = []
        dimension_columns: list[str] = []
        join_hints: list[str] = []
        filter_hints: list[str] = []
        key_entities: list[str] = []

        column_occurrences: dict[str, list[str]] = {}
        for dataset in datasets:
            key_entities.append(dataset["table_name"])
            for column in dataset.get("columns", []):
                column_name = column["column_name"]
                inferred_type = column.get("inferred_type", "text")
                column_occurrences.setdefault(column_name, []).append(dataset["table_name"])
                if inferred_type in {"integer", "float"}:
                    numeric_columns.append(column_name)
                else:
                    dimension_columns.append(column_name)
                if any(token in column_name.lower() for token in ("date", "time", "region", "category", "status", "type")):
                    filter_hints.append(f"Consider filtering by {column_name}.")

        for column_name, tables in column_occurrences.items():
            if len(tables) > 1:
                unique_tables = ", ".join(sorted(set(tables)))
                join_hints.append(f"Join on {column_name} when combining {unique_tables}.")

        metric_candidates = self._prioritize_names(numeric_columns, ("amount", "sales", "revenue", "price", "cost", "count", "qty"))
        dimension_candidates = self._prioritize_names(
            dimension_columns,
            ("date", "region", "category", "city", "status", "name", "type"),
        )

        requires_external_context = allow_network_enrichment and len(metric_candidates) <= 1
        network_plan = []
        if requires_external_context:
            network_plan = [
                "Retrieve business definitions for domain metrics and dimensions.",
                "Verify public taxonomy or coding standards referenced by the dataset.",
            ]

        payload = {
            "skill_name": f"{self._titleize(domain_key)} Dataset SQL Skill",
            "domain_focus": f"Schema-aware SQL generation for {domain_key}",
            "problem_statement": "Translate business questions into safe read-only SQL using the uploaded dataset schema.",
            "key_entities": self._dedupe(key_entities)[:6],
            "metrics": metric_candidates[:6] or ["count(*)"],
            "dimensions": dimension_candidates[:6],
            "join_hints": self._dedupe(join_hints)[:6],
            "filter_hints": self._dedupe(filter_hints)[:6],
            "business_rules": [
                "Prefer columns and relationships observed in uploaded datasets over assumptions.",
                "Keep the aggregation grain explicit in every generated query.",
            ],
            "sql_guardrails": [
                "Generate read-only SQL only.",
                "Use explicit aliases for aggregated fields.",
                "Avoid referencing tables or columns that do not exist in the profiled datasets.",
            ],
            "requires_external_context": requires_external_context,
            "network_enrichment_plan": network_plan,
        }
        return self._sanitize_profile_payload(
            domain_key=domain_key,
            dataset_scope=dataset_scope,
            payload=payload,
            source="heuristic",
            fallback_datasets=datasets,
            allow_network_enrichment=allow_network_enrichment,
        )

    def _sanitize_profile_payload(
        self,
        *,
        domain_key: str,
        dataset_scope: str,
        payload: dict[str, Any],
        source: str,
        fallback_datasets: list[dict[str, Any]],
        allow_network_enrichment: bool,
    ) -> dict[str, Any]:
        fallback = None
        if source == "llm":
            fallback = self._build_profile_heuristically(
                domain_key=domain_key,
                datasets=fallback_datasets,
                dataset_scope=dataset_scope,
                allow_network_enrichment=allow_network_enrichment,
            )

        def list_value(key: str) -> list[str]:
            value = payload.get(key)
            if isinstance(value, list):
                return [str(item).strip() for item in value if str(item).strip()]
            if isinstance(value, str) and value.strip():
                return [value.strip()]
            return list((fallback or {}).get(key, []))

        scope_hash = dataset_scope.split(":", 1)[-1]
        return {
            "skill_id": f"skill_{domain_key}_{scope_hash[:12]}",
            "skill_name": str(payload.get("skill_name") or (fallback or {}).get("skill_name") or f"{self._titleize(domain_key)} SQL Skill"),
            "domain_focus": str(payload.get("domain_focus") or (fallback or {}).get("domain_focus") or ""),
            "problem_statement": str(payload.get("problem_statement") or (fallback or {}).get("problem_statement") or ""),
            "key_entities": list_value("key_entities"),
            "metrics": list_value("metrics"),
            "dimensions": list_value("dimensions"),
            "join_hints": list_value("join_hints"),
            "filter_hints": list_value("filter_hints"),
            "business_rules": list_value("business_rules"),
            "sql_guardrails": list_value("sql_guardrails"),
            "requires_external_context": bool(
                payload.get("requires_external_context", (fallback or {}).get("requires_external_context", False))
            ),
            "network_enrichment_plan": list_value("network_enrichment_plan"),
            "source": source,
        }

    @staticmethod
    def _deserialize_skill_profile(row: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = json.loads(row.get("skill_spec_json", "{}"))
        except json.JSONDecodeError:
            payload = {}
        if "skill_id" not in payload:
            payload["skill_id"] = row.get("skill_id", "")
        return payload

    @staticmethod
    def _build_dataset_scope(datasets: list[dict[str, Any]]) -> str:
        dataset_ids = sorted(dataset["dataset_id"] for dataset in datasets)
        digest = hashlib.sha1(",".join(dataset_ids).encode("utf-8")).hexdigest()
        return f"sha1:{digest}"

    @staticmethod
    def _dedupe(values: list[str]) -> list[str]:
        result: list[str] = []
        seen = set()
        for value in values:
            if value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    @staticmethod
    def _prioritize_names(values: list[str], preferred_tokens: tuple[str, ...]) -> list[str]:
        ranked = sorted(
            CustomDomainSkillService._dedupe(values),
            key=lambda item: (
                0 if any(token in item.lower() for token in preferred_tokens) else 1,
                item.lower(),
            ),
        )
        return ranked

    @staticmethod
    def _titleize(value: str) -> str:
        return " ".join(segment.capitalize() for segment in re.split(r"[_-]+", value) if segment)


class SQLGenerationService:
    def __init__(
        self,
        db: Database | None = None,
        dataset_service: CustomDomainDatasetService | None = None,
        skill_service: CustomDomainSkillService | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.db = db or Database()
        self.dataset_service = dataset_service or CustomDomainDatasetService(db=self.db)
        self.skill_service = skill_service or CustomDomainSkillService(db=self.db, llm_client=llm_client)
        self.llm_client = llm_client or self.skill_service.llm_client

    def generate_sql(
        self,
        *,
        domain_key: str,
        question: str,
        dataset_ids: list[str] | None = None,
        dialect: str = "sqlite",
        allow_skill_generation: bool = True,
        allow_network_enrichment: bool = False,
    ) -> dict[str, Any]:
        normalized_domain_key = CustomDomainDatasetService._normalize_domain_key(domain_key)
        available_datasets = self.dataset_service.list_datasets(domain_key=normalized_domain_key, limit=200)
        if dataset_ids:
            selected_ids = set(dataset_ids)
            datasets = [dataset for dataset in available_datasets if dataset["dataset_id"] in selected_ids]
        else:
            datasets = available_datasets

        if not datasets:
            raise ValueError("no profiled datasets found for the selected domain")

        skill_profile = self.skill_service.get_or_create_skill_profile(
            domain_key=normalized_domain_key,
            datasets=datasets,
            allow_network_enrichment=allow_network_enrichment,
            allow_generation=allow_skill_generation,
        )

        if self.llm_client.is_ready:
            try:
                response = self._generate_with_llm(
                    question=question,
                    dialect=dialect,
                    datasets=datasets,
                    skill_profile=skill_profile,
                )
                sql = self._ensure_safe_readonly_sql(str(response.get("sql", "")))
                allowed_tables = {dataset["table_name"] for dataset in datasets}
                used_tables = self._sanitize_string_list(response.get("used_tables"))
                referenced_tables = self._extract_table_names(sql)
                if used_tables and not set(used_tables).issubset(allowed_tables):
                    raise ValueError("generated SQL referenced an unknown table")
                if referenced_tables and not referenced_tables.issubset(allowed_tables):
                    raise ValueError("generated SQL referenced a non-profiled table")
                used_tables = used_tables or sorted(referenced_tables) or [dataset["table_name"] for dataset in datasets]
                assumptions = self._sanitize_string_list(response.get("assumptions"))
                validation_notes = self._sanitize_string_list(response.get("validation_notes"))
                return {
                    "domain_key": normalized_domain_key,
                    "dialect": dialect,
                    "sql": sql,
                    "used_tables": used_tables,
                    "assumptions": assumptions,
                    "validation_notes": validation_notes,
                    "skill_profile": skill_profile,
                    "datasets_considered": [dataset["dataset_id"] for dataset in datasets],
                }
            except Exception:
                pass

        sql, used_tables, assumptions, validation_notes = self._build_fallback_sql(
            question=question,
            datasets=datasets,
            dialect=dialect,
        )
        return {
            "domain_key": normalized_domain_key,
            "dialect": dialect,
            "sql": sql,
            "used_tables": used_tables,
            "assumptions": assumptions,
            "validation_notes": validation_notes,
            "skill_profile": skill_profile,
            "datasets_considered": [dataset["dataset_id"] for dataset in datasets],
        }

    def _generate_with_llm(
        self,
        *,
        question: str,
        dialect: str,
        datasets: list[dict[str, Any]],
        skill_profile: dict[str, Any],
    ) -> dict[str, Any]:
        dataset_brief = []
        for dataset in datasets:
            dataset_brief.append(
                {
                    "table_name": dataset["table_name"],
                    "row_count": dataset.get("row_count", 0),
                    "columns": dataset.get("columns", []),
                }
            )
        prompt = (
            "You are a careful text-to-SQL assistant.\n"
            "Return one JSON object only with keys: sql, used_tables, assumptions, validation_notes.\n"
            "Rules:\n"
            "- Generate read-only SQL only.\n"
            "- Use only profiled tables and columns.\n"
            "- Prefer explicit aggregation aliases.\n"
            f"- SQL dialect: {dialect}\n"
            f"Question: {question}\n"
            f"Skill profile: {json.dumps(skill_profile, ensure_ascii=False)}\n"
            f"Dataset schema: {json.dumps(dataset_brief, ensure_ascii=False)}\n"
        )
        return self.llm_client.generate_json(prompt)

    def _build_fallback_sql(
        self,
        *,
        question: str,
        datasets: list[dict[str, Any]],
        dialect: str,
    ) -> tuple[str, list[str], list[str], list[str]]:
        dataset = datasets[0]
        columns = dataset.get("columns", [])
        numeric_columns = [column["column_name"] for column in columns if column.get("inferred_type") in {"integer", "float"}]
        dimension_columns = [
            column["column_name"] for column in columns if column.get("inferred_type") not in {"integer", "float", "boolean"}
        ]
        question_lower = question.lower()

        metric = self._choose_metric(question_lower, numeric_columns)
        dimension = self._choose_dimension(question_lower, dimension_columns)
        table_name = dataset["table_name"]

        if metric and dimension:
            alias = f"total_{self._safe_alias(metric)}"
            sql = (
                f"SELECT {dimension}, SUM({metric}) AS {alias}\n"
                f"FROM {table_name}\n"
                f"GROUP BY {dimension}\n"
                f"ORDER BY {alias} DESC\n"
                "LIMIT 20;"
            )
            assumptions = [f"Aggregated {metric} by {dimension} from {table_name}."]
        elif metric:
            alias = f"total_{self._safe_alias(metric)}"
            sql = f"SELECT SUM({metric}) AS {alias}\nFROM {table_name};"
            assumptions = [f"Used {metric} as the primary measure from {table_name}."]
        elif any(token in question_lower for token in ("count", "how many", "\u6570\u91cf", "\u7edf\u8ba1")):
            sql = f"SELECT COUNT(*) AS total_rows\nFROM {table_name};"
            assumptions = [f"Counted rows from {table_name} because no numeric measure was inferred."]
        else:
            projection = ", ".join(column["column_name"] for column in columns[: min(6, len(columns))]) or "*"
            sql = f"SELECT {projection}\nFROM {table_name}\nLIMIT 20;"
            assumptions = [f"Returned a preview from {table_name} because no aggregation intent was inferred."]

        if any(token in question_lower for token in ("top", "rank", "\u6309", "\u6392\u5e8f")) and "ORDER BY" not in sql:
            sql = sql.rstrip(";") + "\nORDER BY 1 DESC\nLIMIT 20;"

        validation_notes = [
            f"Validated as read-only {dialect} SQL.",
            f"Fallback generation used dataset {table_name}.",
        ]
        return self._ensure_safe_readonly_sql(sql), [table_name], assumptions, validation_notes

    @staticmethod
    def _ensure_safe_readonly_sql(sql: str) -> str:
        candidate = sql.strip()
        if not candidate:
            raise ValueError("generated SQL is empty")
        without_comments = re.sub(r"/\*.*?\*/", " ", candidate, flags=re.DOTALL)
        without_comments = re.sub(r"--[^\r\n]*", " ", without_comments).strip()
        statements = [stmt.strip() for stmt in without_comments.split(";") if stmt.strip()]
        if len(statements) != 1:
            raise ValueError("only a single read-only SQL statement is allowed")
        normalized = statements[0].lower()
        if not normalized.startswith(("select", "with", "explain")):
            raise ValueError("only read-only SQL statements are allowed")
        for token in PROHIBITED_SQL_TOKENS:
            if re.search(rf"\b{re.escape(token)}\b", normalized):
                raise ValueError(f"unsafe SQL token detected: {token}")
        return candidate

    @staticmethod
    def _sanitize_string_list(value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        return []

    @staticmethod
    def _choose_metric(question_lower: str, numeric_columns: list[str]) -> str | None:
        prioritized = CustomDomainSkillService._prioritize_names(
            numeric_columns,
            ("sales", "revenue", "amount", "price", "cost", "count", "qty"),
        )
        for column in prioritized:
            if column.lower() in question_lower:
                return column
        return prioritized[0] if prioritized else None

    @staticmethod
    def _choose_dimension(question_lower: str, dimension_columns: list[str]) -> str | None:
        prioritized = CustomDomainSkillService._prioritize_names(
            dimension_columns,
            ("date", "region", "category", "city", "status", "type", "name"),
        )
        for column in prioritized:
            if column.lower() in question_lower:
                return column
        return prioritized[0] if prioritized else None

    @staticmethod
    def _safe_alias(value: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_]+", "_", value.strip().lower()).strip("_") or "metric"

    @staticmethod
    def _extract_table_names(sql: str) -> set[str]:
        cte_names = {
            match.group(1)
            for match in re.finditer(r"(?:with|,)\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+as\s*\(", sql, flags=re.IGNORECASE)
        }
        referenced = {
            match.group(1).strip("`\"[]")
            for match in re.finditer(r"\b(?:from|join)\s+([`\"\[]?[a-zA-Z_][a-zA-Z0-9_]*[`\"\]]?)", sql, flags=re.IGNORECASE)
        }
        return {name for name in referenced if name not in cte_names}
