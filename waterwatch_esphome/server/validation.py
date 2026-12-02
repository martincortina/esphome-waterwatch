from datetime import datetime
from decimal import Decimal

from server.models import MeterConfig, micro_m3
from server.ocr import Recognition


def timestamp_problem(cfg, captured_at, now, previous):
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        return "timestamp_timezone_required"
    age = (now - captured_at).total_seconds()
    if age < -60:
        return "future_timestamp"
    if age > cfg.max_upload_age_seconds:
        return "stale_capture"
    if previous and captured_at <= datetime.fromisoformat(previous["captured_at"]):
        return "out_of_order"
    return None


def max_increase_micro(cfg, elapsed_seconds, tolerance=None):
    """Use the same units and hard flow bound for search and final validation."""
    if tolerance is None:
        tolerance = cfg.tolerance_m3
    return int(Decimal(str(cfg.max_rate_lph)) * Decimal(str(elapsed_seconds)) / Decimal("3.6")
               + Decimal(str(tolerance)) * 1_000_000)


def validate(candidate: Recognition, cfg: MeterConfig, captured_at, now, previous, *, confirmed=False):
    issue = timestamp_problem(cfg, captured_at, now, previous)
    if issue:
        return None, issue, None
    if candidate.reason != "candidate" or candidate.raw_value is None:
        return None, candidate.reason, None
    if candidate.confidence < cfg.min_confidence:
        return None, "low_confidence", None
    try:
        value = micro_m3(candidate.raw_value)
    except ValueError:
        return None, "invalid_numeric_reading", None
    # First value always needs an explicit human baseline to avoid poisoning statistics.
    if previous is None:
        return None, "baseline_required", None
    delta_micro = value - previous["value_micro"]
    if delta_micro < 0:
        return None, "decrease_requires_manual_event", None
    seconds = (captured_at - datetime.fromisoformat(previous["captured_at"])).total_seconds()
    if delta_micro > max_increase_micro(cfg, seconds):
        return None, "implausible_increase", None
    if delta_micro > Decimal(str(cfg.max_step_m3)) * 1_000_000 and not confirmed:
        return None, "large_step_needs_confirmation", None
    # This is average flow over the interval, never instantaneous flow.
    rate = round(delta_micro * 3.6 / seconds, 3) if seconds <= cfg.max_rate_gap_seconds else None
    if previous["source"] in ("replacement", "reset", "rollover"):
        rate = None  # avoid deriving flow across a meter lifecycle boundary
    return value, "accepted", rate
