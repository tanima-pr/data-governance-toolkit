"""Tests for retention and disposition. Uses a small in-memory DuckDB."""
from datetime import date

import duckdb
import pytest

from retention import SCHEDULE_PATH, RetentionError, load_schedule, run

AS_OF = date(2026, 12, 1)

SCHEDULE = {
    "rules": [
        {"id": "CLM", "table": "claims", "key": "claim_id", "trigger_column": "closed_date",
         "retention_years": 7, "action": "archive"},
        {"id": "POL", "table": "policies", "key": "policy_id", "trigger_column": "end_date",
         "retention_years": 7, "action": "archive",
         "blocked_by": [{"table": "claims", "column": "policy_id"}]},
        {"id": "CUS", "table": "customers", "key": "customer_id", "trigger_column": "created_date",
         "retention_years": 7, "action": "delete",
         "blocked_by": [{"table": "policies", "column": "customer_id"}]},
    ],
    "legal_holds": [{"table": "claims", "record_id": "CL_HELD", "reason": "test"}],
}


@pytest.fixture
def con():
    c = duckdb.connect()
    c.execute("create table customers (customer_id varchar, created_date date)")
    c.execute("create table policies (policy_id varchar, customer_id varchar, end_date date)")
    c.execute("create table claims (claim_id varchar, policy_id varchar, closed_date date)")
    c.execute("""insert into customers values
        ('C_OLD', '2015-01-01'),     -- old, and all its policies expire -> deleted
        ('C_NEW', '2024-01-01')""")  # too recent -> kept
    c.execute("""insert into policies values
        ('P_OLD', 'C_OLD', '2016-01-01'),   -- expired, its only claim expires too -> archived
        ('P_HELD', 'C_OLD', '2016-01-01'),  -- expired, but its claim is on legal hold -> kept
        ('P_NEW', 'C_NEW', '2025-01-01')""")
    c.execute("""insert into claims values
        ('CL_OLD', 'P_OLD', '2016-06-01'),   -- expired -> archived
        ('CL_HELD', 'P_HELD', '2016-06-01'), -- expired, legal hold -> kept
        ('CL_OPEN', 'P_NEW', null),          -- still open: never expires
        ('CL_NEW', 'P_NEW', '2025-06-01')""")
    return c


def ids(con, table, key, schema="main"):
    return {r[0] for r in con.execute(f"select {key} from {schema}.{table}").fetchall()}


def by_rule(results):
    return {r["rule_id"]: r for r in results}


def test_dry_run_changes_nothing_and_matches_execute(con):
    _, dry = run(con, SCHEDULE, AS_OF, execute=False)
    assert ids(con, "claims", "claim_id") == {"CL_OLD", "CL_HELD", "CL_OPEN", "CL_NEW"}
    assert con.execute("select count(*) from audit.disposition_log").fetchone()[0] == 0
    _, real = run(con, SCHEDULE, AS_OF, execute=True)
    assert [r["disposed"] for r in dry] == [r["disposed"] for r in real]


def test_execute_disposes_expired_records(con):
    _, results = run(con, SCHEDULE, AS_OF, execute=True)
    r = by_rule(results)
    assert (r["CLM"]["expired"], r["CLM"]["held"], r["CLM"]["disposed"]) == (2, 1, 1)
    assert ids(con, "claims", "claim_id") == {"CL_HELD", "CL_OPEN", "CL_NEW"}
    assert ids(con, "claims", "claim_id", schema="archive") == {"CL_OLD"}


def test_parent_kept_while_child_is_retained(con):
    run(con, SCHEDULE, AS_OF, execute=True)
    # P_HELD has expired, but its claim is on legal hold, so the policy stays too.
    assert ids(con, "policies", "policy_id") == {"P_HELD", "P_NEW"}
    # C_OLD still has P_HELD, so it can't be deleted yet.
    assert ids(con, "customers", "customer_id") == {"C_OLD", "C_NEW"}


def test_customer_deleted_when_nothing_retained(con):
    schedule = {**SCHEDULE, "legal_holds": []}
    run(con, schedule, AS_OF, execute=True)
    assert ids(con, "customers", "customer_id") == {"C_NEW"}
    # Delete means gone: personal data is not copied to the archive.
    tables = {r[0] for r in con.execute(
        "select table_name from information_schema.tables where table_schema = 'archive'").fetchall()}
    assert "customers" not in tables


def test_log_matches_what_happened(con):
    run_id, results = run(con, SCHEDULE, AS_OF, execute=True)
    logged = con.execute("select rule_id, count(*) from audit.disposition_log where run_id = ? group by 1",
                         [run_id]).fetchall()
    assert dict(logged) == {r["rule_id"]: r["disposed"] for r in results if r["disposed"]}
    row = con.execute("select trigger_date, retention_until, action from audit.disposition_log "
                      "where record_id = 'CL_OLD'").fetchone()
    assert row == (date(2016, 6, 1), date(2023, 6, 1), "archive")


def test_second_run_changes_nothing(con):
    run(con, SCHEDULE, AS_OF, execute=True)
    _, second = run(con, SCHEDULE, AS_OF, execute=True)
    assert sum(r["disposed"] for r in second) == 0
    assert con.execute("select count(*) from archive.claims").fetchone()[0] == 1


def test_open_claims_never_expire(con):
    run(con, SCHEDULE, date(2100, 1, 1), execute=True)
    assert "CL_OPEN" in ids(con, "claims", "claim_id")


def test_unsafe_identifier_rejected(con):
    bad = {"rules": [{**SCHEDULE["rules"][0], "table": "claims; drop table customers"}]}
    with pytest.raises(RetentionError):
        run(con, bad, AS_OF, execute=True)
    assert ids(con, "customers", "customer_id") == {"C_OLD", "C_NEW"}


def test_project_schedule_is_valid():
    schedule = load_schedule(SCHEDULE_PATH)
    assert [r["id"] for r in schedule["rules"]] == ["CLM-01", "POL-01", "CUS-01"]
