"""CivicPulse Phase 1 — VUVL Power Restoration & SLA Streamlit Dashboard (Week 3).

Integrates `measures.py` (PR #6, merged on `main`) with `civicpulse.duckdb`
or `data/warehouse/*.parquet` (`clean_dockets`, `rejects`, `duplicate_audit`),
`VUVL_dockets_targets.csv`, `run_log.csv`, and `rejects_summary.csv`.
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

try:
    from measures import (
        calculate_median_time_to_close,
        calculate_open_backlog,
        calculate_p90_time_to_close,
        calculate_share_closed_within_allowed_time,
        calculate_volume,
    )

    MEASURES_AVAILABLE = True
except ImportError:
    MEASURES_AVAILABLE = False

# ---------------------------------------------------------------------------
# Paths & Configuration (portable across environments)
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("CIVICPULSE_DB_PATH", BASE_DIR / "civicpulse.duckdb"))
RAW_DIR = Path(os.getenv("CIVICPULSE_RAW_DIR", BASE_DIR / "data"))
WAREHOUSE_DIR = Path(os.getenv("CIVICPULSE_WAREHOUSE_DIR", BASE_DIR / "data" / "warehouse"))
_DEFAULT_TARGETS = (
    BASE_DIR / "VUVL_dockets_targets.csv"
    if (BASE_DIR / "VUVL_dockets_targets.csv").exists()
    else RAW_DIR / "VUVL_dockets_targets.csv"
)
TARGETS_PATH = Path(os.getenv("CIVICPULSE_TARGETS_PATH", _DEFAULT_TARGETS))
RUN_LOG_PATH = BASE_DIR / "run_log.csv"
REJECTS_SUMMARY_PATH = BASE_DIR / "rejects_summary.csv"

# Client rule CL-004: Mixed subdivisions treated as Rural for SLA standards
RURAL_MIXED_SUBDIVISIONS = {"Hingna", "Kamptee", "Butibori"}

st.set_page_config(
    page_title="CivicPulse Phase 1 | VUVL Restoration Dashboard",
    page_icon="⚡",
    layout="wide",
)


@st.cache_data(ttl=300)
def load_warehouse_data(
    db_path: Path,
    warehouse_dir: Path,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    clean_df = pd.DataFrame()
    rejects_df = pd.DataFrame()
    dup_df = pd.DataFrame()

    if db_path.exists():
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
            if "clean_dockets" in tables:
                clean_df = con.execute("SELECT * FROM clean_dockets").fetchdf()
            if "rejects" in tables:
                rejects_df = con.execute("SELECT * FROM rejects").fetchdf()
            if "duplicate_audit" in tables:
                dup_df = con.execute("SELECT * FROM duplicate_audit").fetchdf()
        finally:
            con.close()
    elif (warehouse_dir / "clean_dockets.parquet").exists():
        clean_df = pd.read_parquet(warehouse_dir / "clean_dockets.parquet")
        if (warehouse_dir / "rejects.parquet").exists():
            rejects_df = pd.read_parquet(warehouse_dir / "rejects.parquet")
        if (warehouse_dir / "duplicate_audit.parquet").exists():
            dup_df = pd.read_parquet(warehouse_dir / "duplicate_audit.parquet")

    for col in ("logged_ts", "closed_ts"):
        if col in clean_df.columns:
            clean_df[col] = pd.to_datetime(clean_df[col], errors="coerce")

    return clean_df, rejects_df, dup_df


@st.cache_data(ttl=300)
def load_csv_if_exists(path: Path) -> pd.DataFrame:
    if path.exists():
        return pd.read_csv(path)
    return pd.DataFrame()


def build_area_mapping(df: pd.DataFrame) -> dict[str, str]:
    """Build subdivision -> Urban/Rural mapping (CL-004 default pending final confirmation)."""
    if df.empty or "subdivision_clean" not in df.columns:
        return {}
    mapping: dict[str, str] = {}
    for subdiv in df["subdivision_clean"].dropna().unique():
        if subdiv == "Unallocated":
            continue
        mapping[subdiv] = "Rural" if subdiv in RURAL_MIXED_SUBDIVISIONS else "Urban"
    return mapping


def apply_subdivision_and_sla_rules(
    df: pd.DataFrame,
    include_unallocated: bool,
) -> pd.DataFrame:
    if df.empty:
        return df

    out = df.copy()
    if "subdivision_clean" in out.columns and not include_unallocated:
        out = out[out["subdivision_clean"].fillna("Unallocated") != "Unallocated"]

    if "subdivision_clean" in out.columns:
        out["area_type"] = out["subdivision_clean"].apply(
            lambda s: "Unallocated"
            if pd.isna(s) or s == "Unallocated"
            else ("Rural" if s in RURAL_MIXED_SUBDIVISIONS else "Urban / Pending Mapping")
        )

    # CL-005: Agricultural (AG) consumers always follow Rural SLA
    cat_col = next((c for c in ("CONSUMER_CATEGORY", "consumer_category", "category") if c in out.columns), None)
    if cat_col:
        is_ag = out[cat_col].astype(str).str.upper().str.strip().eq("AG")
        out.loc[is_ag, "area_type"] = "Rural"

    return out


def compute_kpis(
    df: pd.DataFrame,
    targets_df: pd.DataFrame,
    area_by_subdivision: dict[str, str],
) -> dict[str, float | int | None]:
    if df.empty:
        return {"volume": 0, "median_hrs": None, "p90_hrs": None, "open_backlog": 0, "sla_pct": None}

    if MEASURES_AVAILABLE:
        has_targets = not targets_df.empty and {"NATURE", "URBAN_HRS", "RURAL_HRS"}.issubset(targets_df.columns)
        sla_pct = (
            calculate_share_closed_within_allowed_time(df, targets_df, area_by_subdivision)
            if has_targets and area_by_subdivision
            else None
        )

        return {
            "volume": calculate_volume(df),
            "median_hrs": calculate_median_time_to_close(df),
            "p90_hrs": calculate_p90_time_to_close(df),
            "open_backlog": calculate_open_backlog(df),
            "sla_pct": sla_pct,
        }

    # Fallback calculation when measures.py is not yet on PYTHONPATH
    closed = df.dropna(subset=["logged_ts", "closed_ts"]).copy()
    closed["restore_hrs"] = (closed["closed_ts"] - closed["logged_ts"]).dt.total_seconds() / 3600.0
    open_mask = df["closed_ts"].isna() if "closed_ts" in df.columns else pd.Series(False, index=df.index)
    return {
        "volume": int(len(df)),
        "median_hrs": float(closed["restore_hrs"].median()) if not closed.empty else None,
        "p90_hrs": float(closed["restore_hrs"].quantile(0.90)) if not closed.empty else None,
        "open_backlog": int(open_mask.sum()),
        "sla_pct": None,
    }


def main() -> None:
    st.title("⚡ CivicPulse Phase 1 — VUVL Power Restoration Dashboard")
    st.caption(
        "Vidarbha Urja Vitaran Limited (Nagpur Region) · Nov 2025 – Oct 2026 · "
        "Audit-safe restoration & SLA monitoring"
    )

    if not MEASURES_AVAILABLE:
        st.warning(
            "`measures.py` was not found in the Python path. Showing fallback calculations—"
            "ensure `measures.py` from `main` is in the project root to use the official team metrics."
        )

    clean_df, rejects_df, dup_df = load_warehouse_data(DB_PATH, WAREHOUSE_DIR)
    targets_df = load_csv_if_exists(TARGETS_PATH)
    run_log_df = load_csv_if_exists(RUN_LOG_PATH)
    rejects_summary_df = load_csv_if_exists(REJECTS_SUMMARY_PATH)

    if clean_df.empty:
        st.error(
            f"No `clean_dockets` data found at `{DB_PATH}` or `{WAREHOUSE_DIR / 'clean_dockets.parquet'}`. "
            "Run `python load_month.py --all` locally or upload `data/warehouse/*.parquet`."
        )
        st.stop()

    # -----------------------------------------------------------------------
    # Sidebar Filters
    # -----------------------------------------------------------------------
    st.sidebar.header("Dashboard Filters")
    include_unallocated = st.sidebar.checkbox("Include 'Unallocated' subdivision", value=False)
    batch_mode = st.sidebar.radio(
        "Batch-closed dockets (CL-001: 08:00 / 16:00 / 00:00)",
        options=["Compare Both", "Include Batch-Closed", "Exclude Batch-Closed"],
        index=0,
    )

    subdivisions = sorted(clean_df["subdivision_clean"].dropna().unique().tolist())
    selected_subdivs = st.sidebar.multiselect("Subdivisions", subdivisions, default=subdivisions)

    natures = sorted(clean_df["nature_clean"].dropna().unique().tolist())
    selected_natures = st.sidebar.multiselect("Complaint Nature", natures, default=natures)

    filtered = clean_df.copy()
    if selected_subdivs:
        filtered = filtered[filtered["subdivision_clean"].isin(selected_subdivs)]
    if selected_natures:
        filtered = filtered[filtered["nature_clean"].isin(selected_natures)]

    filtered = apply_subdivision_and_sla_rules(filtered, include_unallocated)
    area_by_subdivision = build_area_mapping(filtered)

    has_batch_col = "is_batch_closed" in filtered.columns
    if batch_mode == "Exclude Batch-Closed" and has_batch_col:
        filtered_active = filtered[~filtered["is_batch_closed"].fillna(False)]
    else:
        filtered_active = filtered

    # -----------------------------------------------------------------------
    # Tabs
    # -----------------------------------------------------------------------
    tab_sla, tab_trends, tab_feeders, tab_audit = st.tabs(
        [
            "Urban vs. Rural SLA",
            "Monthly Trends",
            "Top Failing Feeders & Subdivisions",
            "Data Quality & Audit",
        ]
    )

    with tab_sla:
        kpis = compute_kpis(filtered_active, targets_df, area_by_subdivision)
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Total Dockets", f"{kpis['volume']:,}")
        c2.metric("Median Time to Close", f"{kpis['median_hrs']:.2f} hrs" if kpis["median_hrs"] is not None else "N/A")
        c3.metric("P90 Time to Close", f"{kpis['p90_hrs']:.2f} hrs" if kpis["p90_hrs"] is not None else "N/A")
        c4.metric("Open Backlog", f"{kpis['open_backlog']:,}")
        c5.metric("Within Allowed SLA", f"{kpis['sla_pct']:.1f}%" if kpis["sla_pct"] is not None else "Pending Targets")

        if batch_mode == "Compare Both" and has_batch_col:
            st.subheader("CL-001 Sensitivity: Including vs. Excluding Batch-Closed Dockets")
            incl_kpis = compute_kpis(filtered, targets_df, area_by_subdivision)
            excl_kpis = compute_kpis(
                filtered[~filtered["is_batch_closed"].fillna(False)],
                targets_df,
                area_by_subdivision,
            )
            comp_df = pd.DataFrame(
                [
                    {"Cohort": "Including Batch-Closed", **incl_kpis},
                    {"Cohort": "Excluding Batch-Closed", **excl_kpis},
                ]
            )
            st.dataframe(comp_df, use_container_width=True)

        if "area_type" in filtered_active.columns:
            st.subheader("Performance by Area Classification")
            area_rows = [
                {"Area Type": area, **compute_kpis(grp, targets_df, area_by_subdivision)}
                for area, grp in filtered_active.groupby("area_type", dropna=False)
            ]
            st.dataframe(pd.DataFrame(area_rows), use_container_width=True)

    with tab_trends:
        if "logged_ts" in filtered_active.columns:
            trend_df = filtered_active.dropna(subset=["logged_ts"]).copy()
            trend_df["month"] = trend_df["logged_ts"].dt.to_period("M").astype(str)
            monthly = (
                trend_df.groupby("month", as_index=False)
                .agg(dockets=("DOCKET_NO", "count"))
                .sort_values("month")
            )
            st.subheader("Monthly Complaint Volume")
            st.line_chart(monthly.set_index("month")["dockets"])
            st.dataframe(monthly, use_container_width=True)

    with tab_feeders:
        col_left, col_right = st.columns(2)
        with col_left:
            st.subheader("Dockets by Subdivision")
            sub_counts = (
                filtered_active.groupby("subdivision_clean", as_index=False)["DOCKET_NO"]
                .count()
                .rename(columns={"DOCKET_NO": "dockets"})
                .sort_values("dockets", ascending=False)
            )
            st.bar_chart(sub_counts.set_index("subdivision_clean")["dockets"])

        with col_right:
            st.subheader("Top Failing Feeders")
            feeder_col = next((c for c in ("FEEDER", "feeder_clean", "feeder") if c in filtered_active.columns), None)
            if feeder_col:
                feeder_counts = (
                    filtered_active[filtered_active[feeder_col].notna() & (filtered_active[feeder_col] != "")]
                    .groupby([feeder_col, "subdivision_clean"], as_index=False)["DOCKET_NO"]
                    .count()
                    .rename(columns={"DOCKET_NO": "dockets"})
                    .sort_values("dockets", ascending=False)
                    .head(15)
                )
                st.dataframe(feeder_counts, use_container_width=True)
            else:
                st.info("No feeder column found in `clean_dockets`.")

    with tab_audit:
        a1, a2, a3 = st.columns(3)
        a1.metric("Clean Dockets", f"{len(clean_df):,}")
        a2.metric("Rejects Rows", f"{len(rejects_df):,}")
        a3.metric("Duplicate Audit Rows", f"{len(dup_df):,}")

        if not run_log_df.empty:
            st.subheader("Ingestion Run Log (`run_log.csv`)")
            st.dataframe(run_log_df, use_container_width=True)
        if not rejects_summary_df.empty:
            st.subheader("Rejects Summary (`rejects_summary.csv`)")
            st.dataframe(rejects_summary_df, use_container_width=True)


if __name__ == "__main__":
    main()
