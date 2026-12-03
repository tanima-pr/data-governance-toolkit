"""Tests for the metadata catalog. Uses a small in-memory DuckDB, not the generated data."""
import csv

import duckdb
import pytest

from catalog import GLOSSARY_PATH, build_catalog, check_completeness, load_glossary, load_labels

GLOSSARY = {
    "source_system": "test",
    "tables": {"people": {
        "description": "Test table", "data_owner": "Owner", "data_steward": "Steward",
        "columns": {"person_id": "Key", "email": "Email address"}}},
}


@pytest.fixture
def con():
    c = duckdb.connect()
    c.execute("create table people (person_id varchar, email varchar)")
    c.execute("insert into people values ('P1', 'a@x.com'), ('P2', null), ('P3', 'c@x.com')")
    return c


def test_profile_and_labels(con):
    labels = {("people", "person_id"): ("Internal", True), ("people", "email"): ("Restricted", False)}
    entries = {e["column"]: e for e in build_catalog(con, GLOSSARY, labels)}
    assert entries["email"]["pct_missing"] == pytest.approx(33.33)
    assert entries["email"]["distinct_values"] == 2
    assert entries["email"]["sensitivity_reviewed"] is False
    assert entries["person_id"]["data_owner"] == "Owner"


def test_restricted_values_are_not_shown(con):
    labels = {("people", "person_id"): ("Internal", True), ("people", "email"): ("Restricted", True)}
    entries = {e["column"]: e for e in build_catalog(con, GLOSSARY, labels)}
    assert entries["email"]["min"] == "(hidden)" and entries["email"]["max"] == "(hidden)"
    assert entries["person_id"]["min"] is None  # text ranges are never shown


def test_numeric_and_date_ranges_are_shown():
    c = duckdb.connect()
    c.execute("create table t (amount double, opened date)")
    c.execute("insert into t values (10.5, date '2020-01-01'), (99.0, date '2021-06-30')")
    labels = {("t", "amount"): ("Confidential", True), ("t", "opened"): ("Internal", True)}
    entries = {e["column"]: e for e in build_catalog(c, {"tables": {}}, labels)}
    assert (entries["amount"]["min"], entries["amount"]["max"]) == (10.5, 99.0)
    assert str(entries["opened"]["max"]) == "2021-06-30"


def test_complete_catalog_has_no_problems(con):
    labels = {("people", "person_id"): ("Internal", True), ("people", "email"): ("Restricted", True)}
    assert check_completeness(build_catalog(con, GLOSSARY, labels), GLOSSARY) == []


def test_missing_description_and_label_are_reported(con):
    con.execute("alter table people add column phone varchar")
    labels = {("people", "person_id"): ("Internal", True), ("people", "email"): ("Restricted", True)}
    problems = check_completeness(build_catalog(con, GLOSSARY, labels), GLOSSARY)
    assert "people.phone: missing description" in problems
    assert "people.phone: missing sensitivity" in problems


def test_stale_glossary_entry_is_reported(con):
    glossary = {**GLOSSARY, "tables": {"people": {**GLOSSARY["tables"]["people"], "columns": {
        "person_id": "Key", "email": "Email", "fax": "Removed column"}}}}
    labels = {("people", "person_id"): ("Internal", True), ("people", "email"): ("Restricted", True)}
    problems = check_completeness(build_catalog(con, glossary, labels), glossary)
    assert "people.fax: in glossary but not in the database" in problems


def test_reviewed_label_wins_over_suggestion(tmp_path):
    path = tmp_path / "review.csv"
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["table_name", "column_name", "suggested_label", "reviewed_label"])
        w.writeheader()
        w.writerow({"table_name": "t", "column_name": "a", "suggested_label": "Confidential", "reviewed_label": "Public"})
        w.writerow({"table_name": "t", "column_name": "b", "suggested_label": "Internal", "reviewed_label": ""})
    labels = load_labels(path)
    assert labels[("t", "a")] == ("Public", True)
    assert labels[("t", "b")] == ("Internal", False)


def test_real_glossary_documents_every_generated_column():
    """The project's glossary must describe every column generate_data.py creates."""
    expected = {
        "customers": {"customer_id", "full_name", "email", "phone", "date_of_birth",
                      "postal_code", "province", "created_date"},
        "policies": {"policy_id", "customer_id", "product", "annual_premium", "start_date", "end_date"},
        "claims": {"claim_id", "policy_id", "opened_date", "closed_date", "amount", "adjuster_notes"},
    }
    tables = load_glossary(GLOSSARY_PATH)["tables"]
    for table, columns in expected.items():
        assert set(tables[table]["columns"]) == columns
        assert tables[table]["data_owner"] and tables[table]["data_steward"]
