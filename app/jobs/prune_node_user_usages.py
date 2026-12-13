from datetime import datetime, timedelta

from sqlalchemy import delete, select

from app import logger, scheduler
from app.db import GetDB
from app.db.models import NodeUserUsage

RETENTION_DAYS = 90
BATCH_SIZE = 10000  # small deletes keep MySQL row locks short while usage is being recorded


def prune_node_user_usages():
    cutoff = datetime.utcnow() - timedelta(days=RETENTION_DAYS)
    total = 0
    with GetDB() as db:
        while True:
            ids = db.execute(
                select(NodeUserUsage.id).where(NodeUserUsage.created_at < cutoff).limit(BATCH_SIZE)
            ).scalars().all()
            if not ids:
                break
            db.execute(delete(NodeUserUsage).where(NodeUserUsage.id.in_(ids)))
            db.commit()
            total += len(ids)
    if total:
        logger.info(f"Pruned {total} node user usage rows older than {RETENTION_DAYS} days")


# first run soon after startup, so frequent restarts can't keep pushing it back by 24h
scheduler.add_job(prune_node_user_usages, 'interval', coalesce=True, hours=24, max_instances=1,
                  next_run_time=datetime.utcnow() + timedelta(minutes=5))
