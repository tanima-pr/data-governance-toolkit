"""Tests for the rule-based classifier. No database or API key needed."""
import csv

import pandas as pd
import pytest

from classify import LABELS, classify_column, write_review_file


@pytest.mark.parametrize("column, values, expected", [
    ("email", ["a@x.com", "b@y.ca", "not-an-email"], "Restricted"),
    ("contact", ["a@x.com", "b@y.ca", "c@z.org", "d@w.net", "e@v.io"], "Restricted"),  # caught by values alone
    ("phone", ["416-555-0101"], "Restricted"),
    ("date_of_birth", ["1990-01-01"], "Restricted"),
    ("full_name", ["Jane Doe"], "Restricted"),
    ("ref_code", ["123-456-789", "987 654 321", "111222333"], "Restricted"),  # SIN-shaped numbers
    ("postal_code", ["M5V 2T6"], "Confidential"),
    ("annual_premium", [1200.5], "Confidential"),
    ("policy_id", ["P00001"], "Internal"),
    ("opened_date", ["2020-01-01"], "Internal"),
])
def test_rules(column, values, expected):
    assert classify_column(column, pd.Series(values))["suggested_label"] == expected


def test_more_sensitive_label_wins():
    # The name says "key" (Internal), but the values are email addresses (Restricted).
    result = classify_column("customer_id", pd.Series(["a@x.com", "b@y.ca", "c@z.org"]))
    assert result["suggested_label"] == "Restricted"
    assert result["method"] == "name+pattern"


def test_unknown_column_defaults_to_cautious_label():
    result = classify_column("product", pd.Series(["Auto", "Home"]))
    assert result["method"] == "needs_review"
    assert result["suggested_label"] == "Confidential"


def test_empty_column_does_not_crash():
    assert classify_column("notes", pd.Series([None, None]))["suggested_label"] in LABELS


def test_rerun_keeps_human_review(tmp_path):
    path = tmp_path / "review.csv"
    row = {"table_name": "claims", "column_name": "amount", "data_type": "DOUBLE",
           "suggested_label": "Confidential", "method": "name", "reason": "r"}
    first = write_review_file([dict(row)], path)
    assert first[0]["reviewed_label"] == ""

    # Simulate a reviewer filling in the file.
    with path.open(newline="") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)
    rows[0].update(reviewed_label="Restricted", reviewer="Tanima", reviewed_on="2026-12-03")
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    second = write_review_file([dict(row)], path)
    assert second[0]["reviewed_label"] == "Restricted"
    assert second[0]["reviewer"] == "Tanima"
