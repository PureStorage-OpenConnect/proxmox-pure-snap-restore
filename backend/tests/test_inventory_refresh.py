"""Tests for the periodic background inventory refresh task.

The task is the operator's safety net: a VM destroyed in Proxmox at
02:00 must already be remembered by the time someone opens the UI in
the morning, regardless of whether anyone clicked Refresh in between.
These tests exercise the dispatcher (``_refresh_once``), the
configurable on/off switch (``start_periodic_refresh``), and the loop's
cancellation contract.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import inventory as inv_mod
from app.db import Base
from app.models.connection import ProxmoxConnection
from app.services import inventory_refresh as ir


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _seed_conn(name: str) -> ProxmoxConnection:
    return ProxmoxConnection(
        name=name, host="h", port=8006, verify_ssl=False,
        auth_mode="token", username="u", token_name="t", secret_enc="x",
    )


def test_start_periodic_refresh_disabled_when_interval_non_positive():
    """A zero/negative interval is the documented kill-switch: no task."""
    assert ir.start_periodic_refresh(0) is None
    assert ir.start_periodic_refresh(-1) is None


async def test_start_periodic_refresh_runs_and_cancels(monkeypatch):
    """A positive interval returns a live task that calls ``_refresh_once``
    on each tick and exits cleanly on cancellation."""
    calls: list[float] = []

    async def fake_once() -> None:
        calls.append(asyncio.get_event_loop().time())

    monkeypatch.setattr(ir, "_refresh_once", fake_once)

    task = ir.start_periodic_refresh(60)  # interval is irrelevant for tick #1
    assert task is not None
    # First tick fires immediately (the loop calls _refresh_once before its
    # first sleep), so a tiny yield is enough to observe it.
    for _ in range(20):
        await asyncio.sleep(0)
        if calls:
            break
    assert len(calls) >= 1, "first refresh tick must fire before the first sleep"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_refresh_once_visits_every_proxmox_connection(
    monkeypatch, session_factory,
):
    """``_refresh_once`` must dispatch ``get_tree`` once per row in
    ``proxmox_connections``."""
    monkeypatch.setattr(ir, "SessionLocal", session_factory)

    seen: list[int] = []

    async def fake_get_tree(pid: int, session: Any, user: Any) -> None:
        seen.append(pid)

    monkeypatch.setattr(inv_mod, "get_tree", fake_get_tree)

    async with session_factory() as session:
        for name in ("alpha", "beta", "gamma"):
            session.add(_seed_conn(name))
        await session.commit()

    await ir._refresh_once()

    assert sorted(seen) == [1, 2, 3]


async def test_refresh_once_continues_after_per_connection_failure(
    monkeypatch, session_factory,
):
    """A single connection raising must not abort the whole tick. The
    other connections still get refreshed."""
    monkeypatch.setattr(ir, "SessionLocal", session_factory)

    seen: list[int] = []

    async def fake_get_tree(pid: int, session: Any, user: Any) -> None:
        seen.append(pid)
        if pid == 2:
            raise RuntimeError("simulated proxmox auth failure")

    monkeypatch.setattr(inv_mod, "get_tree", fake_get_tree)

    async with session_factory() as session:
        for name in ("alpha", "beta", "gamma"):
            session.add(_seed_conn(name))
        await session.commit()

    await ir._refresh_once()  # must NOT raise

    assert sorted(seen) == [1, 2, 3], (
        "every connection must be visited even when one of them raises"
    )


async def test_refresh_once_no_connections_is_noop(monkeypatch, session_factory):
    """Empty ``proxmox_connections`` table -> no calls, no errors."""
    monkeypatch.setattr(ir, "SessionLocal", session_factory)

    calls = 0

    async def fake_get_tree(pid: int, session: Any, user: Any) -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(inv_mod, "get_tree", fake_get_tree)

    await ir._refresh_once()
    assert calls == 0
