"""Run with: python -m unittest discover -s tests -p test_record_user_usages.py -v

Load the real usage job against in-memory SQLite users/admins tables, with fake Xray stats and no app startup.
"""

from contextlib import contextmanager
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import BigInteger, Column, DateTime, Integer, create_engine, event
from sqlalchemy.orm import Session, declarative_base

ROOT = Path(__file__).resolve().parents[1]
Base = declarative_base()


class Admin(Base):
    __tablename__ = "admins"
    id = Column(Integer, primary_key=True)
    users_usage = Column(BigInteger, default=0)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    admin_id = Column(Integer, nullable=True)
    used_traffic = Column(BigInteger, default=0)
    online_at = Column(DateTime, nullable=True)


class RecordUserUsagesTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add_all([Admin(id=1, users_usage=0), Admin(id=2, users_usage=0)])
            db.add_all([
                User(id=1, admin_id=1, used_traffic=0), User(id=2, admin_id=1, used_traffic=0),
                User(id=3, admin_id=2, used_traffic=0), User(id=4, admin_id=2, used_traffic=0),
                User(id=5, admin_id=None, used_traffic=0),
            ])
            db.commit()

        @contextmanager
        def get_db():
            with Session(self.engine) as db:
                yield db

        main_api, node_api = Mock(name="main"), Mock(name="node")
        node = SimpleNamespace(connected=True, started=True, api=node_api, usage_coefficient=2)
        modules = {
            "app": SimpleNamespace(scheduler=Mock(), xray=SimpleNamespace(api=main_api, nodes={7: node})),
            "app.db": SimpleNamespace(GetDB=get_db),
            "app.db.models": SimpleNamespace(Admin=Admin, NodeUsage=Mock(), NodeUserUsage=Mock(), System=Mock(), User=User),
            "config": SimpleNamespace(DISABLE_RECORDING_NODE_USAGE=True,
                                      JOB_RECORD_NODE_USAGES_INTERVAL=60, JOB_RECORD_USER_USAGES_INTERVAL=60),
            "xray_api": SimpleNamespace(XRay=Mock(), exc=SimpleNamespace(XrayError=Exception)),
        }
        with patch.dict(sys.modules, modules):
            self.job = runpy.run_path(str(ROOT / "app/jobs/record_usages.py"))
        stats = {
            main_api: [{"uid": "1", "value": 100}, {"uid": "2", "value": 50}, {"uid": "3", "value": 7}],
            node_api: [{"uid": "1", "value": 10}, {"uid": "5", "value": 4}],
        }
        self.job["record_user_usages"].__globals__["get_users_stats"] = lambda api: stats[api]

        self.statements = []
        event.listen(self.engine, "before_cursor_execute",
                     lambda conn, cursor, stmt, *a: self.statements.append(stmt))

    def test_users_and_admins_get_usage_with_node_coefficient(self):
        self.job["record_user_usages"]()

        with Session(self.engine) as db:
            used = {u.id: u.used_traffic for u in db.query(User)}
            online = {u.id for u in db.query(User) if u.online_at}
            admins = {a.id: a.users_usage for a in db.query(Admin)}
        self.assertEqual(used, {1: 120, 2: 50, 3: 7, 4: 0, 5: 8})
        self.assertEqual(online, {1, 2, 3, 5})
        self.assertEqual(admins, {1: 170, 2: 7})

    def test_admin_lookup_reads_only_users_with_traffic(self):
        self.job["record_user_usages"]()

        lookups = [s for s in self.statements if s.lstrip().upper().startswith("SELECT") and "FROM users" in s]
        self.assertEqual(len(lookups), 1)
        self.assertIn(" IN ", lookups[0].upper())


if __name__ == "__main__":
    unittest.main()
