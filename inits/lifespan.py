"""Application lifespan management for startup and graceful shutdown."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from analytics.aggregator import start_analytics_rollup_task, stop_analytics_rollup_task
from analytics.allowed_paths import refresh_allowed_paths
from analytics.recorder import start_analytics_recorder, stop_analytics_recorder
from authorization.api_key import start_api_key_flusher, stop_api_key_flusher
from config.logging_config import setup_logging
from config.paths import ensure_directories_exist
from config.settings import settings
from database.connection import close_database, get_database, ping_database
from database.indexes import create_indexes
from database.seed import seed_database
from database.sync_storage import sync_central_storage_directories

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Execute application startup and graceful shutdown sequences."""
    # 1. Logging and filesystem directories
    setup_logging(settings.LOG_LEVEL)
    ensure_directories_exist()
    logger.info("Initializing Creative Asset Library Platform...")

    # 2. Database connectivity
    db = get_database()
    is_connected = await ping_database()
    if not is_connected:
        logger.error("Failed to connect to MongoDB. Please check MONGODB_URI.")
    else:
        logger.info(f"Connected to MongoDB database: '{settings.MONGODB_DB_NAME}'")

        # 3. Declarative indexes & first-run seeds (heavy full-DB migrations gated behind RUN_STARTUP_MIGRATIONS)
        try:
            await create_indexes(db)
            await seed_database(db)
            if settings.RUN_STARTUP_MIGRATIONS:
                await sync_central_storage_directories(db)
                from scripts.migrate_instance_ids import reconcile_instance_links

                await reconcile_instance_links(db)
        except Exception as exc:
            logger.error(f"Error initializing indexes or seeds: {exc}")

        # 4. Analytics cache, background drain tasks, and API-key usage flusher
        try:
            await refresh_allowed_paths(db)
            start_analytics_recorder(db)
            start_api_key_flusher(db)
            if settings.ENABLE_ANALYTICS_ROLLUP_TASK:
                start_analytics_rollup_task(db)
        except Exception as exc:
            logger.error(f"Error starting background tasks: {exc}")

    yield

    # Shutdown sequence
    logger.info("Initiating platform shutdown...")
    for stop_fn in (stop_analytics_rollup_task,):
        try:
            await stop_fn()
        except Exception as exc:
            logger.warning(f"Error stopping background task: {exc}")
    try:
        await stop_api_key_flusher(db)
    except Exception as exc:
        logger.warning(f"Error stopping API key flusher: {exc}")
    try:
        await stop_analytics_recorder(db)
    except Exception as exc:
        logger.warning(f"Error stopping analytics recorder: {exc}")

    await close_database()
    logger.info("Application shutdown complete.")
