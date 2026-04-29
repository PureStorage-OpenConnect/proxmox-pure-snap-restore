from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from app.api import auth as auth_api
from app.api import connections as connections_api
from app.api import inventory as inventory_api
from app.api import restore as restore_api
from app.api import security as security_api
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models.user import User
from app.services.inventory_refresh import start_periodic_refresh
from app.services.security import hash_password


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    await init_db()

    # Seed initial admin if no users exist.
    async with SessionLocal() as session:
        existing = (await session.execute(select(User).limit(1))).scalar_one_or_none()
        if existing is None:
            initial_pw = settings.admin_password or ""
            must_change = initial_pw == ""
            session.add(
                User(
                    username=settings.admin_username,
                    password_hash=hash_password(initial_pw),
                    role="admin",
                    is_active=True,
                    must_change_password=must_change,
                )
            )
            await session.commit()
            log = logging.getLogger(__name__)
            if must_change:
                log.warning(
                    "Seeded initial admin user %r with blank password. "
                    "Sign in and set a new password on first login.",
                    settings.admin_username,
                )
            else:
                log.warning(
                    "Seeded initial admin user %r. Change the password immediately.",
                    settings.admin_username,
                )

    refresh_task = start_periodic_refresh(settings.inventory_refresh_seconds)
    try:
        yield
    finally:
        if refresh_task is not None:
            refresh_task.cancel()
            try:
                await refresh_task
            except (asyncio.CancelledError, Exception):
                pass


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Proxmox + Pure Snap Restore", version="0.1.0", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth_api.router, prefix="/api")
    app.include_router(connections_api.router, prefix="/api")
    app.include_router(inventory_api.router, prefix="/api")
    app.include_router(restore_api.router, prefix="/api")
    app.include_router(security_api.router, prefix="/api")

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
