"""Day 5: export the governance metrics a dashboard needs, as plain CSV files.

Any BI tool can read these: Power BI, Excel, Tableau or a notebook.

    dashboard/data/kpis.csv                     headline numbers, one row per metric
    dashboard/data/classification.csv           one row per column: label, reviewed?, owner
    dashboard/data/issues.csv                   the issue log, plus an overdue flag
    dashboard/data/dispositions.csv             records disposed of, by rule and action
    dashboard/data/disposition_forecast.csv     records reaching end of retention, by month, next 12 months

Usage
    python3 src/metrics.py
"""
import csv
import sys
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from catalog import build_catalog, load_glossary, load_labels
from quality import DONE, ISSUE_LOG_PATH, load_issue_log
from retention import DEFAULT_AS_OF, SCHEDULE_PATH, _ident, load_schedule

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "governance.duckdb"
OUT_DIR = ROOT / "dashboard" / "data"


def classification_rows(con) -> list[dict]:
    return [{"table": e["table"], "column": e["column"], "sensitivity": e["sensitivity"],
             "reviewed": e["sensitivity_reviewed"], "data_owner": e["data_owner"],
             "data_steward": e["data_steward"]}
            for e in build_catalog(con, load_glossary(), load_labels())]


def issue_rows(today: date) -> list[dict]:
    rows = []
    for i in load_issue_log(ISSUE_LOG_PATH):
        is_open = i["status"] not in DONE
        rows.append({**i, "is_open": is_open,
                     "is_overdue": is_open and bool(i["due_date"]) and i["due_date"] < today.isoformat()})
    return rows


def disposition_rows(con) -> pd.DataFrame:
    has_log = con.execute("select count(*) from information_schema.tables "
                          "where table_schema = 'audit' and table_name = 'disposition_log'").fetchall()[0][0]
    if not has_log:
        return pd.DataFrame(columns=["rule_id", "table_name", "action", "run_date", "records"])
    return con.execute("""
        select rule_id, table_name, action, executed_at::date as run_date, count(*) as records
        from audit.disposition_log group by all order by run_date, rule_id""").df()


def forecast_rows(con, schedule: dict, as_of: date, months: int = 12) -> pd.DataFrame:
    """Live records whose retention ends in the next `months` months.

    This is a planning view: legal holds and parent/child dependencies are applied on the day
    the disposition runs, so the actual numbers can be lower.
    """
    frames = []
    for rule in schedule.get("rules", []):
        table, trigger = _ident(rule["table"]), _ident(rule["trigger_column"])
        years = int(rule["retention_years"])
        frames.append(con.execute(f"""
            select ? as rule_id, ? as table_name, ? as action,
                   strftime(t.{trigger} + interval ({years}) year, '%Y-%m') as month, count(*) as records
            from main.{table} t
            where t.{trigger} + interval ({years}) year > ?
              and t.{trigger} + interval ({years}) year <= ?::date + interval ({months}) month
            group by all order by month""",
            [rule["id"], table, rule["action"], as_of, as_of]).df())
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def kpi_rows(classification, issues, dispositions, forecast, holds) -> list[dict]:
    total = len(classification)
    labelled = sum(bool(c["sensitivity"]) for c in classification)
    reviewed = sum(c["reviewed"] for c in classification)
    open_issues = [i for i in issues if i["is_open"]]
    pct = lambda n: round(100 * n / total, 1) if total else 0.0
    return [
        {"metric": "Columns catalogued", "value": total},
        {"metric": "Classification coverage (%)", "value": pct(labelled)},
        {"metric": "Labels reviewed by a person (%)", "value": pct(reviewed)},
        {"metric": "Open issues", "value": len(open_issues)},
        {"metric": "Open high-severity issues", "value": sum(i["severity"] == "High" for i in open_issues)},
        {"metric": "Overdue issues", "value": sum(i["is_overdue"] for i in issues)},
        {"metric": "Closed or resolved issues", "value": len(issues) - len(open_issues)},
        {"metric": "Records disposed of", "value": int(dispositions["records"].sum()) if len(dispositions) else 0},
        {"metric": "Records on legal hold", "value": holds},
        {"metric": "Records due for disposition, next 12 months",
         "value": int(forecast["records"].sum()) if len(forecast) else 0},
    ]


def write_csv(rows, path: Path) -> None:
    pd.DataFrame(rows).to_csv(path, index=False, quoting=csv.QUOTE_MINIMAL)


def main():
    if not DB_PATH.exists():
        sys.exit(f"{DB_PATH} not found. Run python3 src/generate_data.py first.")
    con = duckdb.connect(str(DB_PATH), read_only=True)
    schedule = load_schedule(SCHEDULE_PATH)
    today = date.today()

    classification = classification_rows(con)
    issues = issue_rows(today)
    dispositions = disposition_rows(con)
    forecast = forecast_rows(con, schedule, DEFAULT_AS_OF)
    kpis = kpi_rows(classification, issues, dispositions, forecast, len(schedule.get("legal_holds") or []))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    write_csv(kpis, OUT_DIR / "kpis.csv")
    write_csv(classification, OUT_DIR / "classification.csv")
    write_csv(issues, OUT_DIR / "issues.csv")
    write_csv(dispositions, OUT_DIR / "dispositions.csv")
    write_csv(forecast, OUT_DIR / "disposition_forecast.csv")

    print(f"Dashboard data written to {OUT_DIR.relative_to(ROOT)}/")
    for k in kpis:
        print(f"  {k['metric']:<46}{k['value']:>8}")


if __name__ == "__main__":
    main()
