import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from app import app, logger, scheduler, xray
from app.db import GetDB, crud
from app.models.node import NodeStatus
from app.xray.node import NodeAPIError
from config import JOB_CORE_HEALTH_CHECK_INTERVAL
from xray_api import exc as xray_exc


def _node_action(node):
    """'restart', 'connect' or None. Several HTTP calls with timeouts, so nodes are checked in parallel."""
    try:
        if not node.connected:
            return 'connect'
        assert node.started
        node.api.get_sys_stats(timeout=2)
        return None
    except (ConnectionError, xray_exc.XrayError, AssertionError, NodeAPIError):
        # restart_node falls back to connect_node when the node has dropped meanwhile
        return 'restart'


def core_health_check():
    config = None

    # main core
    if not xray.core.started:
        config = xray.config.include_db_users()
        xray.core.restart(config)

    # nodes' core
    nodes = list(xray.nodes.items())
    with ThreadPoolExecutor(max_workers=10) as executor:
        actions = list(executor.map(lambda item: (item[0], _node_action(item[1])), nodes))

    for node_id, action in actions:
        if action and not config:
            config = xray.config.include_db_users()  # built once, only if some node needs it
        if action == 'restart':
            xray.operations.restart_node(node_id, config)
        elif action == 'connect':
            xray.operations.connect_node(node_id, config)


@app.on_event("startup")
def start_core():
    logger.info("Generating Xray core config")

    start_time = time.time()
    config = xray.config.include_db_users()
    logger.info(f"Xray core config generated in {(time.time() - start_time):.2f} seconds")

    # main core
    logger.info("Starting main Xray core")
    try:
        xray.core.start(config)
    except Exception:
        traceback.print_exc()

    # nodes' core
    logger.info("Starting nodes Xray core")
    with GetDB() as db:
        dbnodes = crud.get_nodes(db=db, enabled=True)
        node_ids = [dbnode.id for dbnode in dbnodes]
        for dbnode in dbnodes:
            crud.update_node_status(db, dbnode, NodeStatus.connecting)

    for node_id in node_ids:
        xray.operations.connect_node(node_id, config)

    scheduler.add_job(core_health_check, 'interval',
                      seconds=JOB_CORE_HEALTH_CHECK_INTERVAL,
                      coalesce=True, max_instances=1)


@app.on_event("shutdown")
def app_shutdown():
    logger.info("Stopping main Xray core")
    xray.core.stop()

    logger.info("Stopping nodes Xray core")
    for node in list(xray.nodes.values()):
        try:
            node.disconnect()
        except Exception:
            pass
