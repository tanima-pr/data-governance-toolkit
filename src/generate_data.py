"""Generate synthetic customers, policies and claims with planted data-quality and retention problems."""
import random
from datetime import date, timedelta
from pathlib import Path
import duckdb, pandas as pd
from faker import Faker

fake = Faker("en_CA"); Faker.seed(42); random.seed(42)
N_CUST, TODAY = 2000, date(2026, 12, 1)

def customers():
    rows = []
    for i in range(N_CUST):
        rows.append({"customer_id": f"C{i:05d}", "full_name": fake.name(),
                     "email": fake.email(), "phone": fake.phone_number(),
                     "date_of_birth": fake.date_of_birth(minimum_age=18, maximum_age=90),
                     "postal_code": fake.postcode(), "province": fake.province_abbr(),
                     "created_date": fake.date_between(date(2012, 1, 1), TODAY)})
    df = pd.DataFrame(rows)
    df.loc[df.sample(40, random_state=1).index, "date_of_birth"] = None        # planted: missing DOB
    df.loc[df.sample(25, random_state=2).index, "email"] = "not-an-email"      # planted: invalid email
    dupes = df.sample(15, random_state=3).copy()
    dupes["customer_id"] = [f"C9{i:04d}" for i in range(15)]                    # planted: duplicate people
    return pd.concat([df, dupes], ignore_index=True)

def policies(cust):
    rows = []
    for j, cid in enumerate(random.choices(cust["customer_id"], k=3000)):
        start = fake.date_between(date(2012, 1, 1), TODAY)
        rows.append({"policy_id": f"P{j:05d}", "customer_id": cid,
                     "product": random.choice(["Auto", "Home", "Life", "Travel"]),
                     "annual_premium": round(random.uniform(300, 4000), 2),
                     "start_date": start, "end_date": start + timedelta(days=365)})
    return pd.DataFrame(rows)

def claims(pol):
    rows = []
    for k, p in enumerate(pol.sample(1200, random_state=4).itertuples()):
        opened = p.start_date + timedelta(days=random.randint(1, 360))
        rows.append({"claim_id": f"CL{k:05d}", "policy_id": p.policy_id,
                     "opened_date": opened, "closed_date": opened + timedelta(days=random.randint(5, 120)),
                     "amount": round(random.uniform(200, 50000), 2),
                     "adjuster_notes": fake.sentence(nb_words=12)})
    return pd.DataFrame(rows)  # claims closed before ~2019 are already past a 7-year retention rule

if __name__ == "__main__":
    c = customers(); p = policies(c); cl = claims(p)
    db_path = Path(__file__).resolve().parent.parent / "data" / "governance.duckdb"
    db_path.parent.mkdir(exist_ok=True)  # data/ is gitignored, so a fresh clone has no folder
    con = duckdb.connect(str(db_path))
    # Start clean: regenerating the data also resets the Day 4 archive and audit log.
    con.execute("drop schema if exists archive cascade")
    con.execute("drop schema if exists audit cascade")
    for name, df in {"customers": c, "policies": p, "claims": cl}.items():
        con.execute(f"create or replace table {name} as select * from df")
        print(f"{name}: {len(df):,} rows")
    print("closed claims older than 7 years:",
          con.execute("select count(*) from claims where closed_date < date '2019-12-01'").fetchone()[0])
