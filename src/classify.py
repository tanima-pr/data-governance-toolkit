"""Day 2: classify every column by sensitivity, then hand the labels to a human for review.

How it works
1. Rules look at each column's name and a sample of its values (email, phone, date of
   birth, postal code, ID-style numbers, money amounts, keys and dates).
2. Columns the rules can't decide are marked for review with the cautious default
   label (Confidential). With --llm, an LLM suggests a label and a reason for them.
3. Everything goes into governance/classification_review.csv. You fill in reviewed_label.
   Re-running keeps your reviews; it only refreshes the suggestions.

Labels (lowest to highest): Public, Internal, Confidential, Restricted.

Usage
    python3 src/classify.py          # rules only: free, runs in CI
    python3 src/classify.py --llm    # also ask an LLM about the columns the rules couldn't decide
"""
import argparse
import csv
import json
import re
import sys
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "governance.duckdb"
REVIEW_PATH = ROOT / "governance" / "classification_review.csv"

LABELS = ["Public", "Internal", "Confidential", "Restricted"]
DEFAULT_LABEL = "Confidential"  # fail safe: unknown columns are treated as sensitive until reviewed

REVIEW_FIELDS = ["table_name", "column_name", "data_type", "suggested_label", "method",
                 "reason", "reviewed_label", "reviewer", "reviewed_on", "review_notes"]
HUMAN_FIELDS = ["reviewed_label", "reviewer", "reviewed_on", "review_notes"]

# --- Rules -------------------------------------------------------------------------------

# Column-name rules, checked in order; first match wins.
NAME_RULES = [
    (r"(^|_)(sin|ssn|social_insurance|passport|licen[cs]e_no|health_card)", "Restricted", "government ID"),
    (r"(^|_)(full_name|first_name|last_name|name)$", "Restricted", "person's name"),
    (r"email", "Restricted", "email address"),
    (r"phone|mobile", "Restricted", "phone number"),
    (r"date_of_birth|(^|_)dob$|birth", "Restricted", "date of birth"),
    (r"postal|zip", "Confidential", "postal code (quasi-identifier)"),
    (r"amount|premium|salary|balance|income", "Confidential", "financial amount"),
    (r"_id$", "Internal", "record key"),
    (r"_date$|_at$", "Internal", "operational date"),
]

