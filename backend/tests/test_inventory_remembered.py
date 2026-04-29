"""Tests for the (vmid, vm_create_time) identity model on remembered VMs.

VMIDs are recycled in Proxmox: destroying VM 103 frees the VMID for the
next ``qm create``. The inventory tree must remember each incarnation
separately so a deleted VM does not vanish the moment a new VM claims
its VMID, and so a restore from the deleted VM's snapshots does not
silently pick up the new VM's config.

Each test drives the real ``get_tree`` endpoint against an in-memory
SQLite database with the Proxmox/Pure/SSH services stubbed out.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import inventory as inv
from app.db import Base
from app.models.inventory import RememberedVm
from app.services.context import ProxmoxContext
from app.services.mapping import MappingReport, StorageMapping


class _FakeProxmox:
    def __init__(self, vms: list[dict[str, Any]], create_times: dict[int, float]):
        self._vms = vms
        self._create_times = create_times

    async def list_all_vms(self) -> list[dict[str, Any]]:
        return list(self._vms)

    async def list_node_tasks(
        self, node: str, *, typefilter: str = "", limit: int = 1000
    ) -> list[dict[str, Any]]:
        # Each ``qmcreate`` task surfaces its target VMID in ``id``.
        return [
            {"id": str(vmid), "starttime": ts, "status": "OK"}
            for vmid, ts in self._create_times.items()
        ]

    async def get_vm_config(self, node: str, vmid: int) -> dict[str, Any]:
        for v in self._vms:
            if v["vmid"] == vmid:
                return v.get("config", {})
        return {}

    async def list_storage_configs(self) -> list[dict[str, Any]]:
        return [{"storage": "lvm-pure", "type": "lvm", "vgname": "vg-pure"}]

    async def list_nodes(self) -> list[dict[str, Any]]:
        return [{"node": "pve"}]


class _FakePure:
    def __init__(self, snaps_by_volume: dict[str, list[dict[str, Any]]]):
        self._snaps = snaps_by_volume

    async def list_volume_snapshots(self, vol: str) -> list[dict[str, Any]]:
        return list(self._snaps.get(vol, []))


def _stub_mapping_report() -> MappingReport:
    """Single LVM storage backed by a Pure volume on connection id 11."""
    return MappingReport(
        mappings=[
            StorageMapping(
                storage="lvm-pure", node="pve", vg="vg-pure",
                pv_device="/dev/sda", wwn="24a937ff",
                pure_connection_id=11, pure_volume="pvol",
                pure_serial="ff" * 12,
            )
        ],
        unmapped=[], node_errors={},
    )


def _vm(vmid: int, name: str, status: str = "running") -> dict[str, Any]:
    """Live-VM payload + a config that references the Pure-backed storage."""
    return {
        "vmid": vmid, "node": "pve", "name": name, "status": status,
        "config": {"scsi0": f"lvm-pure:vm-{vmid}-disk-0,size=10G"},
    }


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _patch_ctx(monkeypatch, proxmox: _FakeProxmox, pure: _FakePure) -> None:
    async def fake_load(session, proxmox_id):
        return ProxmoxContext(
            row=object(),  # type: ignore[arg-type]
            proxmox=proxmox,  # type: ignore[arg-type]
            ssh=object(),  # type: ignore[arg-type]
            pure_targets=[],
            node_ssh_suffix=None,
        )

    async def fake_report(*args, **kwargs):
        return _stub_mapping_report()

    monkeypatch.setattr(inv, "load_proxmox_context", fake_load)
    monkeypatch.setattr(inv, "build_mapping_report", fake_report)
    # ``pure_by_id`` is read off ctx but ProxmoxContext.pure_by_id derives
    # from pure_targets; patch the property to expose our fake directly.
    monkeypatch.setattr(
        ProxmoxContext, "pure_by_id",
        property(lambda self: {11: pure}),
    )



def _snap(name: str, *, created_ms: int) -> dict[str, Any]:
    return {"name": name, "source": "pvol", "created": created_ms, "destroyed": False}


async def test_first_refresh_records_create_time(monkeypatch, session_factory):
    """Live VM 103 with a qmcreate task -> a remembered row whose
    ``vm_create_time`` matches the task's starttime."""
    create_ts = datetime(2025, 1, 1, tzinfo=timezone.utc)
    pmx = _FakeProxmox([_vm(103, "alpha")], {103: create_ts.timestamp()})
    pure = _FakePure({"pvol": [_snap("pvol.alpha", created_ms=int(create_ts.timestamp() * 1000))]})
    _patch_ctx(monkeypatch, pmx, pure)

    async with session_factory() as session:
        tree = await inv.get_tree(proxmox_id=1, session=session, _=None)  # type: ignore[arg-type]
        rows = (await session.execute(
            inv.select(RememberedVm).where(RememberedVm.vmid == 103)
        )).scalars().all()

    assert [v.vmid for v in tree.vms] == [103]
    assert tree.vms[0].deleted is False
    assert len(rows) == 1
    stored = rows[0].vm_create_time
    assert stored is not None
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == create_ts


