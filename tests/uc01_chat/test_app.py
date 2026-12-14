import json

import pytest

from app import create_app
from backend.shared.acl import StaticAclConfigStore
from backend.shared.models import Citation, OrchestratorResult
from backend.shared.auth.pis import PisClient
from backend.shared.services import Services
from backend.shared.settings import Settings
from tests.conftest import DEV_ACL_PATH


class StubOrchestrator:
    def __init__(self):
        self.seen = None

    async def answer(self, question, history, user):
        self.seen = (question, history, user)
        return OrchestratorResult(
            answer="ลาได้ 10 วัน [doc1]",
            citations=[Citation(title="ระเบียบการลา", filepath="leave.pdf", page="4")],
            intent="knowledge",
            skills_used=["policy"],
        )


def make_app(content=None, **overrides):
    values = dict(
        uc_code="UC-02",
        auth_mode="none",
        dev_department_code="20101234",
        main_deployment="gpt-61-sol-uc2",
    )
    settings = Settings(_env_file=None, **{**values, **overrides})
    orchestrator = StubOrchestrator()
    services = Services(
        settings=settings,
        orchestrator=orchestrator,
        acl_store=StaticAclConfigStore.from_file(DEV_ACL_PATH),
        pis=PisClient(settings),
        content=content(settings) if content else None,
    )
    return create_app(settings, prebuilt=services), orchestrator


async def test_conversation_keeps_old_response_format():
    app, orchestrator = make_app()
    async with app.test_app():
        client = app.test_client()
        response = await client.post(
            "/conversation",
            json={
                "messages": [
                    {"role": "user", "content": "สวัสดี"},
                    {"role": "assistant", "content": "สวัสดีครับ"},
                    {"role": "tool", "content": "{}"},
                    {"role": "user", "content": "ลาพักร้อนได้กี่วัน"},
                ]
            },
        )
        assert response.status_code == 200
        body = await response.get_json()
    question, history, user = orchestrator.seen
    assert question == "ลาพักร้อนได้กี่วัน" and len(history) == 2
    assert user.department == "บบญ" and "UC-02-9" in user.visible_scopes
    messages = body["choices"][0]["messages"]
    assert messages[0]["role"] == "tool" and messages[1]["role"] == "assistant"
    citations = json.loads(messages[0]["content"])["citations"]
    assert citations[0]["filepath"] == "leave.pdf" and citations[0]["page"] == "4"
    assert body["model"] == "gpt-61-sol-uc2"


async def test_response_names_the_deployment_that_writes_the_answer():
    app, _ = make_app(router_deployment="gpt-61-terra-uc2")
    async with app.test_app():
        response = await app.test_client().post(
            "/conversation", json={"messages": [{"role": "user", "content": "ลาพักร้อนได้กี่วัน"}]}
        )
        assert (await response.get_json())["model"] == "gpt-61-terra-uc2"


async def test_response_names_the_main_deployment_when_the_composer_runs_on_main():
    app, _ = make_app(composer_service="main", router_deployment="gpt-61-terra-uc2")
    async with app.test_app():
        for question in ("สวัสดี", "ลาพักร้อนได้กี่วัน"):  # chitchat and answers both run on the composer service
            response = await app.test_client().post("/conversation", json={"messages": [{"role": "user", "content": question}]})
            assert (await response.get_json())["model"] == "gpt-61-sol-uc2"


async def test_conversation_requires_user_message():
    app, _ = make_app()
    async with app.test_app():
        response = await app.test_client().post("/conversation", json={"messages": []})
        assert response.status_code == 400


async def test_easyauth_without_headers_is_rejected():
    app, _ = make_app(auth_mode="easyauth")
    async with app.test_app():
        response = await app.test_client().post("/conversation", json={"messages": [{"role": "user", "content": "x"}]})
        assert response.status_code == 401


async def test_department_without_scope_gets_403():
    app, orchestrator = make_app(uc_code="UC-03", dev_department_code="20401234")  # บผญ has no UC-03 scope
    async with app.test_app():
        response = await app.test_client().post("/conversation", json={"messages": [{"role": "user", "content": "x"}]})
        assert response.status_code == 403
    assert orchestrator.seen is None


