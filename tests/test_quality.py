"""Tests for quality checks, the issue log lifecycle and dashboard metrics."""
import csv
from datetime import date

import duckdb
import pytest

from metrics import forecast_rows
from quality import classification_check, run_sql_checks, update_issue_log

AS_OF = date(2026, 12, 1)
DAY1, DAY2, DAY3 = date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 5)
OWNERS = {"customers": "Customer Data Steward", "claims": "Claims Data Steward"}


@pytest.fixture
def con():
    c = duckdb.connect()
    c.execute("create table customers (customer_id varchar, full_name varchar, email varchar, date_of_birth date)")
    c.execute("create table policies (policy_id varchar, customer_id varchar, start_date date, end_date date)")
    c.execute("create table claims (claim_id varchar, policy_id varchar, opened_date date, closed_date date)")
    c.execute("""insert into customers values
        ('C1', 'Ann Lee', 'ann@x.com', '1980-01-01'),
        ('C2', 'Ann Lee', 'ann@x.com', '1980-01-01'),   -- duplicate of C1
        ('C3', 'Bo Chan', 'not-an-email', null)""")     # invalid email, missing DOB
    c.execute("""insert into policies values
        ('P1', 'C1', '2025-01-01', '2026-01-01'),
        ('P2', 'C_GONE', '2025-01-01', '2026-01-01')""")  # orphan policy
    c.execute("""insert into claims values
        ('CL1', 'P1', '2025-03-01', '2025-04-01'),
        ('CL2', 'P1', '2025-05-01', '2025-04-01'),      -- closed before opened
        ('CL3', 'P1', '2027-01-01', null),              -- future, and outside cover
        ('CL4', 'P_GONE', '2025-02-01', null)""")       # orphan claim
    return c


def failing(con):
    return {r["check_id"]: r["failing_ids"] for r in run_sql_checks(con, AS_OF)}


def test_checks_find_each_planted_problem(con):
    f = failing(con)
    assert f["DQ-01"] == ["C3"]
    assert f["DQ-02"] == ["C3"]
    assert f["DQ-03"] == ["C1", "C2"]
    assert f["DQ-04"] == ["CL3"]
    assert f["DQ-05"] == []
    assert f["DQ-06"] == ["CL2"]
    assert f["DQ-07"] == ["CL3"]
    assert f["DQ-08"] == ["P2"]
    assert f["DQ-09"] == ["CL4"]


def result(check_id="DQ-01", ids=("C3",), severity="Medium", table="customers"):
    return {"check_id": check_id, "title": "t", "dimension": "d", "severity": severity,
            "table_name": table, "column_name": "c", "remediation": "fix it",
            "outstanding_actions": "do it", "failing_ids": list(ids)}


def test_new_issue_gets_owner_due_date_and_id():
    [issue] = update_issue_log([], [result(severity="High")], OWNERS, DAY1)
    assert issue["issue_id"] == "ISS-001"
    assert issue["owner"] == "Customer Data Steward"
    assert issue["status"] == "Open"
    assert issue["due_date"] == "2026-12-17"  # High: 14 days
    assert issue["records_affected"] == 1


def test_passing_check_creates_no_issue():
    assert update_issue_log([], [result(ids=())], OWNERS, DAY1) == []


def test_rerun_keeps_what_people_wrote():
    [issue] = update_issue_log([], [result()], OWNERS, DAY1)
    issue.update(owner="Priya (steward)", status="In progress", notes="Waiting on intake team")
    [again] = update_issue_log([issue], [result(ids=("C3", "C9"))], OWNERS, DAY2)
    assert (again["owner"], again["status"], again["notes"]) == ("Priya (steward)", "In progress",
                                                                  "Waiting on intake team")
    assert again["records_affected"] == 2  # measured fields do update
    assert again["first_detected"] == "2026-12-03"


def test_issue_resolves_then_reopens():
    [issue] = update_issue_log([], [result()], OWNERS, DAY1)
    [resolved] = update_issue_log([issue], [result(ids=())], OWNERS, DAY2)
    assert (resolved["status"], resolved["resolved_on"]) == ("Resolved", "2026-12-04")
    [reopened] = update_issue_log([resolved], [result()], OWNERS, DAY3)
    assert reopened["status"] == "Open" and reopened["resolved_on"] == ""
    assert "Reopened 2026-12-05" in reopened["notes"]
    assert reopened["issue_id"] == "ISS-001"  # same issue, not a new one


def test_issue_ids_keep_counting():
    first = update_issue_log([], [result("DQ-01")], OWNERS, DAY1)
    both = update_issue_log(first, [result("DQ-01"), result("DQ-02")], OWNERS, DAY2)
    assert [i["issue_id"] for i in both] == ["ISS-001", "ISS-002"]


def test_unreviewed_labels_are_flagged(tmp_path):
    path = tmp_path / "review.csv"
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["table_name", "column_name", "reviewed_label"])
        w.writeheader()
        w.writerow({"table_name": "t", "column_name": "a", "reviewed_label": "Public"})
        w.writerow({"table_name": "t", "column_name": "b", "reviewed_label": ""})
    assert classification_check(path)["failing_ids"] == ["t.b"]


def test_forecast_counts_records_expiring_in_next_year():
    c = duckdb.connect()
    c.execute("create table claims (claim_id varchar, closed_date date)")
    c.execute("""insert into claims values
        ('A', '2019-11-01'),   -- already expired: not in the forecast
        ('B', '2020-01-15'),   -- retention ends 2027-01
        ('C', '2020-01-20'),   -- retention ends 2027-01
        ('D', '2020-06-01'),   -- retention ends 2027-06
        ('E', '2022-01-01')""")  # ends 2029: outside the window
    schedule = {"rules": [{"id": "CLM", "table": "claims", "key": "claim_id",
                           "trigger_column": "closed_date", "retention_years": 7, "action": "archive"}]}
    df = forecast_rows(c, schedule, AS_OF)
    assert dict(zip(df["month"], df["records"])) == {"2027-01": 2, "2027-06": 1}
