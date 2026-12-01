import os
import time
from datetime import datetime
import pandas as pd
import duckdb

# Paths matching your exact folder structure in D:\LogicVeda\CIVICPULSE_CODE
BASE_DIR = r"D:\LogicVeda\CIVICPULSE_CODE"
CSV_PATH = os.path.join(BASE_DIR, "VUVL_dockets_2025_11.csv")
DB_PATH = os.path.join(BASE_DIR, "local_civicpulse.duckdb")
LOG_PATH = os.path.join(BASE_DIR, "run_log.csv")

def parse_mixed_timestamp(series: pd.Series) -> pd.Series:
    formats = [
        "%d-%m-%Y %H:%M",
        "%d/%m/%y %I:%M %p",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
    ]
    parsed = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    for fmt in formats:
        mask = parsed.isna() & series.notna() & (series.astype(str).str.strip() != "")
        if not mask.any():
            break
        parsed.loc[mask] = pd.to_datetime(series.loc[mask].str.strip(), format=fmt, errors="coerce")
    return parsed

def main():
    start_time = time.time()

    # 1. Read the CSV file
    df = pd.read_csv(CSV_PATH, dtype=str)
    rows_read = len(df)

    # 2. Drop private customer names and phone numbers immediately (PII rule)
    df = df.drop(columns=["CONSUMER_NAME", "CONTACT"], errors="ignore")

    # 3. Clean extra spaces from text columns
    for col in ["DOCKET_NO", "NATURE", "SUBDIVISION", "STATUS", "MODE", "FEEDER", "CONS_CAT"]:
        if col in df.columns:
            df[col] = df[col].fillna("").str.strip()

    # 4. Convert text dates into real timestamps
    df["logged_ts"] = parse_mixed_timestamp(df["LOGGED_AT"])
    df["closed_ts"] = parse_mixed_timestamp(df["CLOSED_AT"])

    # 5. Tag bad/excluded rows with a reason code so nothing is silently deleted
    reason = pd.Series("", index=df.index)
    reason = reason.mask((reason == "") & (df["NATURE"].str.upper() == "TEST"), "EXCL_TEST_ROW")
    reason = reason.mask((reason == "") & df["NATURE"].str.upper().str.contains("BILL|NEW CONN", regex=True), "EXCL_OUT_OF_SCOPE")

    bad_logged = df["logged_ts"].isna()
    bad_closed = (df["CLOSED_AT"].fillna("").str.strip() != "") & df["closed_ts"].isna()
    reason = reason.mask((reason == "") & (bad_logged | bad_closed), "ERR_UNPARSEABLE_TS")

    closed_before_open = df["closed_ts"].notna() & (df["closed_ts"] < df["logged_ts"])
    reason = reason.mask((reason == "") & closed_before_open, "ERR_CLOSED_BEFORE_OPEN")

    is_dup = (reason == "") & df.duplicated(subset=["DOCKET_NO"], keep="first")
    reason = reason.mask(is_dup, "WARN_DUPLICATE_DOCKET")

    df["reason_code"] = reason

    # 6. Split into valid rows (loaded) vs. rejected/excluded rows (set aside)
    set_aside_df = df[df["reason_code"] != ""].copy()
    loaded_df = df[df["reason_code"] == ""].copy()

    # 7. Fix blank subdivisions and flag shift-end batch closures (08:00, 16:00, 00:00)
    loaded_df["SUBDIVISION"] = loaded_df["SUBDIVISION"].replace("", "Unallocated")
    closed_time_str = loaded_df["closed_ts"].dt.strftime("%H:%M:%S")
    loaded_df["is_batch_closed"] = closed_time_str.isin(["08:00:00", "16:00:00", "00:00:00"])
    loaded_df["source_file"] = "VUVL_dockets_2025_11.csv"
    set_aside_df["source_file"] = "VUVL_dockets_2025_11.csv"

    # 8. Save into local DuckDB database safely (re-running replaces old rows, no duplicates)
    con = duckdb.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS run_log (
            run_timestamp TIMESTAMP,
            file_name VARCHAR,
            rows_read INTEGER,
            rows_loaded INTEGER,
            rows_set_aside INTEGER,
            time_taken_sec DOUBLE
        )
    """)

    tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
    if "clean_dockets" in tables:
        con.execute("DELETE FROM clean_dockets WHERE source_file = 'VUVL_dockets_2025_11.csv'")
        con.execute("INSERT INTO clean_dockets SELECT * FROM loaded_df")
    else:
        con.execute("CREATE TABLE clean_dockets AS SELECT * FROM loaded_df")

    if "quarantine_dockets" in tables:
        con.execute("DELETE FROM quarantine_dockets WHERE source_file = 'VUVL_dockets_2025_11.csv'")
        con.execute("INSERT INTO quarantine_dockets SELECT * FROM set_aside_df")
    else:
        con.execute("CREATE TABLE quarantine_dockets AS SELECT * FROM set_aside_df")

    elapsed = round(time.time() - start_time, 3)
    rows_loaded = len(loaded_df)
    rows_set_aside = len(set_aside_df)
    assert rows_read == rows_loaded + rows_set_aside

    con.execute(
        "INSERT INTO run_log VALUES (?, ?, ?, ?, ?, ?)",
        [datetime.now(), "VUVL_dockets_2025_11.csv", rows_read, rows_loaded, rows_set_aside, elapsed],
    )

    # Save a clean run_log.csv summary (no personal data)
    con.execute(f"COPY run_log TO '{LOG_PATH}' (HEADER, DELIMITER ',')")

    print("=== RUN LOG SUMMARY ===")
    print(f"File:           VUVL_dockets_2025_11.csv")
    print(f"Rows Read:      {rows_read}")
    print(f"Rows Loaded:    {rows_loaded}")
    print(f"Rows Set Aside: {rows_set_aside}")
    print(f"Time Taken:     {elapsed} seconds")
    print("\n=== ISSUES FOUND (SET ASIDE REASONS) ===")
    print(set_aside_df["reason_code"].value_counts())
    print("\n=== DISTINCT NATURE SPELLINGS ===")
    print(loaded_df["NATURE"].value_counts())
    print("\n=== DISTINCT SUBDIVISION SPELLINGS ===")
    print(loaded_df["SUBDIVISION"].value_counts())

if __name__ == "__main__":
    main()