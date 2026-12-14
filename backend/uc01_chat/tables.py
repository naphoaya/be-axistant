"""AG-02 on tables of the processed store, queried with DuckDB.

The ingestion writes the numbers of known Excel reports as Parquet next to the report
(axistant_ingest.tables in be-ptt-qshe-data-prep):

    บบญ/UC01/UC01-8/Input/common-kb/202604.xlsx.tables/fx_purchase_monthly.parquet

A user sees the rows of a report under the rule of the search index: a report in common-kb is for every
user of the UC; a report in any other folder group (department-kb) is for users of its scope (the third
folder, UC01-8 -> UC-01-8) in its owner department (the first folder). Every query runs in a new
in-memory database: the user's files of each
table are loaded, then file access is turned off and the settings are locked before the SELECT of the
model runs. A table the user has no file of is still there, empty, so the same SQL works for everyone.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from backend.uc01_chat.analytical import QueryResult

logger = logging.getLogger(__name__)

MARK = ".tables/"
TABLE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
SCOPE_FOLDER = re.compile(r"^UC-?(\d{1,2})-(\d{1,3})$", re.IGNORECASE)
MONTH_LITERAL = re.compile(r"'(\d{4}-\d{2})'")
LATEST_REPORT = re.compile(r"max\s*\(\s*report_month\s*\)", re.IGNORECASE)


def parse_name(name: str) -> tuple[str, str] | None:
    """(report path, table) of <report>.tables/<table>.parquet, or None."""
    if MARK not in name or not name.endswith(".parquet"):
        return None
    report, rest = name.rsplit(MARK, 1)
    table = rest[: -len(".parquet")]
    if "/" in rest or not TABLE_NAME.match(table):
        return None
    return report, table


PUBLIC_GROUPS = {"common-kb"}


def folder_group_of(path: str) -> str:
    """Folder group of <department>/<UC>/<scope>/input/<group>/.../<file>, "" when the file is in input."""
    parts = path.split("/")
    return parts[4].lower() if len(parts) > 5 and parts[3].lower() == "input" else ""


def is_visible(report: str, scopes: set[str], department: str | None) -> bool:
    if folder_group_of(report) in PUBLIC_GROUPS:
        return True
    return scope_of(report) in scopes and bool(department) and report.split("/")[0] == department


def scope_of(path: str) -> str | None:
    """Scope code of <department>/<UC>/<scope>/input/..., as the ingestion names it."""
    parts = path.split("/")
    if len(parts) < 5 or parts[3].lower() != "input":
        return None
    match = SCOPE_FOLDER.match(parts[2])
    return f"UC-{int(match.group(1)):02d}-{int(match.group(2))}" if match else None


@dataclass(frozen=True, order=True)
class TableFile:
    name: str  # path in the store: <report>.tables/<table>.parquet
    path: Path  # local copy

    @property
    def report(self) -> str:
        return self.name.rsplit(MARK, 1)[0]

    @property
    def table(self) -> str:
        return PurePosixPath(self.name).stem

    @property
    def scope(self) -> str | None:
        return scope_of(self.name)

    def visible_to(self, scopes: set[str], department: str | None) -> bool:
        return is_visible(self.report, scopes, department)


class LocalTables:
    """A local folder laid out like the processed store (development and tests)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _scan(self) -> list[TableFile]:
        files = []
        for path in self.root.rglob("*.parquet"):
            name = path.relative_to(self.root).as_posix()
            if parse_name(name):
                files.append(TableFile(name, path))
        return sorted(files)

    async def files(self) -> list[TableFile]:
        return await asyncio.to_thread(self._scan)


