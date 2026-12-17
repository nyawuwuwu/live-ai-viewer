"""Portable fictional/replayed epoch range for data that may reach UTC audits."""

# 9999-12-31 23:59:59 UTC, the final whole second represented by Python's date range.
MAX_UTC_EPOCH_SECONDS = 253_402_300_799
UTC_TIMESTAMP_ERROR = f"timestamp must be within 0..{MAX_UTC_EPOCH_SECONDS} UNIX seconds (UTC)"


def checked_utc_timestamp(timestamp: float) -> float:
    if type(timestamp) not in (int, float) or not 0 <= timestamp <= MAX_UTC_EPOCH_SECONDS:
        raise ValueError(UTC_TIMESTAMP_ERROR)
    return timestamp