# Value patterns: a column matches if at least 80% of sampled non-null values do.
VALUE_PATTERNS = [
    (re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$"), "Restricted", "values look like email addresses"),
    (re.compile(r"^\d{3}[- ]?\d{3}[- ]?\d{3}$"), "Restricted", "values look like 9-digit ID numbers"),
    (re.compile(r"^(\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(\s*x\d+)?$"), "Restricted", "values look like phone numbers"),
    (re.compile(r"^[A-Z]\d[A-Z] ?\d[A-Z]\d$"), "Confidential", "values look like Canadian postal codes"),
]
MATCH_THRESHOLD = 0.8


def rank(label: str) -> int:
    return LABELS.index(label)


def classify_by_name(column: str):
    for pattern, label, why in NAME_RULES:
        if re.search(pattern, column.lower()):
            return label, f"name suggests {why}"
    return None


def classify_by_values(values: pd.Series, sample_size: int = 200):
    sample = values.dropna().astype(str).str.strip()
    sample = sample[sample != ""].head(sample_size)
    if sample.empty:
        return None
    for pattern, label, why in VALUE_PATTERNS:
        share = sample.map(lambda v: bool(pattern.match(v))).mean()
        if share >= MATCH_THRESHOLD:
            return label, f"{why} ({share:.0%} of sample)"
    return None


def classify_column(column: str, values: pd.Series) -> dict:
    """Combine name and value rules. If both fire, the more sensitive label wins."""
    by_name, by_values = classify_by_name(column), classify_by_values(values)
    hits = [h for h in (by_name, by_values) if h]
    if not hits:
        return {"suggested_label": DEFAULT_LABEL, "method": "needs_review",
                "reason": "no rule matched; cautious default until reviewed"}
    label, _ = max(hits, key=lambda h: rank(h[0]))
    method = "name+pattern" if len(hits) == 2 else ("name" if by_name else "pattern")
    return {"suggested_label": label, "method": method, "reason": "; ".join(h[1] for h in hits)}


# --- LLM suggestions (optional) ----------------------------------------------------------

LLM_MODEL = "claude-opus-5-5"


def llm_suggest(columns: list[dict]) -> dict:
    """Ask an LLM for a label for each column the rules couldn't decide.

    Only columns the rules did NOT flag as sensitive are sent, with three sample values each.
    Sending identified personal data to an outside service would itself be a governance problem.
    """
    import anthropic

    schema = {
        "type": "object",
        "properties": {"columns": {"type": "array", "items": {
            "type": "object",
            "properties": {"table_name": {"type": "string"}, "column_name": {"type": "string"},
                           "label": {"type": "string", "enum": LABELS},
                           "reason": {"type": "string"}},
            "required": ["table_name", "column_name", "label", "reason"],
            "additionalProperties": False}}},
        "required": ["columns"],
        "additionalProperties": False,
    }
    prompt = (
        "You are helping a data governance analyst at a Canadian insurer classify columns by sensitivity.\n"
        "Labels: Public (safe to publish, e.g. reference lists), Internal (operational, low harm if exposed), "
        "Confidential (business or customer-linked data, moderate harm), Restricted (identifies a person or "
        "is sensitive personal, health or financial data, or free text that may contain it).\n"
        "For each column give one label and a one-sentence reason. When unsure, choose the more sensitive label.\n\n"
        f"Columns:\n{json.dumps(columns, indent=2, default=str)}"
    )
    client = anthropic.Anthropic()
    response = client.beta.messages.create(
        model=LLM_MODEL,
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        print("The model declined this request; keeping the rule-based defaults.")
        return {}
    text = next(b.text for b in response.content if b.type == "text")
    return {(c["table_name"], c["column_name"]): c for c in json.loads(text)["columns"]}


# --- Review file ---------------------------------------------------------------------------

def load_existing_reviews(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open(newline="") as f:
        return {(r["table_name"], r["column_name"]): r for r in csv.DictReader(f)}


def build_rows(con, use_llm: bool) -> list[dict]:
    cols = con.execute("""
        select table_name, column_name, data_type from information_schema.columns
        where table_schema = 'main' order by table_name, ordinal_position""").fetchall()
    rows = []
    for table, column, dtype in cols:
        values = con.execute(f'select "{column}" from {table} limit 500').df()[column]
        row = {"table_name": table, "column_name": column, "data_type": dtype}
        row.update(classify_column(column, values))
        row["_samples"] = values.dropna().astype(str).head(3).tolist()
        rows.append(row)

    if use_llm:
        unclear = [r for r in rows if r["method"] == "needs_review"]
        if unclear:
            print(f"Asking {LLM_MODEL} about {len(unclear)} column(s) the rules couldn't decide...")
            payload = [{"table_name": r["table_name"], "column_name": r["column_name"],
                        "data_type": r["data_type"], "sample_values": r["_samples"]} for r in unclear]
            suggestions = llm_suggest(payload)
            for r in unclear:
                hit = suggestions.get((r["table_name"], r["column_name"]))
                if hit and hit["label"] in LABELS:
                    r.update(suggested_label=hit["label"], method="llm", reason=hit["reason"])
    return rows


def write_review_file(rows: list[dict], path: Path) -> list[dict]:
    """Write suggestions, keeping any human review already in the file."""
    existing = load_existing_reviews(path)
    out = []
    for r in rows:
        prev = existing.get((r["table_name"], r["column_name"]), {})
        # Don't let a rules-only run overwrite an earlier LLM suggestion.
        if r["method"] == "needs_review" and prev.get("method") == "llm":
            r = {**r, **{k: prev[k] for k in ("suggested_label", "method", "reason")}}
        row = {k: r.get(k, "") for k in REVIEW_FIELDS if k not in HUMAN_FIELDS}
        row.update({k: prev.get(k, "") for k in HUMAN_FIELDS})
        out.append(row)
    path.parent.mkdir(exist_ok=True)
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=REVIEW_FIELDS)
        writer.writeheader()
        writer.writerows(out)
    return out


def summarize(rows: list[dict]) -> None:
    total = len(rows)
    reviewed = [r for r in rows if r["reviewed_label"]]
    invalid = [r for r in reviewed if r["reviewed_label"] not in LABELS]
    overridden = [r for r in reviewed if r["reviewed_label"] in LABELS
                  and r["reviewed_label"] != r["suggested_label"]]
    print(f"\n{total} columns classified -> {REVIEW_PATH.relative_to(ROOT)}")
    for label in reversed(LABELS):
        print(f"  {label:<13}{sum(r['suggested_label'] == label for r in rows):>3} suggested")
    by_method = pd.Series([r["method"] for r in rows]).value_counts()
    print("  methods: " + ", ".join(f"{m} {n}" for m, n in by_method.items()))
    print(f"\nReview coverage: {len(reviewed) - len(invalid)}/{total} ({(len(reviewed) - len(invalid)) / total:.0%})")
    if overridden:
        print(f"  {len(overridden)} reviewed label(s) differ from the suggestion (fine, if deliberate)")
    for r in invalid:
        print(f"  ! {r['table_name']}.{r['column_name']}: '{r['reviewed_label']}' is not one of {LABELS}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--llm", action="store_true", help="ask an LLM about columns the rules couldn't decide")
    args = parser.parse_args()

    if not DB_PATH.exists():
        sys.exit(f"{DB_PATH} not found. Run python3 src/generate_data.py first.")
    con = duckdb.connect(str(DB_PATH), read_only=True)
    rows = build_rows(con, args.llm)
    summarize(write_review_file(rows, REVIEW_PATH))


if __name__ == "__main__":
    main()
