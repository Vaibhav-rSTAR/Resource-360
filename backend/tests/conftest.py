import os, sys
from datetime import date
from pathlib import Path
import pytest
os.environ.setdefault('DATABASE_URL','sqlite:////tmp/resource360-test.db')
os.environ.setdefault('JWT_SECRET','test-only-secret-change-me')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TEST_TODAY = date(2026, 11, 25)  # Wednesday; current week starts Monday 2026-11-23

@pytest.fixture(autouse=True)
def pinned_today(monkeypatch):
    """Pin 'today' so past-week locking is deterministic regardless of when the suite runs."""
    from app.services import allocation_rules
    monkeypatch.setattr(allocation_rules, 'today', lambda: TEST_TODAY)
