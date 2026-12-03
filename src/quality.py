"""Day 5: run data quality and governance checks, and keep an issue log.

Each check finds the records that break a rule. Failing checks become issues in
governance/issue_log.csv, one issue per check, with an owner (the table's data steward),
a severity, a due date, a suggested fix and outstanding actions.

The log is shared between this script and people:
  - The script updates what it measures: records affected, examples, last detected.
  - People own the rest: owner, status, remediation, outstanding actions, due date, notes.
    Re-running never overwrites those.
  - When a check starts passing, its issue moves to Resolved. A person moves it to Closed
    after checking the fix. If the problem comes back, the issue is reopened.

Statuses: Open -> In progress -> Resolved -> Closed

Usage
    python3 src/quality.py
"""
import csv
import sys
from datetime import date, timedelta
from pathlib import Path

import duckdb
import yaml

from retention import DEFAULT_AS_OF, SCHEDULE_PATH, find_expired, load_schedule

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "governance.duckdb"
GLOSSARY_PATH = ROOT / "governance" / "glossary.yaml"
REVIEW_PATH = ROOT / "governance" / "classification_review.csv"
ISSUE_LOG_PATH = ROOT / "governance" / "issue_log.csv"

GOVERNANCE_OWNER = "Data Governance Analyst"
SLA_DAYS = {"High": 14, "Medium": 30, "Low": 60}  # days to fix, by severity
STATUSES = ["Open", "In progress", "Resolved", "Closed"]
DONE = {"Resolved", "Closed"}
EXAMPLES = 5

# Data quality checks. Each query returns the IDs of the records that fail.
# {as_of} is replaced with the as-of date, so results don't depend on when the check runs.
SQL_CHECKS = [
    {"check_id": "DQ-01", "dimension": "Completeness", "severity": "Medium",
     "table_name": "customers", "column_name": "date_of_birth",
     "title": "Customer date of birth is missing",
     "sql": "select customer_id from customers where date_of_birth is null",
     "remediation": "Collect date of birth at the next customer contact; block age-rated quotes until fixed.",
     "outstanding_actions": "Steward to confirm source of the gap; add mandatory-field check at intake."},
    {"check_id": "DQ-02", "dimension": "Validity", "severity": "Medium",
     "table_name": "customers", "column_name": "email",
     "title": "Customer email address is not valid",
     "sql": r"""select customer_id from customers
                where email is null or not regexp_matches(email, '^[^@\s]+@[^@\s]+\.[^@\s]+$')""",
     "remediation": "Correct from the customer's documents or confirm at next contact; validate format at entry.",
     "outstanding_actions": "Steward to correct records; request format validation in the intake form."},
    {"check_id": "DQ-03", "dimension": "Uniqueness", "severity": "High",
     "table_name": "customers", "column_name": "customer_id",
     "title": "Same person recorded under more than one customer ID",
     "sql": """select c.customer_id from customers c where exists (
                 select 1 from customers d where d.customer_id <> c.customer_id
                 and d.full_name = c.full_name and d.email = c.email
                 and d.date_of_birth is not distinct from c.date_of_birth)""",
     "remediation": "Merge duplicates into one surviving record and repoint their policies.",
     "outstanding_actions": "Steward to confirm each pair is the same person before merging."},
    {"check_id": "DQ-04", "dimension": "Validity", "severity": "Medium",
     "table_name": "claims", "column_name": "opened_date",
     "title": "Claim opened after the data's as-of date (future date)",
     "sql": "select claim_id from claims where opened_date > date '{as_of}'",
     "remediation": "Find how future dates enter the system; correct the dates from the claim file.",
     "outstanding_actions": "Steward to trace root cause in the source system (found by profiling, not planted)."},
    {"check_id": "DQ-05", "dimension": "Validity", "severity": "Medium",
     "table_name": "claims", "column_name": "closed_date",
     "title": "Claim closed after the data's as-of date (future date)",
     "sql": "select claim_id from claims where closed_date > date '{as_of}'",
     "remediation": "Correct the dates; a future closing date also makes the retention clock wrong.",
     "outstanding_actions": "Fix together with DQ-04; same root cause."},
    {"check_id": "DQ-06", "dimension": "Consistency", "severity": "High",
     "table_name": "claims", "column_name": "closed_date",
     "title": "Claim closed before it was opened",
     "sql": "select claim_id from claims where closed_date < opened_date",
     "remediation": "Correct the dates from the claim file.",
     "outstanding_actions": "Steward to correct."},
    {"check_id": "DQ-07", "dimension": "Consistency", "severity": "High",
     "table_name": "claims", "column_name": "opened_date",
     "title": "Claim opened outside its policy's cover period",
     "sql": """select c.claim_id from claims c join policies p using (policy_id)
               where c.opened_date < p.start_date or c.opened_date > p.end_date""",
     "remediation": "Check whether the claim is linked to the wrong policy or the dates are wrong.",
     "outstanding_actions": "Claims steward to review each case."},
    {"check_id": "DQ-08", "dimension": "Integrity", "severity": "High",
     "table_name": "policies", "column_name": "customer_id",
     "title": "Policy points to a customer that doesn't exist",
     "sql": """select policy_id from policies p
               where not exists (select 1 from customers c where c.customer_id = p.customer_id)""",
     "remediation": "Restore the customer record or correct the link.",
     "outstanding_actions": "Policy steward to investigate."},
    {"check_id": "DQ-09", "dimension": "Integrity", "severity": "High",
     "table_name": "claims", "column_name": "policy_id",
     "title": "Claim points to a policy that doesn't exist",
     "sql": """select claim_id from claims c
               where not exists (select 1 from policies p where p.policy_id = c.policy_id)""",
     "remediation": "Restore the policy record or correct the link.",
     "outstanding_actions": "Claims steward to investigate."},
]

