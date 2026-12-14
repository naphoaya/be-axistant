from backend.uc01_chat.analytical import AnalyticalSkill, QueryResult, SqlDraft
from backend.uc01_chat.knowledge import KnowledgeSkill
from backend.shared.models import SkillCall
from backend.shared.settings import Settings

from tests.fakes import FakeLlm


class FakeSearchResults:
    def __init__(self, docs):
        self.docs = docs

    def __aiter__(self):
        async def gen():
            for d in self.docs:
                yield d

        return gen()


class FakeSearchClient:
    def __init__(self, docs):
        self.docs = docs
        self.kwargs = None

    async def search(self, **kwargs):
        self.kwargs = kwargs
        return FakeSearchResults(self.docs)


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, uc_code="UC-02", **overrides)


async def test_knowledge_skill_filters_and_maps_fields(registry, user):
    client = FakeSearchClient(
        [
            {
                "id": "d1",
                "content": "ข้อความ",
                "title": "ระเบียบการลา",
                "filepath": "UC-02/UC-02-9/documents/leave.pdf",
                "page": 4,
                "@search.reranker_score": 2.5,
            }
        ]
    )
    skill = KnowledgeSkill(settings(), client, FakeLlm())
    result = await skill.run(SkillCall(skill_id="policy", query="วันลา"), registry.get("policy"), user)
    assert "UC-02-9" in client.kwargs["filter"] and "policy" in client.kwargs["filter"]
    assert client.kwargs["query_type"] == "semantic"
    assert client.kwargs["vector_queries"][0].fields == "vector"
    ev = result.evidence[0]
    assert ev.page == "4" and ev.score == 2.5 and ev.filepath.endswith("leave.pdf")


class FakeExecutor:
    def __init__(self, fail_first: bool = False):
        self.fail_first = fail_first
        self.executed: list[tuple[str, dict]] = []

    async def schema_text(self):
        return "- dbo.partner_month_amount(partner_cc nvarchar, period int, amount decimal)"

    async def execute(self, sql, session_context):
        self.executed.append((sql, session_context))
        if self.fail_first and len(self.executed) == 1:
            raise RuntimeError("Invalid column name 'amt'")
        return QueryResult(columns=["partner_cc", "amount"], rows=[["1001020000", "18326.38"]])


async def test_analytical_repairs_sql_once_and_passes_user_context(registry, user):
    llm = FakeLlm(
        {
            "SqlDraft": [
                SqlDraft(sql="SELECT amt FROM dbo.partner_month_amount", tables=["dbo.partner_month_amount"]),
                SqlDraft(sql="SELECT partner_cc, amount FROM dbo.partner_month_amount", tables=["dbo.partner_month_amount"]),
            ]
        }
    )
    executor = FakeExecutor(fail_first=True)
    skill = AnalyticalSkill(settings(), llm, executor=executor)
    result = await skill.run(SkillCall(skill_id="financial_data", query="ยอด ผสญ. ม.ค."), registry.get("financial_data"), user)
    assert len(executor.executed) == 2
    assert executor.executed[1][1]["scopes"] == "UC-02-9,UC-02-12"
    assert "Invalid column name" in llm.calls[1][2][-1]["content"]  # error given to the repair step
    assert "18326.38" in result.evidence[0].content
    assert result.evidence[0].extra["sql"].startswith("SELECT partner_cc")


async def test_analytical_rejects_unsafe_sql_without_running_it(registry, user):
    llm = FakeLlm({"SqlDraft": [SqlDraft(sql="DELETE FROM dbo.x"), SqlDraft(sql="DROP TABLE dbo.x")]})
    executor = FakeExecutor()
    skill = AnalyticalSkill(settings(), llm, executor=executor)
    result = await skill.run(SkillCall(skill_id="financial_data", query="ลบข้อมูล"), registry.get("financial_data"), user)
    assert executor.executed == []
    assert result.error and not result.evidence