class BlobTables:
    """Tables of the processed store (async ContainerClient), kept in a local cache. The listing is
    refreshed every refresh_seconds and a blob is downloaded again only when its ETag changes."""

    def __init__(
        self,
        container_client,
        cache_dir: str | Path,
        refresh_seconds: float = 300,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.container = container_client
        self.cache_dir = Path(cache_dir)
        self.refresh_seconds = refresh_seconds
        self.clock = clock
        self._files: list[TableFile] = []
        self._etags: dict[str, str] = {}
        self._listed_at: float | None = None
        self._lock = asyncio.Lock()

    def _local(self, name: str) -> Path:
        return self.cache_dir / f"{hashlib.sha256(name.encode('utf-8')).hexdigest()[:32]}.parquet"

    async def _download(self, name: str, target: Path) -> None:
        downloader = await self.container.download_blob(name)
        data = await downloader.readall()
        partial = target.with_suffix(".part")
        partial.write_bytes(data)
        partial.replace(target)

    async def _refresh(self) -> list[TableFile]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        files = []
        async for blob in self.container.list_blobs():
            if not parse_name(blob.name):
                continue
            local = self._local(blob.name)
            if self._etags.get(blob.name) != blob.etag or not local.exists():
                await self._download(blob.name, local)
                self._etags[blob.name] = blob.etag
            files.append(TableFile(blob.name, local))
        return sorted(files)

    async def files(self) -> list[TableFile]:
        async with self._lock:
            if self._listed_at is None or self.clock() - self._listed_at >= self.refresh_seconds:
                try:
                    self._files = await self._refresh()
                except Exception:
                    if self._listed_at is None:
                        raise
                    logger.warning("Listing tables failed; the previous list is used", exc_info=True)
                self._listed_at = self.clock()
            return self._files


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


class TablesExecutor:
    """SqlExecutor over Parquet tables. The SQL is DuckDB's."""

    dialect = "duckdb"

    def __init__(
        self,
        source,
        max_rows: int = 200,
        timeout_seconds: float = 30,
        schema_doc_path: str | None = None,
        memory_limit: str = "512MB",
    ):
        self.source = source
        self.max_rows = max_rows
        self.timeout_seconds = timeout_seconds
        self.schema_doc_path = schema_doc_path
        self.memory_limit = memory_limit
        self._schema: tuple[tuple, str] | None = None

    @staticmethod
    def _by_table(files: list[TableFile]) -> dict[str, list[TableFile]]:
        tables: dict[str, list[TableFile]] = {}
        for f in files:
            tables.setdefault(f.table, []).append(f)
        return dict(sorted(tables.items()))

    def _connect(self):
        import duckdb

        return duckdb.connect(":memory:", config={"threads": "2", "memory_limit": self.memory_limit})

    def _load(
        self, con, files: list[TableFile], scopes: set[str], department: str | None
    ) -> dict[str, list[TableFile]]:
        visible: dict[str, list[TableFile]] = {}
        for table, all_files in self._by_table(files).items():
            mine = [f for f in all_files if f.visible_to(scopes, department)]
            paths = ", ".join(_literal(str(f.path)) for f in (mine or all_files[:1]))
            con.execute(
                f'CREATE TABLE "{table}" AS SELECT * FROM read_parquet([{paths}], union_by_name = true)'
                + ("" if mine else " LIMIT 0")
            )
            visible[table] = mine
        return visible

    def _sources(self, con, sql: str, columns: list[str], rows: list[list], loaded: dict[str, list[TableFile]]) -> list[str]:
        """Report files behind the result: the report_file column when the result has it, otherwise the
        reports of the tables in the SQL, narrowed by the report months it names or by max(report_month)."""
        if "report_file" in columns:
            i = columns.index("report_file")
            return list(dict.fromkeys(r[i] for r in rows if r[i]))
        months = set(MONTH_LITERAL.findall(sql))
        reports: dict[str, str] = {}
        for table in loaded:
            if not re.search(rf"\b{table}\b", sql, re.IGNORECASE):
                continue
            names = {c[0] for c in con.execute(f'DESCRIBE "{table}"').fetchall()}
            if "report_file" not in names:
                continue
            month = "report_month" if "report_month" in names else "NULL"
            for report, report_month in con.execute(f'SELECT DISTINCT report_file, {month} FROM "{table}"').fetchall():
                reports[report] = report_month or ""
        if months and any(m in months for m in reports.values()):
            reports = {r: m for r, m in reports.items() if m in months}
        elif LATEST_REPORT.search(sql) and reports:
            newest = max(reports.values())
            reports = {r: m for r, m in reports.items() if m == newest}
        return sorted(reports, key=lambda r: reports[r], reverse=True)

    def _run(self, sql: str, files: list[TableFile], scopes: set[str], department: str | None = None) -> QueryResult:
        import duckdb

        con = self._connect()
        timer = threading.Timer(self.timeout_seconds, con.interrupt)
        try:
            loaded = self._load(con, files, scopes, department)
            con.execute("SET enable_external_access = false")
            con.execute("SET lock_configuration = true")
            timer.start()
            try:
                cursor = con.execute(sql)
                columns = [d[0] for d in cursor.description or []]
                fetched = cursor.fetchmany(self.max_rows + 1) if columns else []
            except duckdb.InterruptException:
                raise TimeoutError(f"The query was stopped after {self.timeout_seconds:g} seconds") from None
            rows = [list(r) for r in fetched[: self.max_rows]]
            return QueryResult(
                columns=columns,
                rows=rows,
                truncated=len(fetched) > self.max_rows,
                sources=self._sources(con, sql, columns, rows, loaded),
            )
        finally:
            timer.cancel()
            con.close()

    async def has_data(self, scopes: list[str], department: str | None = None) -> bool:
        """Whether the user of these scopes and department sees any table file."""
        wanted = set(scopes)
        return any(f.visible_to(wanted, department) for f in await self.source.files())

    async def execute(self, sql: str, session_context: dict[str, str]) -> QueryResult:
        files = await self.source.files()
        scopes = {s.strip() for s in session_context.get("scopes", "").split(",") if s.strip()}
        department = session_context.get("department") or None
        return await asyncio.to_thread(self._run, sql, files, scopes, department)

    def _columns(self, files: list[TableFile]) -> str:
        con = self._connect()
        try:
            lines = []
            for table, table_files in self._by_table(files).items():
                described = con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet({_literal(str(table_files[0].path))})"
                ).fetchall()
                lines.append(f"- {table}({', '.join(f'{c[0]} {c[1]}' for c in described)})")
            return "\n".join(lines) or "(ยังไม่มีตาราง)"
        finally:
            con.close()

    async def schema_text(self) -> str:
        """Columns of every table (read from the first file of each), then the description file."""
        files = await self.source.files()
        key = tuple(sorted((t, fs[0].name) for t, fs in self._by_table(files).items()))
        if self._schema is None or self._schema[0] != key:
            text = await asyncio.to_thread(self._columns, files)
            doc = self.schema_doc_path
            if doc and Path(doc).exists():
                text += "\n\n" + Path(doc).read_text(encoding="utf-8").strip()
            self._schema = (key, text)
        return self._schema[1]
