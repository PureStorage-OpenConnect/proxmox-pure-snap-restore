from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()
engine = create_async_engine(_settings.db_url, future=True, echo=False)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db() -> None:
    # Import models so they are registered on Base.metadata
    from app.models import audit, connection, inventory, user  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Light-weight migrations for columns added after initial release.
        await _ensure_column(conn, "users", "must_change_password", "BOOLEAN DEFAULT 0 NOT NULL")
        await _ensure_column(conn, "proxmox_connections", "node_ssh_suffix", "VARCHAR(255)")
        # Seed proxmox_pure_links from the legacy single-array columns so
        # existing connections keep working after the upgrade.
        await _seed_proxmox_pure_links(conn)
        # Drop the legacy (proxmox_connection_id, vmid) UNIQUE constraint
        # on remembered_vms in favour of (.., vm_create_time) so a VMID
        # can have multiple remembered incarnations.
        await _migrate_remembered_vms(conn)


async def _seed_proxmox_pure_links(conn) -> None:
    rows = (
        await conn.execute(
            text(
                "SELECT id, pure_connection_id, pure_host_group "
                "FROM proxmox_connections "
                "WHERE pure_connection_id IS NOT NULL"
            )
        )
    ).all()
    for proxmox_id, pure_id, host_group in rows:
        existing = (
            await conn.execute(
                text(
                    "SELECT 1 FROM proxmox_pure_links "
                    "WHERE proxmox_connection_id = :p AND pure_connection_id = :u"
                ),
                {"p": proxmox_id, "u": pure_id},
            )
        ).first()
        if existing:
            continue
        await conn.execute(
            text(
                "INSERT INTO proxmox_pure_links "
                "(proxmox_connection_id, pure_connection_id, pure_host_group) "
                "VALUES (:p, :u, :hg)"
            ),
            {"p": proxmox_id, "u": pure_id, "hg": host_group},
        )


async def _ensure_column(conn, table: str, column: str, type_clause: str) -> None:
    rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
    names = {r[1] for r in rows}
    if column not in names:
        await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {type_clause}"))


async def _migrate_remembered_vms(conn) -> None:
    """Replace the legacy (proxmox_connection_id, vmid) UNIQUE constraint
    on remembered_vms with the v2 tuple that includes ``vm_create_time``.

    SQLite stores constraints inline with the table, so dropping a
    UNIQUE constraint requires recreating the table. We detect the v2
    constraint by name; when missing, copy the rows into a fresh table
    with the new schema.
    """
    info = (
        await conn.execute(text("PRAGMA table_info(remembered_vms)"))
    ).all()
    if not info:
        # Table will be created via Base.metadata.create_all on first
        # boot; the v2 constraint is baked into that definition already.
        return
    # ``Base.metadata.create_all`` already added the column when needed,
    # but be defensive for installations where the model was upgraded
    # while the table predates the column being part of the ORM mapping.
    await _ensure_column(conn, "remembered_vms", "vm_create_time", "DATETIME")
    indexes = (
        await conn.execute(text("PRAGMA index_list(remembered_vms)"))
    ).all()
    # PRAGMA index_list rows: (seq, name, unique, origin, partial)
    if any(r[1] == "uq_remembered_vms_tuple_v2" for r in indexes):
        return
    await conn.execute(text(
        "CREATE TABLE remembered_vms_new ("
        " id INTEGER NOT NULL PRIMARY KEY,"
        " proxmox_connection_id INTEGER NOT NULL,"
        " vmid INTEGER NOT NULL,"
        " name VARCHAR(255) NOT NULL DEFAULT '',"
        " node VARCHAR(128) NOT NULL DEFAULT '',"
        " last_status VARCHAR(32) NOT NULL DEFAULT '',"
        " config_json TEXT NOT NULL DEFAULT '{}',"
        " last_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP,"
        " vm_create_time DATETIME,"
        " CONSTRAINT uq_remembered_vms_tuple_v2"
        "  UNIQUE (proxmox_connection_id, vmid, vm_create_time)"
        ")"
    ))
    await conn.execute(text(
        "INSERT INTO remembered_vms_new"
        " (id, proxmox_connection_id, vmid, name, node, last_status,"
        "  config_json, last_seen_at, vm_create_time)"
        " SELECT id, proxmox_connection_id, vmid, name, node, last_status,"
        "  config_json, last_seen_at, vm_create_time"
        " FROM remembered_vms"
    ))
    await conn.execute(text("DROP TABLE remembered_vms"))
    await conn.execute(text(
        "ALTER TABLE remembered_vms_new RENAME TO remembered_vms"
    ))
    await conn.execute(text(
        "CREATE INDEX ix_remembered_vms_proxmox_connection_id"
        " ON remembered_vms (proxmox_connection_id)"
    ))


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
