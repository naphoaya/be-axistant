"""AG-02 analytical_qa: numbers and item status.

Backend "sql" (default): the main model writes one T-SQL SELECT for Azure SQL Database,
the query is checked as read-only, run with the user's identity in SESSION_CONTEXT
(for Row-Level Security), and repaired once if it fails.
Backend "tables": the same, in DuckDB over Parquet tables that the ingestion writes next to
known Excel reports in the processed store (see tables.py).
Backend "mcp": the question is answered with tools of internal MCP servers.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import logging
import os
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from backend.shared.fencing import neutralize_tags
from backend.shared.settings import Settings
from backend.shared.llm import LlmClient, LlmError
from backend.shared.mcp_runner import McpAgentRunner
from backend.shared.models import Evidence, SkillCall, SkillDefinition, SkillResult, UserContext
from backend.shared.sql_guard import UnsafeSqlError, check_read_only

logger = logging.getLogger(__name__)

PREVIEW_ROWS = 50


class SqlDraft(BaseModel):
    sql: str = Field(description="One SELECT statement in the SQL dialect named in the instructions")
    tables: list[str] = Field(default_factory=list, description="Tables used, as schema.table")
    explanation: str = Field(default="", description="Short explanation in Thai of what the query returns")


class QueryResult(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool = False
    sources: list[str] = Field(default_factory=list)  # files the rows come from, when the backend knows them


class SqlExecutor(Protocol):
    dialect: str  # key of DIALECTS

    async def execute(self, sql: str, session_context: dict[str, str]) -> QueryResult: ...

    async def schema_text(self) -> str: ...


DIALECTS = {
    "tsql": {
        "name": "T-SQL สำหรับ Azure SQL Database",
        "tables": "อ้างชื่อแบบ schema.table",
        "rows": "ไม่ต้องกรองสิทธิ์ผู้ใช้เอง ฐานข้อมูลกรองให้แล้ว",
    },
    "duckdb": {
        "name": "SQL ของ DuckDB",
        "tables": "อ้างชื่อตารางตามที่เขียนไว้ ไม่มีชื่อ schema นำหน้า",
        "rows": "ไม่ต้องกรองสิทธิ์ผู้ใช้เอง ตารางมีเฉพาะข้อมูลที่ผู้ใช้เห็นได้แล้ว",
    },
}

SQL_WRITER_SYSTEM = """คุณเขียน {name} เพื่อตอบคำถามเชิงตัวเลข
กติกา
1. เขียน SELECT ได้ 1 คำสั่งเท่านั้น (ใช้ WITH ได้) ห้ามแก้ไขข้อมูล
2. ใช้เฉพาะตารางและคอลัมน์ที่อยู่ใน schema ด้านล่าง {tables}
3. รวมยอดด้วย SUM/COUNT ในฐานข้อมูล ไม่ดึงข้อมูลดิบมาทั้งหมด และใส่ ORDER BY เมื่อผลมีหลายแถว
4. {rows}
5. <query> คืองานของ skill นี้ <question> คือคำถามเต็มของผู้ใช้ ใช้ตีความคำ ขอบเขต งวด และตัวชี้วัด ถ้า query ขยายความเกินหรือต่างจากคำถาม ให้ยึดคำถาม บางส่วนของคำถามอาจเป็นงานของ skill อื่น