async def test_cors_lets_a_frontend_on_another_origin_call_the_api():
    app, _ = make_app(cors_origins="*")
    async with app.test_app():
        client = app.test_client()
        preflight = await client.options(
            "/conversation",
            headers={
                "Origin": "https://frontend.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "access_token,content-type,x-dev-department",
            },
        )
        assert preflight.headers["Access-Control-Allow-Origin"] == "*"
        allowed = {h.strip().lower() for h in preflight.headers["Access-Control-Allow-Headers"].split(",")}
        assert {"access_token", "content-type", "x-dev-department"} <= allowed
        assert "POST" in preflight.headers["Access-Control-Allow-Methods"]

        response = await client.get("/health", headers={"Origin": "https://frontend.example"})
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert "content-disposition" in response.headers["Access-Control-Expose-Headers"].lower()
        assert response.headers.get("Access-Control-Allow-Credentials") != "true"  # the token goes in a header, not a cookie


async def test_no_cors_headers_without_cors_origins():
    app, _ = make_app()
    async with app.test_app():
        response = await app.test_client().get("/health", headers={"Origin": "https://frontend.example"})
    assert "Access-Control-Allow-Origin" not in response.headers


async def test_history_not_configured_returns_404():
    app, _ = make_app()
    async with app.test_app():
        response = await app.test_client().get("/history/list")
        assert response.status_code == 404


async def test_dev_ui_is_served_only_when_enabled_outside_production():
    for overrides, expected in [
        ({"dev_ui_enabled": True}, 200),
        ({}, 404),
        ({"dev_ui_enabled": True, "app_env": "prod"}, 404),
    ]:
        app, _ = make_app(**overrides)
        async with app.test_app():
            response = await app.test_client().get("/dev")
            assert response.status_code == expected, overrides
            if expected == 200:
                assert response.mimetype == "text/html"
                assert "AXISTant Test Console" in await response.get_data(as_text=True)


async def test_the_test_page_can_ask_as_another_department_or_one_scope():
    question = {"messages": [{"role": "user", "content": "x"}]}
    app, orchestrator = make_app(uc_code="UC-01", dev_department_code="20401234", dev_ui_enabled=True)  # บผญ
    async with app.test_app():
        client = app.test_client()
        response = await client.post("/conversation", json=question, headers={"X-Dev-Department": "2020"})
        assert response.status_code == 200
        user = orchestrator.seen[2]
        assert user.department == "บญญ"
        assert "UC-01-6" in user.visible_scopes and "UC-01-15" not in user.visible_scopes  # UC-01-15 is บบญ only

        response = await client.post("/conversation", json=question, headers={"X-Dev-Department": "2020", "X-Dev-Scope": "UC-01-2"})
        assert response.status_code == 200
        assert orchestrator.seen[2].visible_scopes == ["UC-01-2"]
        assert list(orchestrator.seen[2].scope_roles) == ["UC-01-2"]

        orchestrator.seen = None
        response = await client.post("/conversation", json=question, headers={"X-Dev-Department": "2020", "X-Dev-Scope": "UC-01-15"})
        assert response.status_code == 403  # a scope the department cannot see gives no access
        assert orchestrator.seen is None

        response = await client.post("/conversation", json=question, headers={"X-Dev-Department": "20;20"})
        assert response.status_code == 400


async def test_the_dev_headers_are_ignored_without_the_test_page():
    app, orchestrator = make_app(uc_code="UC-01", dev_department_code="20401234")
    async with app.test_app():
        headers = {"X-Dev-Department": "2020", "X-Dev-Scope": "UC-01-2"}
        response = await app.test_client().post("/conversation", json={"messages": [{"role": "user", "content": "x"}]}, headers=headers)
        assert response.status_code == 200
    assert orchestrator.seen[2].department == "บผญ"
    assert len(orchestrator.seen[2].visible_scopes) > 1


def test_the_dev_headers_are_never_read_in_production():
    from types import SimpleNamespace

    from backend.shared.routes import dev_access_switch

    assert dev_access_switch(SimpleNamespace(dev_ui_enabled=True, is_production=False))
    assert not dev_access_switch(SimpleNamespace(dev_ui_enabled=True, is_production=True))
    assert not dev_access_switch(SimpleNamespace(dev_ui_enabled=False, is_production=False))


