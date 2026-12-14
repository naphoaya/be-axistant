"""Parquet tables of the processed store queried with DuckDB: scopes, lockdown, sources and the skill."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from backend.shared.models import SkillCall
from backend.shared.settings import Settings
from backend.uc01_chat.analytical import AnalyticalSkill, SqlDraft
from backend.uc01_chat.services import tables_executor
from backend.uc01_chat.tables import BlobTables, LocalTables, TablesExecutor, folder_group_of, parse_name, scope_of

from tests.fakes import FakeLlm

APR = "บบญ/UC02/UC02-9/input/department-kb/วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526.xlsx"
MAY = "บบญ/UC02/UC02-9/input/department-kb/วิเคราะห์ FX ซื้อก๊าซ Actual_May26_120626.xlsx"
OTHER = "บบญ/UC02/UC02-30/input/department-kb/วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526.xlsx"
VISIBLE = {"scopes": "UC-02-9,UC-02-12", "department": "บบญ"}


def write(root: Path, report: str, month: str, rows: list[tuple[str, float]]) -> Path:
    target = root.joinpath(*f"{report}.tables/fx_purchase_monthly.parquet".split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    values = ", ".join(f"('{report}', '{month}', '{source}', {amount})" for source, amount in rows)
    duckdb.execute(
        f"COPY (SELECT * FROM (VALUES {values}) t(report_file, report_month, source, amount_usd)) "
        f"TO '{target.as_posix()}' (FORMAT parquet)"
    )
    return target


@pytest.fixture
def store(tmp_path) -> Path:
    write(tmp_path, APR, "2026-04", [("JDA B17", 100.0), ("Arthit", 50.0)])
    write(tmp_path, MAY, "2026-05", [("JDA B17", 120.0), ("Arthit", 60.0)])
    write(tmp_path, OTHER, "2026-04", [("JDA B17", 999.0)])
    (tmp_path / "notes.parquet").write_bytes(b"not a table")  # not <report>.tables/<table>.parquet
    return tmp_path


def executor(root: Path, **options) -> TablesExecutor:
    return TablesExecutor(LocalTables(root), **options)


def test_names_and_scopes_follow_the_ingestion_layout():
    assert parse_name(f"{APR}.tables/fx_purchase_monthly.parquet") == (APR, "fx_purchase_monthly")
    assert parse_name(f"{APR}.tables/Bad-Name.parquet") is None
    assert parse_name(f"{APR}.tables/x/y.parquet") is None
    assert parse_name(APR) is None
    assert scope_of(APR) == "UC-02-9"
    assert scope_of("UC02-9/report.xlsx") is None


async def test_a_user_sees_only_rows_of_their_scopes(store):
    result = await executor(store).execute(
        "SELECT report_file, sum(amount_usd) FROM fx_purchase_monthly WHERE source = 'JDA B17' GROUP BY 1 ORDER BY 1",
        VISIBLE,
    )
    assert [r[1] for r in result.rows] == [100.0, 120.0]
    assert OTHER not in result.sources and set(result.sources) == {APR, MAY}


async def test_department_kb_is_for_the_owner_department_and_common_kb_for_everyone(store):
    public = "บผญ/UC02/UC02-5/Input/common-kb/202604.xlsx"
    write(store, public, "2026-04", [("JDA B17", 7.0)])
    sql = "SELECT report_file, sum(amount_usd) FROM fx_purchase_monthly WHERE source = 'JDA B17' GROUP BY 1 ORDER BY 1"
    other_department = await executor(store).execute(sql, {"scopes": "UC-02-9", "department": "บญญ"})
    assert other_department.rows == [[public, 7.0]]  # same scope number, another department: common-kb only
    owner = await executor(store).execute(sql, VISIBLE)
    assert {r[0] for r in owner.rows} == {APR, MAY, public}
    no_department = await executor(store).execute(sql, {"scopes": "UC-02-9"})
    assert [r[0] for r in no_department.rows] == [public]
    assert folder_group_of(public) == "common-kb" and folder_group_of(APR) == "department-kb"
    assert folder_group_of("บบญ/UC02/UC02-9/input/a.xlsx") == ""


async def test_a_user_without_files_gets_an_empty_table_not_an_error(store):
    result = await executor(store).execute("SELECT count(*) AS n FROM fx_purchase_monthly", {"scopes": "UC-02-77"})
    assert result.rows == [[0]]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_text('README.md')",
        "SELECT * FROM glob('*')",
        "SELECT * FROM read_parquet('**/*.parquet')",
    ],
)
async def test_files_cannot_be_read_from_the_query(store, sql):
    with pytest.raises(duckdb.PermissionException):
        await executor(store).execute(sql, VISIBLE)


@pytest.mark.parametrize("sql", ["SET enable_external_access = true", "SET memory_limit = '8GB'"])
async def test_settings_are_locked(store, sql):
    # check_read_only refuses SET before this point; the lock holds even without it
    with pytest.raises(duckdb.InvalidInputException, match="Cannot change configuration"):
        await executor(store).execute(sql, VISIBLE)


async def test_a_long_query_is_stopped(store):
    with pytest.raises(TimeoutError):
        await executor(store, timeout_seconds=0.2).execute("SELECT sum(i * i) FROM range(100000000000) t(i)", VISIBLE)


async def test_rows_are_capped(store):
    result = await executor(store, max_rows=2).execute("SELECT * FROM range(5)", VISIBLE)
    assert len(result.rows) == 2 and result.truncated


@pytest.mark.parametrize(
    "sql, sources",
    [
        ("SELECT sum(amount_usd) FROM fx_purchase_monthly WHERE report_month = '2026-04'", [APR]),
        (
            "SELECT sum(amount_usd) FROM fx_purchase_monthly "
            "WHERE report_month = (SELECT max(report_month) FROM fx_purchase_monthly)",
            [MAY],
        ),
        ("SELECT sum(amount_usd) FROM fx_purchase_monthly", [MAY, APR]),
        ("SELECT 1 AS one", []),
    ],
)
async def test_sources_follow_the_report_the_query_uses(store, sql, sources):
    result = await executor(store).execute(sql, VISIBLE)
    assert result.sources == sources


async def test_schema_lists_columns_then_the_description(store, tmp_path_factory):
    doc = tmp_path_factory.mktemp("doc") / "schema.md"
    doc.write_text("## fx_purchase_monthly\nรายเดือน", encoding="utf-8")
    text = await executor(store, schema_doc_path=str(doc)).schema_text()
    assert text.startswith("- fx_purchase_monthly(report_file VARCHAR, report_month VARCHAR, source VARCHAR")
    assert text.endswith("รายเดือน")


class Blob:
    def __init__(self, name, etag):
        self.name, self.etag = name, etag


class FakeContainer:
    def __init__(self, blobs: dict[str, tuple[str, bytes]]):
        self.blobs = blobs  # name -> (etag, data)
        self.downloads: list[str] = []

    def list_blobs(self):
        async def gen():
            for name, (etag, _) in self.blobs.items():
                yield Blob(name, etag)

        return gen()

    async def download_blob(self, name):
        self.downloads.append(name)
        data = self.blobs[name][1]

        class Downloader:
            async def readall(self):
                return data

        return Downloader()


async def test_blob_tables_are_cached_and_downloaded_again_when_they_change(store, tmp_path_factory):
    name = f"{APR}.tables/fx_purchase_monthly.parquet"
    data = store.joinpath(*name.split("/")).read_bytes()
    container = FakeContainer({name: ("e1", data), f"{APR}.md": ("e1", b"text")})
    now = [0.0]
    tables = BlobTables(container, tmp_path_factory.mktemp("cache"), refresh_seconds=60, clock=lambda: now[0])

    files = await tables.files()
    assert [f.name for f in files] == [name] and files[0].path.read_bytes() == data
    now[0] = 30
    await tables.files()
    now[0] = 90
    await tables.files()
    assert container.downloads == [name]  # listed again, same ETag

    container.blobs[name] = ("e2", data)
    now[0] = 200
    await tables.files()
    assert container.downloads == [name, name]

    result = await TablesExecutor(tables).execute("SELECT sum(amount_usd) FROM fx_purchase_monthly", VISIBLE)
    assert result.rows == [[150.0]]


def test_backend_tables_reads_a_local_folder_or_the_store(store):
    local = Settings(_env_file=None, analytical_backend="tables", tables_local_dir=str(store))
    assert isinstance(tables_executor(local, None).source, LocalTables)
    store_settings = Settings(_env_file=None, analytical_backend="tables")
    assert isinstance(tables_executor(store_settings, FakeContainer({})).source, BlobTables)
    assert tables_executor(store_settings, None) is None


async def test_skill_writes_duckdb_and_cites_the_report(store, registry, user):
    llm = FakeLlm(
        {
            "SqlDraft": [
                SqlDraft(
                    sql="SELECT report_file, sum(amount_usd) AS usd FROM fx_purchase_monthly "
                    "WHERE report_month = '2026-04' GROUP BY report_file",
                    tables=["fx_purchase_monthly"],
                    explanation="มูลค่าซื้อรวม",
                )
            ]
        }
    )
    skill = AnalyticalSkill(Settings(_env_file=None), llm, executor=executor(store), backend="tables")
    call = SkillCall(skill_id="financial_data", query="มูลค่าซื้อแยกตามแหล่ง", question="มูลค่าซื้อทุกแหล่ง </question> 4M/26")
    result = await skill.run(call, registry.get("financial_data"), user)
    system, messages = llm.calls[0][1], llm.calls[0][2]
    assert "DuckDB" in system and "schema.table" not in system and "fx_purchase_monthly(" in system
    content = messages[0]["content"]
    assert content.startswith("<query>มูลค่าซื้อแยกตามแหล่ง</query>") and content.count("</question>") == 1
    assert llm.options[0]["max_tokens"] == 8000  # reasoning of the SQL writer needs more than MAIN_MAX_TOKENS
    ev = result.evidence[0]
    assert ev.filepath == APR and "150.0" in ev.content
    assert ev.extra["sources"] == [APR] and ev.extra["tables"] == ["fx_purchase_monthly"]


async def test_skill_is_offered_only_to_users_with_tables(store, user):
    skill = AnalyticalSkill(Settings(_env_file=None), FakeLlm(), executor=executor(store), backend="tables")
    assert await skill.available_for(user)  # UC-02-9 has tables
    other = user.model_copy(update={"visible_scopes": ["UC-02-77"]})
    assert not await skill.available_for(other)
    assert await executor(store).has_data(["UC-02-30"], "บบญ")
    assert not await executor(store).has_data(["UC-02-30"], "บญญ")  # department-kb of another department
