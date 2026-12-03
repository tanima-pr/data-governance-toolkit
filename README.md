# Data Governance Toolkit

[![CI](https://github.com/tanima-pr/data-governance-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/tanima-pr/data-governance-toolkit/actions/workflows/ci.yml)

A small, working version of what a data governance team does day to day, built on **synthetic
insurance data** (customers, policies and claims):

1. **Classification**: label every column by sensitivity, with rules first and a person reviewing.
2. **Metadata catalog**: business definitions, owners and stewards, plus profiled technical metadata.
3. **Retention and disposition**: apply a retention schedule, honour legal holds, and log every record disposed of.
4. **Issue management**: data quality checks feed an issue log with owners, due dates and remediation.
5. **Metrics**: export coverage, issue and disposition numbers for a dashboard.

Everything runs locally with Python and DuckDB, and is tested in CI.

> **All data is synthetic**, generated with Faker. No real personal data is used anywhere.
> **Retention periods are illustrative**, not legal advice and not any organization's actual schedule.

## Quick start

```bash
python3 -m pip install -r requirements.txt

python3 src/generate_data.py          # 1. synthetic data with planted problems
python3 src/classify.py               # 2. suggest sensitivity labels -> review the CSV
python3 src/catalog.py                # 3. build the catalog
python3 src/retention.py              # 4a. dry run: what would be disposed of
python3 src/retention.py --execute    # 4b. dispose of records and write the audit log
python3 src/quality.py                # 5. run checks and update the issue log
python3 src/metrics.py                # 6. export dashboard data

python3 -m pytest                     # tests
```

Running `generate_data.py` again resets everything, including the archive and audit log.

## What each part does

### 1. Synthetic data ([src/generate_data.py](src/generate_data.py))
2,015 customers, 3,000 policies and 1,200 claims in DuckDB, with problems planted on purpose:
missing dates of birth, invalid emails, duplicate customers, and claims already past retention.

### 2. Classification ([src/classify.py](src/classify.py))
Each column gets one of four labels: **Public, Internal, Confidential, Restricted**.
- Rules check the column **name** and a **sample of its values** (email, phone, 9-digit ID numbers,
  Canadian postal codes). If the two disagree, the more sensitive label wins.
- Columns no rule matches default to **Confidential** until a person reviews them. Unknown means sensitive.
- `--llm` optionally asks an LLM for a label and a reason for those undecided columns. Only columns not
  already flagged as personal data are sent.
- Suggestions go to [governance/classification_review.csv](governance/classification_review.csv),
  where a reviewer records the final label. Re-running never overwrites a review.

### 3. Metadata catalog ([src/catalog.py](src/catalog.py))
- **Business metadata** in [governance/glossary.yaml](governance/glossary.yaml): a definition for every
  column, a **data owner** and **data steward** for every table (roles, not names), business terms and lineage.
- **Technical metadata** profiled from the data: type, % missing, distinct values, range.
- Output: [governance/catalog.md](governance/catalog.md) (readable on GitHub, with a lineage diagram) and `catalog.json`.
- The catalog **doesn't leak what it describes**: ranges are hidden for Restricted columns and never shown for text.
- The script **fails if any column lacks a description, owner, steward or label**, so CI catches undocumented columns.

### 4. Retention and disposition ([src/retention.py](src/retention.py))
Rules live in [governance/retention_schedule.yaml](governance/retention_schedule.yaml):

| Rule | Records | Kept for | Then |
|---|---|---|---|
| CLM-01 | Closed claims | 7 years after closing | archive |
| POL-01 | Policies | 7 years after cover ends, and while any of their claims are kept | archive |
| CUS-01 | Customer personal data | until no policy is kept and the record is 7+ years old | **delete** |

- **Legal holds** override every rule.
- **Parents wait for children**: a policy isn't disposed of while one of its claims must be kept.
- **Personal data is deleted, not archived**, because keeping it longer than needed is itself a privacy risk.
- One transaction per run. Before committing, rows removed, archived and logged must reconcile exactly;
  if they don't, nothing changes.
- Every record disposed of is written to `audit.disposition_log` (record, rule, trigger date, retention end, action).
- **Dry run is the default** and runs the same code, then rolls back, so its numbers match the real run.

### 5. Data quality and issue log ([src/quality.py](src/quality.py))
11 checks across completeness, validity, uniqueness, consistency, referential integrity, retention
compliance and classification review. Failing checks become issues in
[governance/issue_log.csv](governance/issue_log.csv) with an **owner** (the table's steward),
**severity**, **due date** (14 / 30 / 60 days for High / Medium / Low), **remediation** and **outstanding actions**.

Issue lifecycle: **Open → In progress → Resolved → Closed**. The script updates what it measures and
never overwrites what people write. A check that starts passing moves its issue to Resolved; a person
closes it after verifying. If the problem comes back, the issue is reopened.

### 6. Metrics ([src/metrics.py](src/metrics.py))
Writes CSVs to `dashboard/data/` for any BI tool: KPIs, classification by column, issues with an overdue
flag, dispositions by rule, and a 12-month forecast of records reaching end of retention.

## Dashboard

A one-page Power BI dashboard built from `dashboard/data/` shows classification coverage and review
progress, open and overdue issues, records disposed of by rule, and records due for disposition over the
next 12 months. Build steps: [dashboard/POWER_BI.md](dashboard/POWER_BI.md).

<!-- ![Data governance dashboard](dashboard/dashboard.png) -->

## Results (current run)

| Measure | Result |
|---|---|
| Columns catalogued, with description, owner and steward | 20 / 20 |
| Classification coverage | 100% (17 by rules, 3 flagged for review) |
| Labels reviewed by a person | 20 / 20 (5 changed from the suggestion) |
| Records disposed of | 2,387 (577 claims archived, 1,356 policies archived, 454 customers deleted) |
| Records kept on legal hold | 1 |
| Records due for disposition in the next 12 months | 427 |
| Quality checks | 11 run, 5 failing → 5 open issues, 1 resolved |
| Tests | 39 passing |

**A finding that wasn't planted:** profiling in the catalog showed claims dated after the data's as-of date.
The generator lets a claim open up to a year after its policy starts, which can be in the future.
It's logged as issues DQ-04 and DQ-05 (47 and 58 claims) rather than silently fixed, the same way a real
source-system defect would be.

**Why some counts are below what was planted:** 40 missing dates of birth were planted, but 31 remain,
because retention deleted 454 old customer records first. Checks run on the data as it is now.

## Design decisions

- **Synthetic data on purpose.** Building controls on real personal data would itself be a governance failure.
  Synthetic data also makes the planted problems known, so the checks can be shown to catch them.
- **Human in the loop.** Rules and the LLM suggest; a person decides. Reviews are never overwritten.
- **Fail safe.** Unknown columns default to Confidential; dry run is the default; a failed reconciliation rolls back.
- **Everything is auditable.** Classification decisions, dispositions and issues all leave a record.

## Project structure

```
src/                generate_data, classify, catalog, retention, quality, metrics
governance/         glossary, retention schedule, classification review, catalog, issue log
dashboard/data/     exported metrics (CSV)
tests/              pytest, 39 tests
.github/workflows/  CI: tests plus the full pipeline end to end
```

## Limitations

- One database and three tables. A real program spans many systems; what changes at scale is coordination
  and ownership more than the controls themselves.
- Retention periods are illustrative. Real periods come from legal and compliance review.
- Sensitivity rules cover common Canadian patterns; a production classifier would need more patterns and testing.
