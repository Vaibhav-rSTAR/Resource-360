from datetime import date, datetime, timezone
from sqlalchemy import String, Integer, Float, Boolean, Date, DateTime, ForeignKey, UniqueConstraint, Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db import Base

class Role(Base):
    __tablename__ = "roles"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    view_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))  # see security.is_view_only
    role: Mapped[Role] = relationship()

class Client(Base):
    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    source_name: Mapped[str | None] = mapped_column(String(200))
    # Client master data / lifecycle (Close is a status change; records are never deleted).
    code: Mapped[str | None] = mapped_column(String(40))
    description: Mapped[str | None] = mapped_column(Text)
    client_partner_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    account_manager_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="Active", server_default="Active", index=True)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    comments: Mapped[str | None] = mapped_column(Text)
    closed_date: Mapped[date | None] = mapped_column(Date)
    close_reason: Mapped[str | None] = mapped_column(String(120))
    closed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (Index("uq_clients_code", "code", unique=True),)

class Program(Base):
    __tablename__ = "programs"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))

class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(250), index=True)
    source_name: Mapped[str | None] = mapped_column(String(250))
    status: Mapped[str | None] = mapped_column(String(40))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    # Project master data / lifecycle (Close is a status change; records are never deleted).
    code: Mapped[str | None] = mapped_column(String(40))
    description: Mapped[str | None] = mapped_column(Text)
    project_manager_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    delivery_manager_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    project_type: Mapped[str | None] = mapped_column(String(60))
    billable_classification: Mapped[str | None] = mapped_column(String(30))
    sow_start_date: Mapped[date | None] = mapped_column(Date)
    sow_end_date: Mapped[date | None] = mapped_column(Date)
    comments: Mapped[str | None] = mapped_column(Text)
    closed_date: Mapped[date | None] = mapped_column(Date)
    close_reason: Mapped[str | None] = mapped_column(String(120))
    closed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (Index("uq_projects_code", "code", unique=True),)

class Resource(Base):
    __tablename__ = "resources"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_name: Mapped[str] = mapped_column(String(200), index=True)
    normalized_name: Mapped[str] = mapped_column(String(200), index=True)
    employee_id: Mapped[str | None] = mapped_column(String(80), unique=True, nullable=True)
    primary_role: Mapped[str | None] = mapped_column(String(150))   # role from imported assignment (NOT the designation)
    # Kept in sync with employment_status (True for Active / On Notice) - existing checks rely on it.
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    weekly_capacity_hours: Mapped[float] = mapped_column(Float, default=40)
    # ---- Resource Master profile ----
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(255))
    contact_number: Mapped[str | None] = mapped_column(String(40))
    date_of_joining: Mapped[date | None] = mapped_column(Date)
    date_of_exit: Mapped[date | None] = mapped_column(Date)
    location: Mapped[str | None] = mapped_column(String(120), index=True)
    department: Mapped[str | None] = mapped_column(String(120), index=True)
    business_unit: Mapped[str | None] = mapped_column(String(120))
    employment_type: Mapped[str | None] = mapped_column(String(40))
    employment_status: Mapped[str] = mapped_column(String(20), default="Active", server_default="Active", index=True)
    status_reason: Mapped[str | None] = mapped_column(String(200))
    status_effective_date: Mapped[date | None] = mapped_column(Date)
    designation_id: Mapped[int | None] = mapped_column(ForeignKey("designations.id"), nullable=True, index=True)
    job_family: Mapped[str | None] = mapped_column(String(60))
    employee_category: Mapped[str | None] = mapped_column(String(60))
    total_experience_years: Mapped[float | None] = mapped_column(Float)
    relevant_experience_years: Mapped[float | None] = mapped_column(Float)
    certifications: Mapped[str | None] = mapped_column(Text)
    education: Mapped[str | None] = mapped_column(Text)
    reporting_manager_id: Mapped[int | None] = mapped_column(ForeignKey("resources.id"), nullable=True)
    delivery_manager_id: Mapped[int | None] = mapped_column(ForeignKey("resources.id"), nullable=True)
    resource_manager_id: Mapped[int | None] = mapped_column(ForeignKey("resources.id"), nullable=True)
    comments: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (Index("uq_resources_email", "email", unique=True),)

class Designation(Base):
    __tablename__ = "designations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    job_family: Mapped[str | None] = mapped_column(String(60))
    level: Mapped[str | None] = mapped_column(String(40))
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

class ResourceDesignationHistory(Base):
    """Effective-dated designation changes (promotions / moves). Profile data, not a business transaction."""
    __tablename__ = "resource_designation_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    resource_id: Mapped[int] = mapped_column(ForeignKey("resources.id"), index=True)
    designation_id: Mapped[int] = mapped_column(ForeignKey("designations.id"))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    changed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

