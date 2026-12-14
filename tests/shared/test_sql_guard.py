import pytest

from backend.shared.sql_guard import UnsafeSqlError, check_read_only


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT partner_cc, SUM(amount) FROM dbo.partner_month_amount GROUP BY partner_cc",
        "WITH t AS (SELECT * FROM dbo.x) SELECT * FROM t;",
        "SELECT note FROM dbo.x WHERE note = 'please delete this'",
        "select 1 -- drop table x",
    ],
)
def test_allows_read_only(sql):
    assert check_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "DELETE FROM dbo.x",
        "SELECT * FROM dbo.x; DROP TABLE dbo.x",
        "SELECT * INTO dbo.copy FROM dbo.x",
        "UPDATE dbo.x SET a = 1",
        "EXEC sp_who",
        "SELECT * FROM OPENROWSET('a','b','c')",
        "/* hidden */ DROP TABLE dbo.x",
        "SELECT 1; SELECT 2",
    ],
)
def test_rejects_unsafe(sql):
    with pytest.raises(UnsafeSqlError):
        check_read_only(sql)