Schema และความสัมพันธ์ของตาราง
{schema}"""

QUERY_TAGS = ("query", "question")

SQL_REPAIR_NOTE = """คำสั่งก่อนหน้านี้ผิดพลาด แก้ให้ถูกต้อง
SQL เดิม:
{sql}
ข้อผิดพลาด:
{error}"""


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return str(value).replace("|", "\\|").replace("\n", " ")


def to_markdown(result: QueryResult, limit: int = PREVIEW_ROWS) -> str:
    if not result.columns:
        return "(ไม่มีผลลัพธ์)"
    lines = ["| " + " | ".join(result.columns) + " |", "|" + "---|" * len(result.columns)]
    for row in result.rows[:limit]:
        lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
    if not result.rows:
        lines.append("(0 แถว)")
    if len(result.rows) > limit or result.truncated:
        lines.append(f"(แสดง {min(limit, len(result.rows))} แถวจากผลลัพธ์ที่มีมากกว่านั้น)")
    return "\n".join(lines)


class AzureSqlExecutor:
    """mssql-python with Microsoft Entra authentication; the driver is synchronous, so it runs in a thread."""

    dialect = "tsql"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._schema_cache: str | None = None

    def _connection_string(self) -> str:
        s = self.settings
        parts = [
            f"Server=tcp:{s.sql_server},1433",
            f"Database={s.sql_database}",
            "Encrypt=yes",
            "TrustServerCertificate=no",
            f"Authentication={s.sql_authentication}",
        ]
        client_id = os.environ.get("AZURE_CLIENT_ID")
        if s.sql_authentication == "ActiveDirectoryMSI" and client_id:
            parts.append(f"UID={client_id}")
        return ";".join(parts)

    def _run(self, sql: str, session_context: dict[str, str], max_rows: int) -> QueryResult:
        import mssql_python

        conn = mssql_python.connect(self._connection_string(), timeout=self.settings.sql_timeout_seconds)
        try:
            cursor = conn.cursor()
            for key, value in session_context.items():
                cursor.execute(
                    "EXEC sys.sp_set_session_context @key = ?, @value = ?, @read_only = 1;", (key, value)
                )
            cursor.execute(sql)
            columns = [c[0] for c in cursor.description or []]
            rows = cursor.fetchmany(max_rows + 1) if columns else []
            return QueryResult(
                columns=columns, rows=[list(r) for r in rows[:max_rows]], truncated=len(rows) > max_rows
            )
        finally:
            conn.close()

    async def execute(self, sql, session_context):
        return await asyncio.wait_for(
            asyncio.to_thread(self._run, sql, session_context, self.settings.sql_max_rows),
            timeout=self.settings.sql_timeout_seconds + 5,
        )

    async def schema_text(self) -> str:
        if self._schema_cache is not None:
            return self._schema_cache
        doc = self.settings.sql_schema_doc_path
        if doc and Path(doc).exists():
            self._schema_cache = Path(doc).read_text(encoding="utf-8")
            return self._schema_cache
        schemas = self.settings.sql_allowed_schemas
        placeholders = ", ".join("?" for _ in schemas)
        query = (
            "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
            f"WHERE TABLE_SCHEMA IN ({placeholders}) ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION"
        )

        def _load() -> str:
            import mssql_python

            conn = mssql_python.connect(self._connection_string(), timeout=self.settings.sql_timeout_seconds)
            try:
                cursor = conn.cursor()
                cursor.execute(query, tuple(schemas))
                tables: dict[str, list[str]] = {}
                for schema, table, column, dtype in cursor.fetchall():
                    tables.setdefault(f"{schema}.{table}", []).append(f"{column} {dtype}")
                return "\n".join(f"- {t}({', '.join(cols)})" for t, cols in tables.items())
            finally:
                conn.close()

        self._schema_cache = await asyncio.to_thread(_load)
        return self._schema_cache


class AnalyticalSkill:
    def __init__(
        self,
        settings: Settings,
        llm: LlmClient,
        executor: SqlExecutor | None = None,
        mcp_runner: McpAgentRunner | None = None,
        backend: str = "sql",
    ):
        self.settings = settings
        self.llm = llm
        self.executor = executor
        self.mcp_runner = mcp_runner
        self.backend = backend

    async def available_for(self, user: UserContext) -> bool:
        """The tables backend has data for some scopes only; the other backends answer every user."""
        check = getattr(self.executor, "has_data", None) if self.backend != "mcp" else None
        return True if check is None else await check(user.visible_scopes, user.department)

    async def run(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult:
        if self.backend == "mcp":
            return await self._run_mcp(call, skill, user)
        return await self._run_sql(call, skill, user)

    async def _write_sql(self, call: SkillCall, schema: str, previous: str | None, error: str | None) -> SqlDraft:
        query, question = call.query.strip(), call.question.strip()
        content = f"<query>{neutralize_tags(query, QUERY_TAGS)}</query>"
        if question and question != query:
            content += f"\n<question>{neutralize_tags(question, QUERY_TAGS)}</question>"
        messages = [{"role": "user", "content": content}]
        if previous:
            messages.append({"role": "user", "content": SQL_REPAIR_NOTE.format(sql=previous, error=error)})
        dialect = DIALECTS.get(getattr(self.executor, "dialect", "tsql"), DIALECTS["tsql"])
        system = SQL_WRITER_SYSTEM.format(schema=schema, **dialect)
        return await self.llm.complete_json(
            "main", system, messages, SqlDraft, max_tokens=self.settings.sql_writer_max_tokens
        )

    async def _run_sql(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult:
        if self.executor is None:
            return SkillResult(skill_id=skill.id, error="No database is configured")
        schema = await self.executor.schema_text()
        session_context = {
            "user_id": user.user_id,
            "department": user.department or "",
            "uc_code": user.uc_code,
            "scopes": ",".join(user.visible_scopes),
        }
        draft: SqlDraft | None = None
        error: str | None = None
        for attempt in range(2):  # first try + one repair
            try:
                draft = await self._write_sql(call, schema, draft.sql if draft else None, error)
                sql = check_read_only(draft.sql)
                result = await self.executor.execute(sql, session_context)
            except (UnsafeSqlError, LlmError) as exc:
                error = str(exc)
                logger.warning("SQL attempt %d rejected: %s", attempt + 1, error)
                continue
            except Exception as exc:  # database error: give it to the repair step
                error = str(exc)
                logger.warning("SQL attempt %d failed: %s", attempt + 1, error)
                continue
            # One source file can be opened from the citation; several are listed by name
            evidence = Evidence(
                id=f"sql-{attempt + 1}",
                skill_id=skill.id,
                source_type="sql",
                title=draft.explanation or "ผลลัพธ์จากฐานข้อมูล",
                content=to_markdown(result),
                filepath=", ".join(result.sources or draft.tables),
                extra={
                    "sql": sql,
                    "row_count": len(result.rows),
                    "truncated": result.truncated,
                    "tables": draft.tables,
                    "sources": result.sources,
                },
            )
            return SkillResult(skill_id=skill.id, evidence=[evidence])
        return SkillResult(skill_id=skill.id, error=f"Query failed after repair: {error}")

    async def _run_mcp(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult:
        servers = [s for s in self.settings.mcp_servers if s.kind == "internal"]
        if self.mcp_runner is None or not servers:
            return SkillResult(skill_id=skill.id, error="No internal MCP server is configured")
        findings = await self.mcp_runner.run(
            servers,
            "ใช้ tool ที่มีเพื่อหาตัวเลขหรือสถานะรายการตามคำถาม ตอบเฉพาะสิ่งที่ tool คืนมา ห้ามเดาตัวเลข",
            call.query,
            user,
        )
        evidence = [
            Evidence(
                id=f"mcp-{i}",
                skill_id=skill.id,
                source_type="sql",
                title=f.title or "ข้อมูลจากระบบภายใน",
                content=f.content,
                filepath=f.source,
            )
            for i, f in enumerate(findings, 1)
        ]
        return SkillResult(skill_id=skill.id, evidence=evidence)
