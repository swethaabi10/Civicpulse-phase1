"""CivicPulse Phase 1 business measures.

Input: validated docket records from clean_dockets.
Durations are measured in hours. Compliance is returned as a percentage
from 0 to 100.
"""

from typing import Mapping

import pandas as pd


def _require_columns(data: pd.DataFrame, columns: list[str]) -> None:
    """Ensure the input contains the fields required by a measure."""
    missing = [column for column in columns if column not in data.columns]
    if missing:
        raise ValueError(f"Missing required columns: {missing}")


def _closed_records(data: pd.DataFrame) -> pd.DataFrame:
    """Return valid closed dockets with usable opening and closing timestamps."""
    _require_columns(data, ["STATUS", "logged_ts", "closed_ts"])

    records = data.copy()
    records["_status"] = records["STATUS"].astype("string").str.strip().str.upper()
    records["_logged"] = pd.to_datetime(records["logged_ts"], errors="coerce", utc=True)
    records["_closed"] = pd.to_datetime(records["closed_ts"], errors="coerce", utc=True)

    valid = (
        records["_status"].eq("CLOSED")
        & records["_logged"].notna()
        & records["_closed"].notna()
        & (records["_closed"] >= records["_logged"])
    )

    return records.loc[valid].copy()


def calculate_volume(data: pd.DataFrame) -> int:
    """Count unique, non-blank dockets in the supplied reporting-period dataset."""
    _require_columns(data, ["DOCKET_NO"])
    docket_numbers = (
        data["DOCKET_NO"]
        .astype("string")
        .str.strip()
        .dropna()
    )
    docket_numbers = docket_numbers[docket_numbers.ne("")]
    return int(docket_numbers.nunique())


def calculate_median_time_to_close(data: pd.DataFrame) -> float | None:
    """Return the median valid closure duration in hours.

    Only closed dockets with valid timestamps are included.
    """
    records = _closed_records(data)

    if records.empty:
        return None

    durations = (
        records["_closed"] - records["_logged"]
    ).dt.total_seconds() / 3600

    return float(durations.median())


def calculate_p90_time_to_close(data: pd.DataFrame) -> float | None:
    """Return the 90th-percentile valid closure duration in hours.

    Only closed dockets with valid timestamps are included.
    """
    records = _closed_records(data)

    if records.empty:
        return None

    durations = (
        records["_closed"] - records["_logged"]
    ).dt.total_seconds() / 3600

    return float(durations.quantile(0.90))


def calculate_open_backlog(
    data: pd.DataFrame,
    as_of: str | pd.Timestamp | None = None,
) -> int:
    """Count dockets still open at the reporting date.

    Without as_of, counts currently open/in-progress records with no
    closure timestamp. With as_of, counts records logged by that date
    and not yet closed at that date.
    """
    _require_columns(data, ["logged_ts", "closed_ts"])

    logged = pd.to_datetime(data["logged_ts"], errors="coerce", utc=True)
    closed = pd.to_datetime(data["closed_ts"], errors="coerce", utc=True)

    if as_of is None:
        _require_columns(data, ["STATUS"])
        status = data["STATUS"].astype("string").str.strip().str.upper()

        is_open = status.isin(["OPEN", "IN PROGRESS"]) & closed.isna()
        return int(is_open.sum())

    reporting_date = pd.to_datetime(as_of, errors="raise", utc=True)

    was_logged = logged.notna() & (logged <= reporting_date)
    not_yet_closed = closed.isna() | (closed > reporting_date)

    return int((was_logged & not_yet_closed).sum())


def calculate_share_closed_within_allowed_time(
    data: pd.DataFrame,
    targets: pd.DataFrame,
    area_by_subdivision: Mapping[str, str],
) -> float | None:
    """Return the percentage of eligible closed dockets within their SLA.

    targets must contain NATURE, URBAN_HRS and RURAL_HRS.
    area_by_subdivision must map each subdivision to 'urban' or 'rural'.

    The function raises an error when a subdivision or category cannot
    be matched. It does not silently guess or discard unmapped records.
    """
    _require_columns(
        data,
        ["STATUS", "logged_ts", "closed_ts", "nature_clean", "subdivision_clean"],
    )
    _require_columns(targets, ["NATURE", "URBAN_HRS", "RURAL_HRS"])

    records = _closed_records(data)

    if records.empty:
        return None

    records["_category"] = (
        records["nature_clean"].astype("string").str.strip().str.upper()
    )
    records["_subdivision"] = (
        records["subdivision_clean"].astype("string").str.strip().str.upper()
    )

    area_lookup = {
        str(subdivision).strip().upper(): str(area).strip().lower()
        for subdivision, area in area_by_subdivision.items()
    }

    records["_area"] = records["_subdivision"].map(area_lookup)

    missing_area_mask = (
        records["_area"].isna()
        | records["_subdivision"].isna()
        | records["_subdivision"].eq("")
    )
    missing_areas = sorted(
        records.loc[missing_area_mask, "_subdivision"]
        .fillna("<blank>")
        .unique()
    )
    if missing_areas:
        raise ValueError(
            f"Missing urban/rural mapping for subdivisions: {missing_areas}"
        )

    invalid_areas = sorted(set(records["_area"]) - {"urban", "rural"})
    if invalid_areas:
        raise ValueError(f"Invalid area classifications: {invalid_areas}")

    target_table = targets.copy()
    target_table["_category"] = (
        target_table["NATURE"].astype("string").str.strip().str.upper()
    )

    blank_target_categories = (
        target_table["_category"].isna()
        | target_table["_category"].eq("")
    )
    if blank_target_categories.any():
        raise ValueError("SLA target table contains a blank complaint category.")

    duplicate_categories = sorted(
        target_table.loc[
            target_table["_category"].duplicated(keep=False),
            "_category",
        ].dropna().unique()
    )
    if duplicate_categories:
        raise ValueError(
            f"Duplicate SLA categories: {duplicate_categories}"
        )

    target_columns = ["URBAN_HRS", "RURAL_HRS"]
    numeric_targets = target_table[target_columns].apply(
        pd.to_numeric, errors="coerce"
    )

    valid_targets = (
        numeric_targets.gt(0)
        & numeric_targets.lt(float("inf"))
    )

    if not valid_targets.all().all():
        raise ValueError(
            "SLA targets must be positive, finite numeric hour values."
        )

    target_table[target_columns] = numeric_targets
    target_table = target_table.set_index("_category")
    records["_target_hours"] = records.apply(
        lambda row: target_table.loc[
            row["_category"],
            "URBAN_HRS" if row["_area"] == "urban" else "RURAL_HRS",
        ] if row["_category"] in target_table.index else pd.NA,
        axis=1,
    )

    missing_category_mask = (
        records["_target_hours"].isna()
        | records["_category"].isna()
        | records["_category"].eq("")
    )
    missing_categories = sorted(
        records.loc[missing_category_mask, "_category"]
        .fillna("<blank>")
        .unique()
    )
    if missing_categories:
        raise ValueError(f"Missing SLA targets for categories: {missing_categories}")

    durations = (
        records["_closed"] - records["_logged"]
    ).dt.total_seconds() / 3600

    within_target = durations <= pd.to_numeric(
        records["_target_hours"], errors="raise"
    )

    return float(within_target.mean() * 100)