GOVERNANCE_CHECKS = {
    "GOV-01": {"dimension": "Retention", "severity": "High", "table_name": "(all)", "column_name": "",
               "title": "Records kept past their retention period",
               "remediation": "Run src/retention.py --execute after reviewing the dry run.",
               "outstanding_actions": "Data owners to approve disposition."},
    "GOV-02": {"dimension": "Classification", "severity": "Medium", "table_name": "(all)", "column_name": "",
               "title": "Column sensitivity label not reviewed by a person",
               "remediation": "Review suggested labels in governance/classification_review.csv.",
               "outstanding_actions": "Fill in reviewed_label, reviewer and reviewed_on for each column."},
}

FIELDS = ["issue_id", "check_id", "title", "dimension", "severity", "table_name", "column_name",
          "records_affected", "example_records", "owner", "status", "remediation",
          "outstanding_actions", "due_date", "first_detected", "last_detected", "resolved_on", "notes"]
MEASURED = ["title", "dimension", "severity", "table_name", "column_name",
            "records_affected", "example_records", "last_detected"]


def table_owners(path: Path = GLOSSARY_PATH) -> dict:
    with path.open() as f:
        tables = yaml.safe_load(f).get("tables", {})
    return {name: t.get("data_steward", GOVERNANCE_OWNER) for name, t in tables.items()}


def run_sql_checks(con, as_of: date) -> list[dict]:
    results = []
    for check in SQL_CHECKS:
        ids = [r[0] for r in con.execute(check["sql"].format(as_of=as_of.isoformat())).fetchall()]
        results.append({**{k: v for k, v in check.items() if k != "sql"}, "failing_ids": sorted(ids)})
    return results


