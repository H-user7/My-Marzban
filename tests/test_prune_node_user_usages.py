"""Run with: python -m unittest discover -s tests -p test_prune_node_user_usages.py -v

Load the real prune job against an in-memory SQLite table, without app startup or scheduler threads.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import BigInteger, Column, DateTime, Integer, create_engine, func, select
from sqlalchemy.orm import Session, declarative_base

ROOT = Path(__file__).resolve().parents[1]
Base = declarative_base()


class NodeUserUsage(Base):
    __tablename__ = "node_user_usages"
    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime, nullable=False)
    user_id = Column(Integer)
    node_id = Column(Integer)
    used_traffic = Column(BigInteger, default=0)


class PruneNodeUserUsagesTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)

        @contextmanager
        def get_db():
            with Session(self.engine) as db:
                yield db

        modules = {
            "app": SimpleNamespace(logger=Mock(), scheduler=Mock()),
            "app.db": SimpleNamespace(GetDB=get_db),
            "app.db.models": SimpleNamespace(NodeUserUsage=NodeUserUsage),
        }
        with patch.dict(sys.modules, modules):
            self.job = runpy.run_path(str(ROOT / "app/jobs/prune_node_user_usages.py"))

    def count(self):
        with Session(self.engine) as db:
            return db.scalar(select(func.count()).select_from(NodeUserUsage))

    def test_deletes_only_rows_older_than_retention_across_batches(self):
        now = datetime.utcnow()
        old = now - timedelta(days=self.job["RETENTION_DAYS"] + 1)
        recent = now - timedelta(days=self.job["RETENTION_DAYS"] - 1)
        with Session(self.engine) as db:
            db.add_all([NodeUserUsage(created_at=old, user_id=i, node_id=1) for i in range(25)])
            db.add_all([NodeUserUsage(created_at=recent, user_id=i, node_id=1) for i in range(5)])
            db.commit()

        prune = self.job["prune_node_user_usages"]
        prune.__globals__["BATCH_SIZE"] = 10  # force several batches
        prune()

        self.assertEqual(self.count(), 5)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.min(NodeUserUsage.created_at))), recent)

    def test_nothing_to_delete(self):
        self.job["prune_node_user_usages"]()
        self.assertEqual(self.count(), 0)


if __name__ == "__main__":
    unittest.main()
