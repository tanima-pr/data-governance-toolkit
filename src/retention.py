"""Day 4: apply the retention schedule and log every disposition.

For each rule in governance/retention_schedule.yaml (in order):
  1. find records whose retention period has ended as of the as-of date,
  2. skip any record under a legal hold, or still needed by a retained child record,
  3. archive or delete them, and write one row per record to audit.disposition_log.

The whole run happens in one transaction. Before committing, it checks that rows removed,
rows archived and rows logged all match; if they don't, nothing is changed.

Dry run is the default: it does the full run inside a transaction, reports what would happen,
then rolls back. Because it's the same code path, the dry-run counts match the real run exactly.

Usage
    python3 src/retention.py                 # dry run: report only
    python3 src/retention.py --execute       # dispose of records and write the audit log
    python3 src/retention.py --as-of 2027-12-01
"""
import argparse
import sys
import uuid
from datetime import date, datetime
from pathlib import Path

import duckdb
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "governance.duckdb"
SCHEDULE_PATH = ROOT / "governance" / "retention_schedule.yaml"
DEFAULT_AS_OF = date(2026, 12, 1)  # same "today" as generate_data.py, so results are reproducible

ACTIONS = {"archive", "delete"}
IDENTIFIER_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_")


class RetentionError(Exception):
    pass


def _exec(con, sql: str, params=None):
    """Run a statement and read its result. DuckDB 2.x needs each result finished before the next."""
    return con.execute(sql, params or []).fetchall()


def _ident(name: str) -> str:
    """Table and column names come from YAML, so only allow plain identifiers into SQL."""
    if not name or set(name.lower()) - IDENTIFIER_CHARS:
        raise RetentionError(f"invalid identifier in schedule: {name!r}")
    return name


def load_schedule(path: Path = SCHEDULE_PATH) -> dict:
    with path.open() as f:
        schedule = yaml.safe_load(f)
    for rule in schedule.get("rules", []):
        for field in ("id", "table", "key", "trigger_column", "retention_years", "action"):
            if field not in rule:
                raise RetentionError(f"rule {rule.get('id', '?')} is missing {field}")
        if rule["action"] not in ACTIONS:
            raise RetentionError(f"rule {rule['id']}: action must be one of {sorted(ACTIONS)}")
        if not isinstance(rule["retention_years"], int) or rule["retention_years"] < 0:
            raise RetentionError(f"rule {rule['id']}: retention_years must be a whole number >= 0")
    return schedule


def ensure_schemas(con) -> None:
    _exec(con, "create schema if not exists archive")
    _exec(con, "create schema if not exists audit")
    _exec(con, """
        create table if not exists audit.disposition_log (
            run_id varchar, executed_at timestamp, as_of date, rule_id varchar,
            table_name varchar, record_id varchar, trigger_date date,
            retention_until date, action varchar)""")


def find_expired(con, rule: dict, as_of: date) -> pd.DataFrame:
    table, key = _ident(rule["table"]), _ident(rule["key"])
    trigger, years = _ident(rule["trigger_column"]), int(rule["retention_years"])
    blocks = "".join(
        f" and not exists (select 1 from main.{_ident(b['table'])} c "
        f"where c.{_ident(b['column'])} = t.{key})"
        for b in rule.get("blocked_by", []))
    return con.execute(f"""
        select t.{key}::varchar as record_id, t.{trigger}::date as trigger_date,
               (t.{trigger} + interval ({years}) year)::date as retention_until
        from main.{table} t
        where t.{trigger} is not null
          and t.{trigger} + interval ({years}) year <= ?{blocks}
        order by record_id""", [as_of]).df()


