import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import partial

import uvicorn
from fastapi import FastAPI

from lsst.cmservice.models.lib.kafka.consumer import CMConsumer

from . import __version__
from .common.butler import BUTLER_FACTORY  # noqa: F401
from .common.daemon_v2 import DaemonContext, daemon_scheduled_job
from .common.daemon_v2 import daemon_iteration as daemon_iteration_v2
from .common.flags import Features
from .common.logging import LOGGER, LoggingMiddleware
from .common.scheduler import Scheduler
from .config import config
from .db.session import db_session_dependency
from .notifications.task import Notifier
from .routers.healthz import health_router

logger = LOGGER.bind(module=__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    # start
    logger.debug("=== LIFESPAN START ===")
    if Features.ENABLE_PANDA in config.features.enabled:
        from .common.panda import get_panda_token

        # Bootstrap a panda id token
        _ = get_panda_token()
        # Update process environment with configuration models
        os.environ |= config.panda.model_dump(by_alias=True, exclude_none=True)
    # TODO add the "launcher" config details to the environ
    os.environ |= config.htcondor.model_dump(by_alias=True, exclude_none=True)
    app.state.tasks = set()
    # Dependency inits before app starts running
    await db_session_dependency.initialize()
    assert db_session_dependency.engine is not None

    shutdown_signal = asyncio.Event()
    async with asyncio.TaskGroup() as tg:
        # Daemon
        daemon = tg.create_task(main_loop(app=app, sentinel=shutdown_signal), name="daemon")
        app.state.tasks.add(daemon)

        # Scheduler
        if Features.SCHEDULER in config.features.enabled:
            scheduler = Scheduler(app=app, sentinel=shutdown_signal)
            scheduler_task = tg.create_task(scheduler.scheduler_task(), name="scheduler")
            app.state.tasks.add(scheduler_task)

        # Notifier
        if Features.NOTIFIER in config.features.enabled:
            notifier = Notifier(app=app, sentinel=shutdown_signal)
            notifier_task = tg.create_task(notifier.task(), name="notifier")
            app.state.tasks.add(notifier_task)

        # Kafka Consumer
        if Features.KAFKA_CONSUMER in config.features.enabled:
            # TODO py315 lazy import
            from lsst.cmservice.models.api.schedules import DispatchHandlerCallableProtocol
            from lsst.cmservice.models.triggers.dispatchers import kafka

            handler: DispatchHandlerCallableProtocol = partial(
                daemon_scheduled_job,
                suppress_exceptions=False,
                oneshot=True,
            )

            runtime_kafka_config = {
                "app": app,
                "sentinel": shutdown_signal,
                "auto_offset_commit": False,
                "auto_offset_store": False,
                "dispatcher": kafka.KafkaDispatcher(db_manager=db_session_dependency, handler=handler),
            }
            consumer = CMConsumer(**runtime_kafka_config)
            consumer_task = tg.create_task(consumer.task(), name="kafka")
            app.state.tasks.add(consumer_task)

        yield
        # Set the shutdown signal for all tasks
        shutdown_signal.set()
        # Tasks are awaited at the end of the taskgroup

    # stop
    await db_session_dependency.aclose()


async def main_loop(app: FastAPI, sentinel: asyncio.Event) -> None:
    """Daemon execution loop.

    With a database session, perform a single daemon interation and then sleep
    until the next daemon appointment.
    """
    sleep_time = config.daemon.processing_interval

    if db_session_dependency.sessionmaker is None:
        raise RuntimeError("Database SessionMaker is not ready!")

    logger.info("Starting Daemon...")
    _iteration_count = 0

    while not sentinel.is_set():
        _iteration_count += 1
        logger.info("Daemon starting iteration %s", _iteration_count)
        async with DaemonContext(app=app) as context:
            if Features.DAEMON_V2 in config.features.enabled:
                await daemon_iteration_v2(context)

        logger.info("Daemon completed %s iterations.", _iteration_count)
        try:
            await asyncio.wait_for(sentinel.wait(), timeout=sleep_time)
            logger.info("Daemon stopping")
            break
        except TimeoutError:
            # next iteration
            pass


def main() -> None:
    app = FastAPI(
        lifespan=lifespan,
        version=__version__,
    )
    app.add_middleware(LoggingMiddleware)

    app.include_router(health_router)

    uvicorn.run(app, host=config.asgi.host, port=config.asgi.port, reload=config.asgi.reload, log_config=None)


if __name__ == "__main__":
    main()