async def test_deleted_vm_surfaces_with_remembered_id(monkeypatch, session_factory):
    """A remembered VM whose VMID is not live this refresh, but whose Pure
    snapshots still exist, must appear with ``deleted=True`` and a
    populated ``remembered_vm_id`` so the frontend can pin a restore."""
    pmx = _FakeProxmox([], {})  # no live VMs
    pure = _FakePure({"pvol": [_snap("pvol.preserved", created_ms=1_700_000_000_000)]})
    _patch_ctx(monkeypatch, pmx, pure)

    create_ts = datetime(2024, 6, 1, tzinfo=timezone.utc)
    async with session_factory() as session:
        seeded = RememberedVm(
            proxmox_connection_id=1, vmid=103, name="alpha", node="pve",
            last_status="running",
            config_json=json.dumps({"scsi0": "lvm-pure:vm-103-disk-0,size=10G"}),
            last_seen_at=create_ts, vm_create_time=create_ts,
        )
        session.add(seeded)
        await session.commit()
        seeded_id = seeded.id

        tree = await inv.get_tree(proxmox_id=1, session=session, _=None)  # type: ignore[arg-type]

    assert [v.vmid for v in tree.vms] == [103]
    node = tree.vms[0]
    assert node.deleted is True
    assert node.remembered_vm_id == seeded_id
    assert [s.name for s in node.snapshots] == ["pvol.preserved"]


async def test_vmid_reuse_keeps_deleted_incarnation(monkeypatch, session_factory):
    """When a new VM claims a deleted VM's VMID, both the old (deleted)
    and the new (live) incarnations must surface in the tree, each
    represented by a distinct remembered_vms row."""
    t_old = datetime(2024, 6, 1, tzinfo=timezone.utc)
    t_new = datetime(2025, 3, 1, tzinfo=timezone.utc)
    # Live VM 103 was created at t_new -- AFTER the prior incarnation's
    # last_seen_at, which is the anti-clobber guardrail's trigger.
    pmx = _FakeProxmox([_vm(103, "phoenix")], {103: t_new.timestamp()})
    pure = _FakePure({"pvol": [_snap("pvol.kept", created_ms=int(t_old.timestamp() * 1000))]})
    _patch_ctx(monkeypatch, pmx, pure)

    async with session_factory() as session:
        old = RememberedVm(
            proxmox_connection_id=1, vmid=103, name="alpha", node="pve",
            last_status="running",
            config_json=json.dumps({"scsi0": "lvm-pure:vm-103-disk-0,size=10G"}),
            last_seen_at=t_old, vm_create_time=t_old,
        )
        session.add(old)
        await session.commit()
        old_id = old.id

        tree = await inv.get_tree(proxmox_id=1, session=session, _=None)  # type: ignore[arg-type]
        rows = (await session.execute(
            inv.select(RememberedVm).where(RememberedVm.vmid == 103)
        )).scalars().all()

    assert len(rows) == 2, "VMID reuse must produce two distinct remembered rows"
    nodes = sorted(tree.vms, key=lambda n: (n.deleted, n.name))
    assert [n.name for n in nodes] == ["phoenix", "alpha"]
    live, deleted = nodes
    assert live.deleted is False and live.remembered_vm_id is None
    assert deleted.deleted is True and deleted.remembered_vm_id == old_id



async def test_legacy_null_create_time_backfilled(monkeypatch, session_factory):
    """A legacy row with ``vm_create_time=NULL`` is adopted (backfilled)
    when the qmcreate timestamp predates the row's ``last_seen_at`` --
    that pairing identifies the same incarnation seen on the prior
    refresh, so we must not fork into a second remembered row."""
    qmcreate_ts = datetime(2024, 6, 1, tzinfo=timezone.utc)
    last_seen = datetime(2024, 12, 1, tzinfo=timezone.utc)
    pmx = _FakeProxmox([_vm(103, "alpha")], {103: qmcreate_ts.timestamp()})
    pure = _FakePure({"pvol": []})
    _patch_ctx(monkeypatch, pmx, pure)

    async with session_factory() as session:
        legacy = RememberedVm(
            proxmox_connection_id=1, vmid=103, name="alpha", node="pve",
            last_status="running",
            config_json=json.dumps({"scsi0": "lvm-pure:vm-103-disk-0,size=10G"}),
            last_seen_at=last_seen, vm_create_time=None,
        )
        session.add(legacy)
        await session.commit()
        legacy_id = legacy.id

        await inv.get_tree(proxmox_id=1, session=session, _=None)  # type: ignore[arg-type]
        rows = (await session.execute(
            inv.select(RememberedVm).where(RememberedVm.vmid == 103)
        )).scalars().all()

    assert len(rows) == 1, "legacy NULL row must be backfilled, not forked"
    assert rows[0].id == legacy_id
    stored = rows[0].vm_create_time
    assert stored is not None
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == qmcreate_ts


