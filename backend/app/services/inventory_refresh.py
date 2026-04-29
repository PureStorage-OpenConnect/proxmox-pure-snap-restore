"""Periodic background refresh of the inventory tree.

Calling :func:`app.api.inventory.get_tree` is the canonical "refresh"
operation: it walks every linked Pure array, upserts the
``remembered_vms`` and ``vm_disk_sightings`` rows, and lets deleted VMs
keep surfacing while their snapshots survive on Pure. Running it on a
timer means the tree stays current even when no operator is poking the
UI -- so a VM destroyed at 02:00 will already be remembered the next
morning, instead of vanishing the moment Proxmox forgets it.
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from app.db import SessionLocal
from app.models.connection import ProxmoxConnection

log = logging.getLogger(__name__)


async def _refresh_once() -> None:
    """Refresh the inventory tree for every configured Proxmox cluster.

    Each connection runs in its own session/transaction so a failure on
    one cluster (auth, network, etc.) does not abort the others.
    """
    # Local import: ``app.api.inventory`` imports ``app.services.context``
    # which already imports models -- keeping the import inside the
    # function avoids any chance of a circular import at module load.
    from app.api.inventory import get_tree

    async with SessionLocal() as session:
        rows = (
            await session.execute(select(ProxmoxConnection.id))
        ).scalars().all()

    for proxmox_id in rows:
        try:
            async with SessionLocal() as session:
                await get_tree(proxmox_id, session, None)  # type: ignore[arg-type]
        except Exception as e:  # pragma: no cover - best-effort
            log.warning(
                "background inventory refresh for proxmox_id=%d failed: %s",
                proxmox_id, e,
            )


async def _periodic_loop(interval_seconds: int) -> None:
    """Run :func:`_refresh_once` forever on the configured cadence."""
    log.info("inventory refresh task started (interval=%ds)", interval_seconds)
    try:
        while True:
            try:
                await _refresh_once()
            except Exception as e:  # pragma: no cover - defensive
                log.warning("inventory refresh tick raised: %s", e)
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        log.info("inventory refresh task stopped")
        raise


def start_periodic_refresh(interval_seconds: int) -> asyncio.Task[None] | None:
    """Spawn the periodic refresh as a detached asyncio task.

    Returns the :class:`asyncio.Task` so the caller can cancel it on
    shutdown. Returns ``None`` (and is a no-op) when ``interval_seconds``
    is non-positive, which lets the operator disable the background
    refresh entirely via configuration.
    """
    if interval_seconds <= 0:
        log.info("inventory refresh disabled (interval_seconds=%d)", interval_seconds)
        return None
    return asyncio.create_task(
        _periodic_loop(interval_seconds), name="inventory-refresh"
    )