def retention_check(con, as_of: date, schedule: dict) -> dict:
    holds = {(h["table"], str(h["record_id"])) for h in schedule.get("legal_holds") or []}
    overdue = []
    for rule in schedule.get("rules", []):
        for record_id in find_expired(con, rule, as_of)["record_id"]:
            if (rule["table"], record_id) not in holds:
                overdue.append(f"{rule['table']}:{record_id}")
    return {"check_id": "GOV-01", **GOVERNANCE_CHECKS["GOV-01"], "failing_ids": sorted(overdue)}


def classification_check(path: Path = REVIEW_PATH) -> dict:
    unreviewed = []
    if path.exists():
        with path.open(newline="") as f:
            unreviewed = [f"{r['table_name']}.{r['column_name']}" for r in csv.DictReader(f)
                          if not r.get("reviewed_label")]
    return {"check_id": "GOV-02", **GOVERNANCE_CHECKS["GOV-02"], "failing_ids": sorted(unreviewed)}


def load_issue_log(path: Path = ISSUE_LOG_PATH) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def update_issue_log(existing: list[dict], results: list[dict], owners: dict, today: date) -> list[dict]:
    """Merge check results into the issue log without touching the fields people own."""
    by_check = {i["check_id"]: dict(i) for i in existing}
    next_number = 1 + max((int(i["issue_id"].split("-")[1]) for i in existing), default=0)

    for res in results:
        failing, issue = res["failing_ids"], by_check.get(res["check_id"])
        measured = {k: res.get(k, "") for k in MEASURED}
        measured.update(records_affected=len(failing), example_records="; ".join(failing[:EXAMPLES]),
                        last_detected=today.isoformat() if failing else (issue or {}).get("last_detected", ""))

        if failing and issue is None:
            by_check[res["check_id"]] = {
                **{k: "" for k in FIELDS}, **measured,
                "issue_id": f"ISS-{next_number:03d}", "check_id": res["check_id"],
                "owner": owners.get(res["table_name"], GOVERNANCE_OWNER),
                "status": "Open", "remediation": res["remediation"],
                "outstanding_actions": res["outstanding_actions"],
                "due_date": (today + timedelta(days=SLA_DAYS[res["severity"]])).isoformat(),
                "first_detected": today.isoformat()}
            next_number += 1
        elif failing:
            issue.update(measured)
            if issue["status"] in DONE:  # the problem came back
                issue["notes"] = f"{issue['notes']} Reopened {today}: check failing again.".strip()
                issue.update(status="Open", resolved_on="")
        elif issue is not None:
            issue.update(measured)
            if issue["status"] not in DONE:
                issue.update(status="Resolved", resolved_on=today.isoformat(),
                             outstanding_actions="Verify the fix, then set status to Closed.")
    return sorted(by_check.values(), key=lambda i: i["issue_id"])


def write_issue_log(issues: list[dict], path: Path = ISSUE_LOG_PATH) -> None:
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(issues)


def main():
    if not DB_PATH.exists():
        sys.exit(f"{DB_PATH} not found. Run python3 src/generate_data.py first.")
    con = duckdb.connect(str(DB_PATH), read_only=True)
    as_of, today = DEFAULT_AS_OF, date.today()

    results = run_sql_checks(con, as_of)
    results.append(retention_check(con, as_of, load_schedule(SCHEDULE_PATH)))
    results.append(classification_check())
    issues = update_issue_log(load_issue_log(), results, table_owners(), today)
    write_issue_log(issues)

    print(f"Ran {len(results)} checks as of {as_of}:")
    for r in results:
        mark = "FAIL" if r["failing_ids"] else "pass"
        print(f"  {r['check_id']:<7}{mark:<6}{len(r['failing_ids']):>5}  {r['title']}")
    open_issues = [i for i in issues if i["status"] not in DONE]
    overdue = [i for i in open_issues if i["due_date"] and i["due_date"] < today.isoformat()]
    print(f"\nIssue log: {len(issues)} issue(s), {len(open_issues)} open "
          f"({sum(i['severity'] == 'High' for i in open_issues)} high), {len(overdue)} overdue "
          f"-> {ISSUE_LOG_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
