"""Allocation Planner validation rules (single source of truth for every allocation write).

Agreed defaults (2026-11-25):
- Weeks before the current week are locked; a Resource Manager may override (audit-logged). Delivery Managers cannot.
- BLOCK: hours > 0 outside the planning horizon (app/services/planning_horizon.py); hours < 0, > 80, not in 0.5-hour steps, non-Monday week; hours > 0 in a week that ends before the project
  start or starts after the project end; hours > 0 on a closed project. Reducing to 0 is always allowed (subject to the
  past-week lock) so bad historical data can be cleaned up.
- WARN (save still succeeds): person's total for the week above capacity; planned hours differ from the contractual
  commitment in effect for that week.
"""
from datetime import date, timedelta

MAX_WEEK_HOURS = 80
CLOSED_PROJECT_STATUSES = {"closed", "completed", "cancelled"}


def today() -> date:  # indirection so tests can pin "today"
    return date.today()


def week_start_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def current_week() -> date:
    return week_start_of(today())


def is_project_closed(project) -> bool:
    return (project.status or "").strip().lower() in CLOSED_PROJECT_STATUSES


INACTIVE_PROJECT_STATUSES = CLOSED_PROJECT_STATUSES | {"inactive"}


def project_assignment_error(project, client=None) -> str | None:
    """PRD (Excel Capability) 8.1: a resource cannot be assigned to an invalid or inactive project,
    nor to any project of a closed client (Client closure rule 11)."""
    if (project.status or "").strip().lower() in INACTIVE_PROJECT_STATUSES:
        return f"Project is {project.status}; resources cannot be assigned to an inactive project"
    if client is not None and (client.status or "Active") == "Closed":
        return f"Client {client.name} is Closed; resources cannot be assigned to its projects"
    return None


def active_on(assignment, d: date) -> bool:
    """Assigned on date d: Active, or Released with a release date still in the future (release scheduled)."""
    status = getattr(assignment, "lifecycle_status", None) or "Active"
    if status == "Active":
        return True
    return status == "Released" and assignment.release_date is not None and assignment.release_date > d


def ranges_overlap(s1, e1, s2, e2) -> bool:
    """Inclusive date ranges; None means open-ended."""
    return (s1 is None or e2 is None or s1 <= e2) and (s2 is None or e1 is None or s2 <= e1)


RELEASE_REASONS = ("Project completed", "Planned roll-off", "Reassigned to another project", "Client request",
                   "Resignation / exit", "Performance", "Assignment cancelled", "Other")


def cell_errors(project, week: date, hours: float, *, allow_past: bool, assignment=None) -> list[str]:
    errors = []
    if assignment is not None and hours > 0:
        status = getattr(assignment, "lifecycle_status", None) or "Active"
        if status == "Released" and assignment.release_date is not None:
            if week >= assignment.release_date:   # weeks before a (scheduled) release date stay editable
                errors.append(f"Assignment is released from {assignment.release_date.isoformat()}; released weeks cannot be planned")
        elif status != "Active":
            errors.append(f"Assignment is {status}; hours can no longer be planned")
        if getattr(assignment, "start_date", None) and week + timedelta(days=6) < assignment.start_date:
            errors.append(f"Week is before the assignment start ({assignment.start_date.isoformat()})")
        if getattr(assignment, "end_date", None) and week > assignment.end_date:
            errors.append(f"Week is after the assignment end ({assignment.end_date.isoformat()})")
    if week.weekday() != 0:
        errors.append("Week must start on a Monday")
    if hours < 0 or hours > MAX_WEEK_HOURS:
        errors.append(f"Hours must be between 0 and {MAX_WEEK_HOURS}")
    elif abs(hours * 2 - round(hours * 2)) > 1e-9:
        errors.append("Hours must be in 0.5-hour steps")
    if week < current_week() and not allow_past:
        errors.append("Past weeks are locked")
    if hours > 0:
        from app.services import planning_horizon  # local import: planning_horizon builds on this module
        horizon_error = planning_horizon.out_of_range_error(week)
        if horizon_error:
            errors.append(horizon_error)
        if is_project_closed(project):
            errors.append(f"Project is {project.status}; no new hours can be planned")
        if project.start_date and week + timedelta(days=6) < project.start_date:
            errors.append(f"Week is before the project start ({project.start_date.isoformat()})")
        if project.end_date and week > project.end_date:
            errors.append(f"Week is after the project end ({project.end_date.isoformat()})")
    return errors


def assignment_date_errors(project, start: date | None, end: date | None) -> list[str]:
    errors = []
    if start and end and end < start:
        errors.append("Assignment end date must be on or after the start date")
    if start and project.start_date and start < project.start_date:
        errors.append(f"Assignment cannot start before the project start ({project.start_date.isoformat()})")
    if end and project.end_date and end > project.end_date:
        errors.append(f"Assignment cannot end after the project end ({project.end_date.isoformat()})")
    if start and project.end_date and start > project.end_date:
        errors.append(f"Assignment cannot start after the project end ({project.end_date.isoformat()})")
    return errors


def commitment_for_week(commitments, week: date):
    """Commitment in effect for a week: a dated one covering the week wins over an undated one."""
    undated = None
    for c in commitments:
        if c.effective_from is None and c.effective_to is None:
            undated = undated or c
            continue
        frm = c.effective_from or date.min
        to = c.effective_to or date.max
        if frm <= week + timedelta(days=6) and week <= to:
            return c
    return undated


def cell_warnings(week: date, hours: float, person_week_total: float, capacity: float, commitment) -> list[str]:
    warnings = []
    if person_week_total > capacity:
        warnings.append(f"Week of {week.isoformat()}: person is planned {person_week_total:g}h across all projects "
                        f"(over {capacity:g}h capacity by {person_week_total - capacity:g}h)")
    if hours > 0 and commitment is not None and commitment.commitment_pct is not None:
        expected = round(commitment.commitment_pct / 100 * capacity, 2)
        if abs(hours - expected) > 1e-9:
            warnings.append(f"Week of {week.isoformat()}: {hours:g}h planned differs from the "
                            f"{commitment.commitment_pct:g}% contractual commitment ({expected:g}h)")
    return warnings
