"""Read-only check for SQL written by the model.

This is a second line of defence. The first is the database itself: the managed identity
of the backend must only have read permission, and Row-Level Security must filter rows
by the SESSION_CONTEXT values the backend sets before every query.
"""

from __future__ import annotations

import re

FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC|EXECUTE|GRANT|REVOKE|DENY|"
    r"BACKUP|RESTORE|INTO|OPENROWSET|OPENQUERY|OPENDATASOURCE|BULK|SHUTDOWN|KILL|DBCC|WAITFOR|"
    r"RECONFIGURE|xp_\w+|sp_\w+)\b",
    re.IGNORECASE,
)


class UnsafeSqlError(ValueError):
    pass


def _strip_comments_and_strings(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"N?'(?:[^']|'')*'", "''", sql)
    return sql


def check_read_only(sql: str) -> str:
    """Return the cleaned statement, or raise UnsafeSqlError."""
    statement = sql.strip().rstrip(";").strip()
    if not statement:
        raise UnsafeSqlError("Empty SQL")
    scan = _strip_comments_and_strings(statement)
    if ";" in scan:
        raise UnsafeSqlError("Only one statement is allowed")
    if not re.match(r"^\s*(SELECT|WITH)\b", scan, re.IGNORECASE):
        raise UnsafeSqlError("Only SELECT queries are allowed")
    match = FORBIDDEN.search(scan)
    if match:
        raise UnsafeSqlError(f"Keyword not allowed: {match.group(0)}")
    return statement