def apply_rule(con, rule: dict, as_of: date, holds: set, run_id: str, executed_at: datetime) -> dict:
    table, key = _ident(rule["table"]), _ident(rule["key"])
    expired = find_expired(con, rule, as_of)
    held_mask = expired["record_id"].map(lambda r: (table, r) in holds)
    held, to_dispose = expired[held_mask], expired[~held_mask]
    result = {"rule_id": rule["id"], "table": table, "action": rule["action"],
              "expired": len(expired), "held": len(held), "disposed": 0}
    if to_dispose.empty:
        return result

    con.register("_to_dispose", to_dispose)
    try:
        if rule["action"] == "archive":
            _exec(con, f"create table if not exists archive.{table} as "
                       f"select * from main.{table} limit 0")
            archived_before = con.execute(f"select count(*) from archive.{table}").fetchall()[0][0]
            _exec(con, f"insert into archive.{table} select * from main.{table} "
                       f"where {key}::varchar in (select record_id from _to_dispose)")
            archived = con.execute(f"select count(*) from archive.{table}").fetchall()[0][0] - archived_before
        live_before = con.execute(f"select count(*) from main.{table}").fetchall()[0][0]
        _exec(con, f"delete from main.{table} where {key}::varchar in (select record_id from _to_dispose)")
        removed = live_before - con.execute(f"select count(*) from main.{table}").fetchall()[0][0]
        _exec(con, """
            insert into audit.disposition_log
            select ?, ?, ?, ?, ?, record_id, trigger_date, retention_until, ?
            from _to_dispose""", [run_id, executed_at, as_of, rule["id"], table, rule["action"]])
        logged = con.execute("select count(*) from audit.disposition_log where run_id = ? and rule_id = ?",
                             [run_id, rule["id"]]).fetchall()[0][0]
    finally:
        con.unregister("_to_dispose")

    # Reconciliation: the audit trail must match exactly what happened to the data.
    expected = len(to_dispose)
    if removed != expected or logged != expected or (rule["action"] == "archive" and archived != expected):
        raise RetentionError(
            f"{rule['id']}: counts don't reconcile (expected {expected}, removed {removed}, "
            f"logged {logged}{f', archived {archived}' if rule['action'] == 'archive' else ''})")
    result["disposed"] = expected
    return result


def run(con, schedule: dict, as_of: date, execute: bool) -> tuple[str, list[dict]]:
    """Apply every rule in one transaction. Commit if execute, otherwise roll back."""
    holds = {(h["table"], str(h["record_id"])) for h in schedule.get("legal_holds") or []}
    run_id, executed_at = str(uuid.uuid4()), datetime.now()
    ensure_schemas(con)
    _exec(con, "begin transaction")
    try:
        results = [apply_rule(con, rule, as_of, holds, run_id, executed_at)
                   for rule in schedule.get("rules", [])]
    except Exception:
        _exec(con, "rollback")
        raise
    _exec(con, "commit" if execute else "rollback")
    return run_id, results


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--execute", action="store_true", help="dispose of records (default is a dry run)")
    parser.add_argument("--as-of", type=date.fromisoformat, default=DEFAULT_AS_OF,
                        help=f"date to evaluate retention against (default {DEFAULT_AS_OF})")
    args = parser.parse_args()

    if not DB_PATH.exists():
        sys.exit(f"{DB_PATH} not found. Run python3 src/generate_data.py first.")
    con = duckdb.connect(str(DB_PATH))
    run_id, results = run(con, load_schedule(), args.as_of, args.execute)

    mode = "EXECUTED" if args.execute else "DRY RUN (nothing changed)"
    print(f"Retention run {mode} as of {args.as_of}")
    print(f"  {'rule':<8}{'table':<11}{'action':<9}{'expired':>8}{'on hold':>9}{'disposed':>10}")
    for r in results:
        print(f"  {r['rule_id']:<8}{r['table']:<11}{r['action']:<9}{r['expired']:>8}{r['held']:>9}{r['disposed']:>10}")
    total = sum(r["disposed"] for r in results)
    if args.execute:
        print(f"\n{total} record(s) disposed of; run_id {run_id} in audit.disposition_log")
    else:
        print(f"\n{total} record(s) would be disposed of. Re-run with --execute to apply.")


if __name__ == "__main__":
    main()
