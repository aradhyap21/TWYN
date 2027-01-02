"""Twyn API — Verification-gated autonomous remediation platform.

Main application entry point, lifecycle hooks, middleware assembly, and router registration.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from agent import worker
from app.api import ws
from app.api.v1.metrics import router as metrics_router
from app.api.v1.router import api_router
from app.api.ws import manager as ws_manager
from app.core.config import check_production_settings, settings
from app.core.events import event_bus
from app.core.replica import REPLICA_ID
from app.db.seed import seed_if_empty
from app.db.store import init_store, store
from app.services import attestation, promotion, remediation
from app.services.promotion_watch import PromotionWatcher
from app.services.simulator import simulator
from app.services.sla_worker import sla_worker
from app.twin.provider import get_production_applier, get_production_health

logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("twyn")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application startup and shutdown orchestration."""
    logger.info("Initializing Twyn Control Plane (replica %s)...", REPLICA_ID)

    check_production_settings()
    mode = worker.mode_for(settings.is_production, settings.RUN_SIMULATOR)

    attestation.get_signer()  # a bad key should stop the start, not the first promotion

    # 1. Storage (Postgres when TWYN_DATABASE_URL is set) and demo data in an empty store
    init_store()
    seed_if_empty()
    if settings.is_production and not store.get_policy():
        raise RuntimeError(
            "Initialize the reviewed policy with python -m app.cli initialize-policy"
        )
    await remediation.recover_abandoned_dry_runs()

    # What an approved fix does: change the production cluster, or only be recorded
    applier = get_production_applier()
    if applier:
        promotion.set_applier(applier)
        logger.warning("Approved fixes will change the production cluster")

    # 2. Event bus (Redis when TWYN_REDIS_URL is set) and the WebSocket fan-out
    await event_bus.start()
    await ws_manager.start()

    # 3. Background workers
    if settings.RUN_TFS or mode == "simulator":
        simulator.start(demo=mode == "simulator", sample=settings.RUN_TFS)
    agent_task = None
    if mode in {"fixture", "ollama"}:
        agent_task = asyncio.create_task(worker.run(app, mode))
    if settings.RUN_SLA_WORKER:
        sla_worker.start()
    health = get_production_health()
    watcher = PromotionWatcher(health) if health and settings.PROMOTION_WATCH_SECONDS > 0 else None
    if watcher:
        watcher.start()

    logger.info("Twyn Control Plane is operational and listening.")
    yield

    # Teardown
    logger.info("Shutting down Twyn Control Plane...")
    if agent_task:
        agent_task.cancel()
        await asyncio.gather(agent_task, return_exceptions=True)
    simulator.stop()
    sla_worker.stop()
    if watcher:
        await watcher.stop()
    await remediation.wait_for_jobs()
    ws_manager.stop()
    await event_bus.stop()
    logger.info("Shutdown complete.")


app = FastAPI(
    title="Twyn API",
    description="Verification-Gated Autonomous Remediation Platform for Cloud Infrastructure",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def name_the_replica(request: Request, call_next):
    """Say which copy answered, so load tests and operators can see requests being spread."""
    response = await call_next(request)
    response.headers["X-Twyn-Replica"] = REPLICA_ID
    return response


# Root metadata
@app.get("/")
async def root() -> dict[str, str]:
    return {
        "name": "Twyn API",
        "version": "1.0.0",
        "description": "Verification-gated autonomous remediation platform",
        "status": "operational",
        "docs": "/docs",
    }


# Mount all PRD §7 API routers under /api/v1 prefix
app.include_router(api_router, prefix="/api/v1")

# Mount unauthenticated probes at root as well for standard K8s setups
app.include_router(metrics_router)

# Mount WebSocket router
app.include_router(ws.router)
