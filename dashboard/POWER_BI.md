# Building the governance dashboard in Power BI

One page, built from the CSVs in `dashboard/data/`, takes about 1 to 2 hours the first time.
You need Power BI Desktop, which is free from the Microsoft Store and runs on Windows only.

**Before you start:** finish the label review on the Mac and re-run the pipeline (step 0), so the
dashboard shows your reviewed labels instead of 0%.

## 0. Refresh the data (on the Mac)

```bash
python3 src/classify.py
python3 src/catalog.py
python3 src/quality.py
python3 src/metrics.py
```

`classify.py` picks up your reviewed labels, `quality.py` moves GOV-02 to Resolved once all 20 are
reviewed, and `metrics.py` rewrites `dashboard/data/*.csv`.

Then get the five CSVs onto the Windows machine: push to GitHub and download the repo as a ZIP,
or copy the `dashboard/data` folder with OneDrive or a USB stick.

## 1. Load the data

**Home → Get data → Text/CSV**, once for each file. Click **Transform Data** (not Load) the first time.

| File | Use |
|---|---|
| `classification.csv` | coverage and review status |
| `issues.csv` | issue log |
| `dispositions.csv` | records disposed of |
| `disposition_forecast.csv` | records due in the next 12 months |
| `kpis.csv` | optional; the measures below calculate the same numbers |

In **Power Query**, check the column types (the icon in each column header), then **Close & Apply**:
- `classification`: `reviewed` → True/False
- `issues`: `is_open`, `is_overdue` → True/False; `due_date`, `first_detected`, `last_detected`, `resolved_on` → Date; `records_affected` → Whole number
- `dispositions`: `run_date` → Date; `records` → Whole number
- `disposition_forecast`: `records` → Whole number. Keep `month` as Text (it's `YYYY-MM`, so it sorts correctly).

The tables don't need relationships; each visual uses one table.

## 2. Measures

Select a table, then **Modeling → New measure**, and paste one at a time:

```dax
Columns catalogued = COUNTROWS ( classification )

Classification coverage % =
DIVIDE (
    COUNTROWS ( FILTER ( classification, NOT ISBLANK ( classification[sensitivity] ) ) ),
    COUNTROWS ( classification )
)

Labels reviewed % =
DIVIDE (
    CALCULATE ( COUNTROWS ( classification ), classification[reviewed] = TRUE () ),
    COUNTROWS ( classification )
)

Open issues = CALCULATE ( COUNTROWS ( issues ), issues[is_open] = TRUE () )

Open high-severity issues =
CALCULATE ( COUNTROWS ( issues ), issues[is_open] = TRUE (), issues[severity] = "High" )

Overdue issues = CALCULATE ( COUNTROWS ( issues ), issues[is_overdue] = TRUE () )

Records disposed of = SUM ( dispositions[records] )

Due for disposition (12 months) = SUM ( disposition_forecast[records] )
```

Format the two `%` measures as **Percentage** (Measure tools → Format).

**Sort labels from least to most sensitive.** On `classification`, add a **New column**:

```dax
Sensitivity order =
SWITCH ( classification[sensitivity], "Public", 1, "Internal", 2, "Confidential", 3, "Restricted", 4 )
```

Then select the `sensitivity` column → **Column tools → Sort by column → Sensitivity order**.
Do the same for severity on `issues`, with Low 1, Medium 2, High 3.

## 3. Layout (one page: "Data governance overview")

```
+-------------------------------------------------------------------------------+
| Data governance overview          [Severity slicer]  [Status slicer]          |
+-----------+-----------+-----------+-----------+-----------+-------------------+
| Coverage% | Reviewed% | Open      | High open | Overdue   | Disposed | Due 12m|
+-----------+-----------+-----------+-----------+-----------+-------------------+
| Columns by sensitivity           | Issue log (table)                          |
| (stacked bar, reviewed vs not)   | issue_id, title, severity, owner,          |
|                                  | status, records_affected, due_date         |
+----------------------------------+--------------------------------------------+
| Records disposed of, by rule     | Records due for disposition, next 12 months|
| (clustered bar)                  | (stacked column by month)                  |
+----------------------------------+--------------------------------------------+
| Synthetic data. Retention periods are illustrative.                           |
+-------------------------------------------------------------------------------+
```

| Visual | Type | Fields |
|---|---|---|
| KPI row | **Card** (one per measure; 7 cards) | each measure from step 2 |
| Columns by sensitivity | **Stacked bar** | Y: `classification[sensitivity]`, X: `Columns catalogued`, Legend: `reviewed` |
| Issue log | **Table** | `issue_id`, `title`, `severity`, `owner`, `status`, `records_affected`, `due_date` |
| Disposed of by rule | **Clustered bar** | Y: `dispositions[rule_id]`, X: `records`, Legend: `action` |
| Due next 12 months | **Stacked column** | X: `disposition_forecast[month]`, Y: `records`, Legend: `rule_id` |
| Slicers | **Slicer** | `issues[severity]`, `issues[status]` |
| Footer | **Text box** | "Synthetic data. Retention periods are illustrative, not legal advice." |

Finishing touches:
- **Issue table:** Format → Cell elements → Background color on `severity` (High red, Medium amber, Low grey),
  and on `due_date` with a rule that highlights dates before today.
- **Slicers** affect the issue visuals only. Select a slicer, then **Format → Edit interactions**, and set the
  classification and disposition visuals to *None*.
- Use one font and at most three colours. Give each visual a plain-English title, such as "Open issues by severity" rather than "Count of issue_id".

## 4. Save and add to the repo

1. **File → Save as** `dashboard/governance_dashboard.pbix`.
2. Take a screenshot of the full page (Windows: **Win + Shift + S**) and save it as `dashboard/dashboard.png`.
3. Copy both files into the repo, then in the README's *Dashboard* section, delete the `<!--` and `-->` around the image line.
4. Commit: `git add dashboard/ README.md && git commit -m "Add Power BI dashboard"`.

## 5. Refreshing later

Re-run `quality.py` and `metrics.py` on the Mac, copy the new CSVs over the old ones, and click **Home → Refresh**.

## What to say about it in an interview

- "The cards are what a governance lead checks each week: coverage, review progress, open and overdue issues."
- "The forecast shows disposition volume coming up, so data owners can plan approvals instead of reacting."
- "The data comes from the same pipeline CI runs, so the dashboard and the controls can't drift apart."
