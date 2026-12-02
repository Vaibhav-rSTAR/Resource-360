from dataclasses import dataclass

@dataclass(frozen=True)
class WeeklyCapacity:
    planned_hours: float
    planned_pct: float
    actual_hours: float
    actual_pct: float
    available_hours: float
    over_allocation_hours: float
    billable_planned_hours: float
    non_billable_planned_hours: float
    billable_actual_hours: float
    non_billable_actual_hours: float
    planned_actual_variance_hours: float

def calculate_weekly_capacity(planned: list[tuple[float, str | None]], actual: list[tuple[float, str | None]], capacity: float = 40) -> WeeklyCapacity:
    if capacity <= 0:
        raise ValueError("Weekly capacity must be greater than zero")
    ph = sum(float(h or 0) for h, _ in planned)
    ah = sum(float(h or 0) for h, _ in actual)
    bp = sum(float(h or 0) for h, c in planned if (c or '').lower() == 'billable')
    np = sum(float(h or 0) for h, c in planned if (c or '').lower() == 'non-billable')
    ba = sum(float(h or 0) for h, c in actual if (c or '').lower() == 'billable')
    na = sum(float(h or 0) for h, c in actual if (c or '').lower() == 'non-billable')
    return WeeklyCapacity(ph, ph / capacity * 100, ah, ah / capacity * 100,
        max(capacity - ph, 0), max(ph - capacity, 0), bp, np, ba, na, ph - ah)