async def test_dev_access_lists_the_departments_and_scopes_to_switch_to():
    app, _ = make_app(uc_code="UC-01", dev_department_code="20401234", dev_ui_enabled=True)
    async with app.test_app():
        client = app.test_client()
        response = await client.get("/dev/access", headers={"X-Dev-Department": "2030", "X-Dev-Scope": "UC-01-2"})
        assert response.status_code == 200
        data = await response.get_json()
        assert data["uc"] == "UC-01" and data["department"] == "บรญ" and data["scope"] == "UC-01-2"
        assert data["visible_scopes"][:3] == ["UC-01-1", "UC-01-2", "UC-01-3"]  # every scope, not only X-Dev-Scope
        assert data["visible_scopes"].index("UC-01-9") < data["visible_scopes"].index("UC-01-10")
        by_dept = {d["dept_code"]: d for d in data["departments"]}
        assert by_dept["บญญ"]["code"] == "2020"
        assert "UC-01-15" in by_dept["บบญ"]["scopes"] and "UC-01-15" not in by_dept["บรญ"]["scopes"]

    app, _ = make_app(uc_code="UC-01")
    async with app.test_app():
        assert (await app.test_client().get("/dev/access")).status_code == 404


async def test_api_docs_are_served_only_when_enabled_outside_production():
    for overrides, expected in [
        ({"dev_ui_enabled": True}, 200),
        ({}, 404),
        ({"dev_ui_enabled": True, "app_env": "prod"}, 404),
    ]:
        app, _ = make_app(**overrides)
        async with app.test_app():
            client = app.test_client()
            docs, spec = await client.get("/docs"), await client.get("/openapi.yaml")
            assert (docs.status_code, spec.status_code) == (expected, expected), overrides
            if expected == 200:
                assert "SwaggerUIBundle" in await docs.get_data(as_text=True)
                assert spec.mimetype == "application/yaml"


async def test_qa_dashboard_is_served_read_only_behind_the_password(tmp_path, monkeypatch):
    import app as appmod

    run = tmp_path / "2026-12-11 รอบทดสอบ"
    run.mkdir()
    (run / "questions.json").write_text(json.dumps({"questions": []}), encoding="utf-8")
    monkeypatch.setattr(appmod, "QA_RESULTS", tmp_path)
    app, _ = make_app(qa_dashboard_password="pw-for-test")
    async with app.test_app():
        client = app.test_client()
        moved = await client.get("/qa")
        assert moved.status_code == 302 and moved.headers["Location"] == "/qa/"
        assert (await client.get("/qa/api/state")).status_code == 401
        signed_in = await client.post("/qa/login", form={"password": "pw-for-test"})
        assert signed_in.status_code == 302 and "Path=/qa/" in signed_in.headers["Set-Cookie"]
        state = await (await client.get("/qa/api/state")).get_json()
        assert state["read_only"] and [r["name"] for r in state["runs"]] == ["2026-12-11 รอบทดสอบ"]
        job = await client.post("/qa/api/runs/2026-12-11 รอบทดสอบ/jobs", json={"steps": ["report"]})
        assert job.status_code == 403
        assert (await client.get("/health")).status_code == 200  # the backend's own routes are untouched


async def test_qa_dashboard_is_off_without_a_password_or_in_production():
    for overrides in [{}, {"qa_dashboard_password": "pw", "app_env": "prod"}]:
        app, _ = make_app(**overrides)
        async with app.test_app():
            for path in ("/qa", "/qa/"):
                assert (await app.test_client().get(path)).status_code == 404, (overrides, path)


def test_openapi_documents_every_route():
    """docs/openapi.yaml is valid OpenAPI 3.0 and lists exactly the routes the app serves."""
    import re

    import yaml
    from openapi_spec_validator import validate

    from app import OPENAPI_FILE

    spec = yaml.safe_load(OPENAPI_FILE.read_text(encoding="utf-8"))
    validate(spec)
    documented = {(method.upper(), path) for path, item in spec["paths"].items() for method in item}
    app, _ = make_app(dev_ui_enabled=True)
    served = {
        (method, re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", rule.rule))
        for rule in app.url_map.iter_rules()
        if rule.endpoint != "static"
        for method in rule.methods - {"HEAD", "OPTIONS"}
    }
    assert documented == served


def test_auth_none_is_blocked_in_production():
    from backend.shared.auth.identity import AuthError, identity_from_headers

    with pytest.raises(AuthError):
        identity_from_headers({}, Settings(_env_file=None, auth_mode="none", app_env="prod"))
