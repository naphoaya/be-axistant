"""L0 Workspace + ACL.

The department of the user decides which scopes (reports) of this UC they can see,
using the configuration tables cfg_department, cfg_scope_dept and user_override.
Access control is applied in code and in the search filter, never in the prompt.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from backend.shared.models import UserContext


class AccessDenied(Exception):
    """The user has no scope in this UC."""


class AclConfigStore(Protocol):
    async def departments(self) -> list[dict[str, Any]]: ...

    async def scope_departments(self, uc_code: str) -> list[dict[str, Any]]: ...

    async def user_overrides(self, user_id: str, uc_code: str) -> list[dict[str, Any]]: ...


class StaticAclConfigStore:
    """Reads the configuration tables from a JSON file (local development and tests).

    Format: {"cfg_department": [...], "cfg_scope_dept": [...], "user_override": [...]}
    """

    def __init__(self, data: dict[str, list[dict[str, Any]]]):
        self._data = data

    @classmethod
    def from_file(cls, path: str | Path) -> StaticAclConfigStore:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    async def departments(self):
        return [d for d in self._data.get("cfg_department", []) if d.get("is_active", True)]

    async def scope_departments(self, uc_code):
        return [r for r in self._data.get("cfg_scope_dept", []) if r.get("uc_code") == uc_code]

    async def user_overrides(self, user_id, uc_code):
        return [
            r
            for r in self._data.get("user_override", [])
            if r.get("user_id") == user_id and str(r.get("scope_code", "")).startswith(uc_code + "-")
        ]


class CosmosAclConfigStore:
    """Reads the configuration tables from the Cosmos DB config container.

    Each document has a `type` (department, scope_dept, user_override). The tables are small, so the
    queries run across partitions and work with any partition key (for example /type or /config_id).
    """

    def __init__(self, container_client):
        self._container = container_client

    async def _query(self, query: str, parameters: list[dict[str, Any]]):
        items = self._container.query_items(query=query, parameters=parameters)
        return [item async for item in items]

    async def departments(self):
        return await self._query(
            "SELECT * FROM c WHERE c.type = @t AND (NOT IS_DEFINED(c.is_active) OR c.is_active = true)",
            [{"name": "@t", "value": "department"}],
        )

    async def scope_departments(self, uc_code):
        return await self._query(
            "SELECT * FROM c WHERE c.type = @t AND c.uc_code = @uc",
            [{"name": "@t", "value": "scope_dept"}, {"name": "@uc", "value": uc_code}],
        )

    async def user_overrides(self, user_id, uc_code):
        return await self._query(
            "SELECT * FROM c WHERE c.type = @t AND c.user_id = @u AND STARTSWITH(c.scope_code, @prefix)",
            [
                {"name": "@t", "value": "user_override"},
                {"name": "@u", "value": user_id},
                {"name": "@prefix", "value": uc_code + "-"},
            ],
        )


def map_department(department_code: str | None, departments: list[dict[str, Any]]) -> str | None:
    """Map a PIS department code to a department by the longest matching code_prefix."""
    if not department_code:
        return None
    best, best_len = None, -1
    for d in departments:
        prefix = str(d.get("code_prefix") or "")
        if prefix and department_code.startswith(prefix) and len(prefix) > best_len:
            best, best_len = d.get("dept_code"), len(prefix)
    return best


def _not_expired(row: dict[str, Any], now: datetime) -> bool:
    expires = row.get("expires_at")
    if not expires:
        return True
    try:
        value = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
    except ValueError:
        return False  # unreadable expiry: treat as expired
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value > now


def scope_order(code: str) -> list:
    """Sort key that puts UC-01-2 before UC-01-10."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", code)]


async def resolve_user_context(
    store: AclConfigStore,
    *,
    user_id: str,
    email: str,
    display_name: str,
    department_code: str | None,
    uc_code: str,
    now: datetime | None = None,
) -> UserContext:
    now = now or datetime.now(UTC)
    department = map_department(department_code, await store.departments())

    scope_roles: dict[str, set[str]] = {}
    if department:
        for row in await store.scope_departments(uc_code):
            if row.get("dept_code") == department:
                roles = scope_roles.setdefault(row["scope_code"], set())
                if row.get("default_role_code"):
                    roles.add(row["default_role_code"])

    for row in await store.user_overrides(user_id, uc_code):
        if _not_expired(row, now):
            roles = scope_roles.setdefault(row["scope_code"], set())
            if row.get("role_code"):
                roles.add(row["role_code"])

    return UserContext(
        user_id=user_id,
        email=email,
        display_name=display_name,
        department_code=department_code,
        department=department,
        uc_code=uc_code,
        visible_scopes=sorted(scope_roles),
        scope_roles={k: sorted(v) for k, v in scope_roles.items()},
    )


def _odata_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _in_list(values: list[str]) -> str:
    for v in values:
        if "|" in v:
            raise ValueError(f"Value contains the list delimiter: {v!r}")
    return _odata_literal("|".join(values))


def _match(field: str, values: list[str], is_collection: bool) -> str:
    if is_collection:
        return f"{field}/any(v: search.in(v, {_in_list(values)}, '|'))"
    return f"search.in({field}, {_in_list(values)}, '|')"


def build_search_filter(
    user: UserContext,
    *,
    knowledge_groups: list[str] | None,
    share_uc_field: str,
    share_with_field: str,
    share_with_is_collection: bool,
    knowledge_group_field: str,
    knowledge_group_is_collection: bool,
    status_field: str | None,
    active_status: str,
    acl_enabled: bool = True,
    owner_department_field: str | None = None,
    filepath_field: str | None = None,
) -> str | None:
    """OData filter for AI Search: the user's scopes, active documents and the skill's knowledge groups.

    A document shared with All (common-kb) is for every user of the UC. With owner_department_field,
    a document shared with scopes only (department-kb) is also limited to users of its owner department,
    because two departments can have a scope folder of the same number (บญญ and บรญ both have UC01-1).
    """
    parts: list[str] = []
    if acl_enabled:
        if not user.visible_scopes:
            raise AccessDenied(f"No scope in {user.uc_code} for this user")
        parts.append(f"search.in({share_uc_field}, {_in_list([user.uc_code, 'All'])}, '|')")
        if owner_department_field:
            public = _match(share_with_field, ["All"], share_with_is_collection)
            if user.department:
                scoped = _match(share_with_field, user.visible_scopes, share_with_is_collection)
                own = f"{owner_department_field} eq {_odata_literal(user.department)}"
                parts.append(f"{public} or ({scoped} and {own})")
            else:  # no department: only what is shared with everyone
                parts.append(public)
        else:
            parts.append(_match(share_with_field, [*user.visible_scopes, "All"], share_with_is_collection))
    if status_field:
        parts.append(f"{status_field} eq {_odata_literal(active_status)}")
    if knowledge_groups:
        parts.append(_match(knowledge_group_field, knowledge_groups, knowledge_group_is_collection))
    if user.document_paths and filepath_field:  # a scheduled task limited to chosen documents
        parts.append(f"search.in({filepath_field}, {_in_list(user.document_paths)}, '|')")
    return " and ".join(f"({p})" for p in parts) or None