async def test_legacy_null_not_backfilled_when_qmcreate_is_newer(
    monkeypatch, session_factory
):
    """If the qmcreate task is NEWER than the legacy row's last_seen_at
    the live VM is a new incarnation that has reused the deleted VM's
    VMID. Adopting the legacy row would silently overwrite the deleted
    VM's config -- so a fresh row must be inserted and the legacy row
    preserved (and surfaced as deleted when its snapshots survive)."""
    legacy_last_seen = datetime(2024, 6, 1, tzinfo=timezone.utc)
    new_qmcreate = datetime(2025, 3, 1, tzinfo=timezone.utc)
    pmx = _FakeProxmox([_vm(103, "phoenix")], {103: new_qmcreate.timestamp()})
    pure = _FakePure({"pvol": [_snap("pvol.kept", created_ms=1_700_000_000_000)]})
    _patch_ctx(monkeypatch, pmx, pure)

    async with session_factory() as session:
        legacy = RememberedVm(
            proxmox_connection_id=1, vmid=103, name="alpha", node="pve",
            last_status="running",
            config_json=json.dumps({"scsi0": "lvm-pure:vm-103-disk-0,size=10G"}),
            last_seen_at=legacy_last_seen, vm_create_time=None,
        )
        session.add(legacy)
        await session.commit()
        legacy_id = legacy.id

        tree = await inv.get_tree(proxmox_id=1, session=session, _=None)  # type: ignore[arg-type]
        rows = (await session.execute(
            inv.select(RememberedVm).where(RememberedVm.vmid == 103)
        )).scalars().all()

    by_id = {r.id: r for r in rows}
    assert legacy_id in by_id, "legacy row must not be deleted"
    assert by_id[legacy_id].vm_create_time is None, "legacy row must keep NULL"
    assert by_id[legacy_id].name == "alpha", "legacy row must not be overwritten"
    new_rows = [r for r in rows if r.id != legacy_id]
    assert len(new_rows) == 1
    new_create = new_rows[0].vm_create_time
    if new_create is not None and new_create.tzinfo is None:
        new_create = new_create.replace(tzinfo=timezone.utc)
    assert new_create == new_qmcreate
    # And the deleted incarnation should appear in the tree alongside the
    # live VM, pinned to the legacy row's id.
    deleted_nodes = [n for n in tree.vms if n.deleted]
    assert len(deleted_nodes) == 1
    assert deleted_nodes[0].remembered_vm_id == legacy_id


async def test_deleted_vm_snapshots_use_own_lifetime_for_predates(
    monkeypatch, session_factory,
):
    """Regression: a snapshot taken during the deleted VM's own lifetime
    must NOT be flagged ``predates_disk`` even when a new VM has reused
    the VMID and overwritten the (vmid, storage, volume) sighting row.

    ``vm_disk_sightings`` is keyed only by VMID/storage/volume, so the
    moment the live phoenix VM 103 records its disk birthdate, the
    sighting reflects the live disk -- not the deleted alpha VM's
    disk. The build_vm_node call for the deleted incarnation must
    therefore anchor the predates check on the deleted row's own
    ``vm_create_time`` (or ``last_seen_at``)."""
    t_old_create = datetime(2024, 6, 1, tzinfo=timezone.utc)
    t_old_last_seen = datetime(2024, 8, 1, tzinfo=timezone.utc)
    t_new_create = datetime(2025, 3, 1, tzinfo=timezone.utc)
    # The snapshot was taken between the deleted VM's create and
    # last-seen times -- it certainly contains the alpha disk's LV.
    t_snap = datetime(2024, 7, 1, tzinfo=timezone.utc)

    pmx = _FakeProxmox([_vm(103, "phoenix")], {103: t_new_create.timestamp()})
    pure = _FakePure(
        {"pvol": [_snap("pvol.alpha-snap", created_ms=int(t_snap.timestamp() * 1000))]}
    )
    _patch_ctx(monkeypatch, pmx, pure)

    async with session_factory() as session:
        old = RememberedVm(
            proxmox_connection_id=1, vmid=103, name="alpha", node="pve",
            last_status="running",
            config_json=json.dumps({"scsi0": "lvm-pure:vm-103-disk-0,size=10G"}),
            last_seen_at=t_old_last_seen, vm_create_time=t_old_create,
        )
        session.add(old)
        await session.commit()

        tree = await inv.get_tree(proxmox_id=1, session=session, _=None)  # type: ignore[arg-type]

    deleted_nodes = [n for n in tree.vms if n.deleted]
    assert len(deleted_nodes) == 1
    snaps = deleted_nodes[0].snapshots
    assert [s.name for s in snaps] == ["pvol.alpha-snap"]
    assert snaps[0].predates_disk is False, (
        "snapshot taken during the deleted VM's lifetime must not be "
        "flagged predates_disk just because the live VM (which reused "
        "the VMID) has a later sighting first_seen"
    )