class Skill(Base):
    __tablename__ = "skills"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    category: Mapped[str | None] = mapped_column(String(30))        # Technical / Functional / Domain
    description: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")

class ResourceSkill(Base):
    __tablename__ = "resource_skills"
    resource_id: Mapped[int] = mapped_column(ForeignKey("resources.id", ondelete="CASCADE"), primary_key=True)
    skill_id: Mapped[int] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True)
    proficiency: Mapped[str | None] = mapped_column(String(30))
    years_experience: Mapped[float | None] = mapped_column(Float)
    last_used: Mapped[date | None] = mapped_column(Date)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    certification: Mapped[str | None] = mapped_column(String(200))

ASSIGNMENT_LIFECYCLE = ("Active", "Released", "Cancelled")

class ResourceProjectAssignment(Base):
    __tablename__ = "resource_project_assignments"
    id: Mapped[int] = mapped_column(primary_key=True)
    resource_id: Mapped[int] = mapped_column(ForeignKey("resources.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    role_name: Mapped[str | None] = mapped_column(String(150))
    billable_classification: Mapped[str | None] = mapped_column(String(30))
    # Source status text from the Excel row (describes project/assignment context; not the lifecycle).
    assignment_status: Mapped[str | None] = mapped_column(String(40))
    source_row: Mapped[int | None] = mapped_column(Integer)
    # Assignment lifecycle (logical deletion: records are never physically deleted).
    lifecycle_status: Mapped[str] = mapped_column(String(20), default="Active", server_default="Active", index=True)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    comments: Mapped[str | None] = mapped_column(Text)
    release_date: Mapped[date | None] = mapped_column(Date)
    release_reason: Mapped[str | None] = mapped_column(String(120))
    released_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    # Optimistic concurrency for assignment-level edits; weekly cells use per-cell expected values.
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    __table_args__ = (
        # Duplicate rule: one ACTIVE assignment per resource + project + role (released ones may be re-assigned).
        Index("uq_active_assignment_resource_project_role", "resource_id", "project_id", "role_name", unique=True,
              postgresql_where=text("lifecycle_status = 'Active'"), sqlite_where=text("lifecycle_status = 'Active'")),
    )

class ContractualAllocationCommitment(Base):
    __tablename__ = "contractual_allocation_commitments"
    id: Mapped[int] = mapped_column(primary_key=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("resource_project_assignments.id", ondelete="CASCADE"), index=True)
    commitment_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    source_value: Mapped[str | None] = mapped_column(String(100))

class WeeklyPlannedAllocation(Base):
    __tablename__ = "weekly_planned_allocations"
    id: Mapped[int] = mapped_column(primary_key=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("resource_project_assignments.id", ondelete="CASCADE"), index=True)
    week_start: Mapped[date] = mapped_column(Date, index=True)
    hours: Mapped[float] = mapped_column(Float, default=0)
    __table_args__ = (UniqueConstraint("assignment_id", "week_start", name="uq_plan_assignment_week"), Index("ix_plan_week_assignment", "week_start", "assignment_id"))

class WeeklyActualHours(Base):
    __tablename__ = "weekly_actual_hours"
    id: Mapped[int] = mapped_column(primary_key=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("resource_project_assignments.id", ondelete="CASCADE"), index=True)
    week_start: Mapped[date] = mapped_column(Date, index=True)
    hours: Mapped[float] = mapped_column(Float)
    billable_classification: Mapped[str | None] = mapped_column(String(30))
    import_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    __table_args__ = (UniqueConstraint("assignment_id", "week_start", name="uq_actual_assignment_week"),)

class WorkingCalendar(Base):
    __tablename__ = "working_calendars"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    weekly_hours: Mapped[float] = mapped_column(Float, default=40)

class ResourceDemand(Base):
    __tablename__ = "resource_demands"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    role_name: Mapped[str] = mapped_column(String(150))
    quantity: Mapped[float] = mapped_column(Float, default=1)
    hours_per_week: Mapped[float] = mapped_column(Float, default=40)
    needed_from: Mapped[date] = mapped_column(Date)
    needed_to: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(30), default="Open")

class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(20), default="info")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    read_at: Mapped[datetime | None] = mapped_column(DateTime)

class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    entity_type: Mapped[str] = mapped_column(String(80))
    entity_id: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(40))
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    effective_date: Mapped[date | None] = mapped_column(Date)
    reason: Mapped[str | None] = mapped_column(Text)

Index("ix_audit_entity", AuditLog.entity_type, AuditLog.entity_id)

class ImportHistory(Base):
    __tablename__ = "import_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255))
    import_type: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(30))
    summary_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

class UserPortfolioAccess(Base):
    __tablename__ = "user_portfolio_access"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    __table_args__ = (UniqueConstraint("user_id", "client_id", "project_id", name="uq_user_portfolio_scope"),)
