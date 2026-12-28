"""Webhook gateway. The separate worker owns review execution."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health, webhooks
from app.config import settings as default_settings
from app.storage.jobs import JobStore


def create_app(settings=default_settings):
    @asynccontextmanager
    async def lifespan(app):
        app.state.settings = settings
        app.state.store = await asyncio.to_thread(JobStore, settings.DATABASE_PATH)
        yield

    app = FastAPI(
        title="PR Review Agent",
        version="2.0.0",
        lifespan=lifespan,
        docs_url=None if settings.ENVIRONMENT == "production" else "/docs",
        redoc_url=None if settings.ENVIRONMENT == "production" else "/redoc",
        openapi_url=None if settings.ENVIRONMENT == "production" else "/openapi.json",
    )
    app.include_router(health.router, prefix="/health")
    app.include_router(webhooks.router, prefix="/webhooks")
    return app


app = create_app()
