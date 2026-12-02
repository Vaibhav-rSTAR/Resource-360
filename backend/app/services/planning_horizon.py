"""Planning horizon: the one place that decides which weekly periods exist (single source of truth).

Weekly periods are generated, not stored: each period is 7 calendar days and starts on the existing
Monday anchor (allocation_rules.week_start_of). The first period is the week containing the configured
start date; the last period is the week that contains the configured end date, so that date is always
covered even when its 7-day period runs past it. Allocation rows are only ever keyed by these week starts.

Configured in app/core/config.py (PLANNING_HORIZON_START / PLANNING_HORIZON_END env vars).
"""
from datetime import date, timedelta
from app.core.config import settings
from app.services import allocation_rules as rules

INTERVAL_DAYS = 7  # weekly buckets; the Monday anchor in allocation_rules depends on this


def start_date() -> date:
    return settings.planning_horizon_start


def end_date() -> date:
    return settings.planning_horizon_end


def first_week() -> date:
    return rules.week_start_of(start_date())


def last_week() -> date:
    return rules.week_start_of(end_date())


def week_count() -> int:
    return (last_week() - first_week()).days // INTERVAL_DAYS + 1


def weeks() -> list[date]:
    f = first_week()
    return [f + timedelta(days=INTERVAL_DAYS * i) for i in range(week_count())]


def contains(week: date) -> bool:
    return first_week() <= week <= last_week()


def clamp_week(week: date) -> date:
    return min(max(rules.week_start_of(week), first_week()), last_week())


def window(start: date, n: int) -> list[date]:
    """n consecutive weeks from start's week, shifted (not truncated) to stay inside the horizon."""
    n = max(1, min(n, week_count()))
    first = clamp_week(start)
    latest_first = last_week() - timedelta(days=INTERVAL_DAYS * (n - 1))
    first = max(first_week(), min(first, latest_first))
    return [first + timedelta(days=INTERVAL_DAYS * i) for i in range(n)]


def out_of_range_error(week: date) -> str | None:
    if week < first_week():
        return f"Week is before the planning horizon (starts {first_week().isoformat()})"
    if week > last_week():
        return f"Week is beyond the planning horizon (ends {end_date().isoformat()})"
    return None


def describe() -> dict:
    return {"start_date": start_date(), "end_date": end_date(), "first_week": first_week(), "last_week": last_week(),
            "last_week_end": last_week() + timedelta(days=INTERVAL_DAYS - 1),
            "interval_days": INTERVAL_DAYS, "week_count": week_count()}
