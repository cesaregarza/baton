"""Lifetime of the workers and human views beside a constructed MCP app."""

import logging
import threading

import uvicorn
from starlette.types import ASGIApp

from baton import dashboard, seat
from baton.config import Config
from baton.integrations import Integration, IntegrationUnavailable
from baton.wakes import Dispatcher

log = logging.getLogger("baton.app")
# How long shutdown waits for the graph worker to cancel its call and reap its process group.
GRAPH_WORKER_SHUTDOWN_SECONDS = 60


def _prepared(name: str, integration: Integration) -> bool:
    """Run the integration's `prepare()`, if it has one. False when it failed: it is off until the next start.

    Only an `IntegrationUnavailable` message is logged, since the integration wrote it to be safe to log;
    any other failure is logged by its type alone, so nothing it read ever reaches the log.
    """
    prepare = getattr(integration, "prepare", None)
    if prepare is None:
        return True
    try:
        prepare()
    except IntegrationUnavailable as error:
        log.error("integration %s is off for this run: %s", name, error)
        return False
    except Exception as error:
        log.error("integration %s is off for this run: prepare failed (%s)", name, type(error).__name__)
        return False
    return True


def run(config: Config, app: ASGIApp, integrations: dict[str, Integration]) -> None:
    # Every integration prepares before any worker thread starts or the server accepts anything, and one
    # that can't is switched off for this run: an optional integration never keeps the host from serving.
    integrations = {name: integration for name, integration in integrations.items() if _prepared(name, integration)}
    stop = threading.Event()
    dispatcher = Dispatcher(config, integrations=integrations)
    threading.Thread(target=dispatcher.run, args=(stop,), daemon=True, name="wakes").start()
    for name, integration in integrations.items():
        loop = getattr(integration, "run", None)
        if loop is not None:  # an integration with work of its own runs it beside the server, until stop
            threading.Thread(target=loop, args=(stop,), daemon=True, name=name).start()
    graph_worker = None
    if config.graph_worker.enabled:  # the background graph producer; foreground tools never wait on it
        from baton.experiments.graph.worker import serve as serve_graph_worker

        graph_worker = threading.Thread(
            target=serve_graph_worker, args=(config, stop), daemon=True, name="graph-worker"
        )
        graph_worker.start()
    view = dashboard.start(config)
    seat_view = seat.start(config)
    try:
        uvicorn.run(app, host=config.listen_host, port=config.listen_port, log_level="info")
    finally:
        stop.set()
        if graph_worker is not None:  # the stop cancels any in-flight model process; wait for its cleanup
            graph_worker.join(timeout=GRAPH_WORKER_SHUTDOWN_SECONDS)
        for bound in (view, seat_view):
            if bound is not None:
                bound.shutdown()
                bound.server_close()
