from datetime import UTC, datetime

import pytest

from backend.shared.acl import (
    AccessDenied,
    StaticAclConfigStore,
    build_search_filter,
    map_department,
    resolve_user_context,
)
from backend.shared.models import UserContext

FILTER_ARGS = dict(
    share_uc_field="share_uc",
    share_with_field="share_with",
    share_with_is_collection=True,
    knowledge_group_field="knowledge_group",
    knowledge_group_is_collection=True,
    status_field="document_status",
    active_status="active",
)


def test_map_department_uses_longest_prefix():
    departments = [
        {"dept_code": "ผชญ", "code_prefix": "2000"},
        {"dept_code": "บบญ", "code_prefix": "2010"},
        {"dept_code": "X", "code_prefix": "20101"},
    ]
    assert map_department("20101234", departments) == "X"
    assert map_department("20109999", departments) == "บบญ"
    assert map_department("20005555", departments) == "ผชญ"
    assert map_department("99990000", departments) is None
    assert map_department(None, departments) is None


async def test_resolve_user_context_from_seed(acl_store):
    ctx = await resolve_user_context(
        acl_store, user_id="u1", email="", display_name="", department_code="20101234", uc_code="UC-02"
    )
    assert ctx.department == "บบญ"
    # UC-02 row of บบญ in the scope matrix: 1-10 and 12-17 visible, 11 hidden
    assert "UC-02-9" in ctx.visible_scopes and "UC-02-12" in ctx.visible_scopes
    assert "UC-02-11" not in ctx.visible_scopes
    assert len(ctx.visible_scopes) == 16


async def test_department_without_scope_gets_nothing(acl_store):
    ctx = await resolve_user_context(
        acl_store, user_id="u1", email="", display_name="", department_code="20401234", uc_code="UC-03"
    )
    assert ctx.department == "บผญ"
    assert ctx.visible_scopes == []


async def test_user_override_adds_scope_until_it_expires():
    store = StaticAclConfigStore(
        {
            "cfg_department": [{"dept_code": "บบญ", "code_prefix": "2010"}],
            "cfg_scope_dept": [],
            "user_override": [
                {"user_id": "u1", "scope_code": "UC-02-3", "role_code": "VIEWER", "expires_at": "2026-12-31T00:00:00Z"},
                {"user_id": "u1", "scope_code": "UC-02-4", "role_code": "VIEWER", "expires_at": "2026-01-01T00:00:00Z"},
                {"user_id": "u2", "scope_code": "UC-02-5", "role_code": "VIEWER"},
            ],
        }
    )
    ctx = await resolve_user_context(
        store,
        user_id="u1",
        email="",
        display_name="",
        department_code="20100000",
        uc_code="UC-02",
        now=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert ctx.visible_scopes == ["UC-02-3"]
    assert ctx.scope_roles == {"UC-02-3": ["VIEWER"]}


def test_search_filter_contains_scope_status_and_group(user):
    f = build_search_filter(user, knowledge_groups=["policy"], **FILTER_ARGS)
    assert "search.in(share_uc, 'UC-02|All', '|')" in f
    assert "share_with/any(v: search.in(v, 'UC-02-9|UC-02-12|All', '|'))" in f
    assert "document_status eq 'active'" in f
    assert "knowledge_group/any(v: search.in(v, 'policy', '|'))" in f


def test_search_filter_denies_user_without_scope():
    nobody = UserContext(user_id="x", uc_code="UC-02", visible_scopes=[])
    with pytest.raises(AccessDenied):
        build_search_filter(nobody, knowledge_groups=None, **FILTER_ARGS)


def test_search_filter_escapes_quotes(user):
    f = build_search_filter(user, knowledge_groups=["o'brien"], **{**FILTER_ARGS, "knowledge_group_is_collection": False})
    assert "search.in(knowledge_group, 'o''brien', '|')" in f


def test_search_filter_rejects_delimiter_in_values(user):
    with pytest.raises(ValueError):
        build_search_filter(user, knowledge_groups=["a|b"], **FILTER_ARGS)


def test_search_filter_limits_department_kb_to_the_owner_department(user):
    f = build_search_filter(user, knowledge_groups=None, owner_department_field="owner_department", **FILTER_ARGS)
    assert (
        "(share_with/any(v: search.in(v, 'All', '|')) or "
        "(share_with/any(v: search.in(v, 'UC-02-9|UC-02-12', '|')) and owner_department eq 'บบญ'))"
    ) in f
    no_department = user.model_copy(update={"department": None})
    f = build_search_filter(no_department, knowledge_groups=None, owner_department_field="owner_department", **FILTER_ARGS)
    assert "(share_with/any(v: search.in(v, 'All', '|')))" in f and "owner_department" not in f
