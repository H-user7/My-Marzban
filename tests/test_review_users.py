"""Run with: python -m unittest discover -s tests -p test_review_users.py -v

Load the real review job against an in-memory SQLite users table, without app startup, Xray or scheduler threads.
"""

from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import BigInteger, Column, Enum as SAEnum, Integer, String, create_engine
from sqlalchemy.orm import Session, declarative_base

ROOT = Path(__file__).resolve().parents[1]
Base = declarative_base()
GB = 1024 ** 3
DAY = 86400


class UserStatus(str, Enum):
    active = "active"
    disabled = "disabled"
    limited = "limited"
    expired = "expired"
    on_hold = "on_hold"


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(34))
    status = Column(SAEnum(UserStatus), nullable=False)
    used_traffic = Column(BigInteger, default=0)
    data_limit = Column(BigInteger, nullable=True)
    expire = Column(Integer, nullable=True)
    next_plan = None
    admin = None


class ReviewUsersTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.now_ts = datetime.utcnow().timestamp()
        now = self.now_ts
        rows = {
            "plain": dict(used_traffic=1 * GB, data_limit=10 * GB, expire=int(now + 30 * DAY)),
            "unlimited": dict(used_traffic=500 * GB, data_limit=None, expire=None),
            "zero_limit": dict(used_traffic=500 * GB, data_limit=0, expire=0),
            "limited": dict(used_traffic=10 * GB, data_limit=10 * GB, expire=None),
            "expired": dict(used_traffic=0, data_limit=None, expire=int(now - 1)),
            "near_limit": dict(used_traffic=9 * GB, data_limit=10 * GB, expire=None),
            "expiring_soon": dict(used_traffic=0, data_limit=None, expire=int(now + 2 * DAY)),
            "disabled_expired": dict(used_traffic=0, data_limit=None, expire=int(now - 1), status=UserStatus.disabled),
        }
        with Session(self.engine) as db:
            db.add_all(User(username=name, status=r.pop("status", UserStatus.active), **r) for name, r in rows.items())
            db.commit()

    def load(self, webhook):
        self.xray = Mock()
        self.update_user_status = Mock()
        self.reminders = Mock()

        @contextmanager
        def get_db():
            with Session(self.engine) as db:
                yield db

        modules = {
            "app": SimpleNamespace(logger=Mock(), scheduler=Mock(), xray=self.xray),
            "app.db": SimpleNamespace(
                GetDB=get_db, User=User, get_notification_reminder=Mock(), get_users=Mock(return_value=[]),
                start_user_expire=Mock(), update_user_status=self.update_user_status, reset_user_by_next=Mock(),
            ),
            "app.db.crud": SimpleNamespace(get_user_queryset=lambda db: db.query(User)),
            "app.models.user": SimpleNamespace(ReminderType=Mock(), UserResponse=Mock(), UserStatus=UserStatus),
            "app.utils": SimpleNamespace(report=Mock()),
            "app.utils.helpers": SimpleNamespace(calculate_expiration_days=Mock(), calculate_usage_percent=Mock()),
            "config": SimpleNamespace(
                JOB_REVIEW_USERS_INTERVAL=30, NOTIFY_DAYS_LEFT=[3], NOTIFY_REACHED_USAGE_PERCENT=[80],
                WEBHOOK_ADDRESS=["https://receiver.invalid/webhook"] if webhook else [],
            ),
        }
        with patch.dict(sys.modules, modules):
            job = runpy.run_path(str(ROOT / "app/jobs/review_users.py"))
        job["review"].__globals__["add_notification_reminders"] = self.reminders
        return job

    def selected(self, job):
        with Session(self.engine) as db:
            return {u.username for u in job["get_active_users_to_review"](db, self.now_ts)}

    def test_without_webhook_selects_only_limited_and_expired(self):
        self.assertEqual(self.selected(self.load(webhook=False)), {"limited", "expired"})

    def test_with_webhook_also_selects_users_near_a_reminder(self):
        self.assertEqual(self.selected(self.load(webhook=True)),
                         {"limited", "expired", "near_limit", "expiring_soon"})

    def test_review_removes_only_limited_and_expired(self):
        job = self.load(webhook=True)
        job["review"]()

        removed = {c.args[1].username: c.args[2] for c in self.update_user_status.call_args_list}
        self.assertEqual(removed, {"limited": UserStatus.limited, "expired": UserStatus.expired})
        self.assertEqual(self.xray.operations.remove_user.call_count, 2)
        self.assertEqual({c.args[1].username for c in self.reminders.call_args_list}, {"near_limit", "expiring_soon"})


if __name__ == "__main__":
    unittest.main()
