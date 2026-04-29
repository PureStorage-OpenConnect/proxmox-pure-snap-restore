from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from app.api.deps import SessionDep, UserDep
from app.models.connection import PureConnection
from app.models.inventory import RememberedVm, VmDiskSighting
from app.services.context import load_proxmox_context
from app.services.mapping import build_mapping_report, extract_vm_disks
from app.services.pure import PureService

router = APIRouter(prefix="/inventory", tags=["inventory"])


class VmDisk(BaseModel):
    key: str
    storage: str
    volume: str
    size: str
    media: str = ""  # "cdrom" for ISO mounts, empty for ordinary disks
    pure_volume: str | None = None
    pure_connection_id: int | None = None
    unmapped_reason: str | None = None


class VmSnapshot(BaseModel):
    name: str  # Pure snapshot name (e.g. "vol.snap")
    source_volume: str
    created: str | None = None
    provisioned: int | None = None
    destroyed: bool = False
    # True when this snapshot was taken before one of the VM's current disks
    # was first observed by this app. Such a snapshot almost certainly does
    # not contain that disk's LV, so restoring from it will fail.
    predates_disk: bool = False


class VmNode(BaseModel):
    vmid: int
    name: str
    node: str
    status: str
    disks: list[VmDisk]
    snapshots: list[VmSnapshot]
    # True when the VM is no longer present in Proxmox but at least one
    # Pure snapshot of its disks still exists; the row is sourced from
    # ``remembered_vms`` so the user can still launch a new_vm restore.
    deleted: bool = False
    # ``remembered_vms.id`` for deleted VMs, so the frontend can pin a
    # restore to a specific incarnation when the same VMID has multiple
    # remembered rows (e.g. after a new VM has reused the VMID).
    remembered_vm_id: int | None = None


class UnmappedStorage(BaseModel):
    storage: str
    vg: str
    node: str
    pv_device: str
    wwn: str
    reason: str


class InventoryStorage(BaseModel):
    """An LVM storage that can be a restore destination.

    ``pure_connection_id`` is set when the storage's VG is backed by a
    linked Pure array; the frontend pairs it with each disk's
    ``pure_connection_id`` to predict whether a restore can use native
    xcopy/NVMe Copy or has to fall back to host-side dd.
    """
    storage: str
    type: str  # "lvm" | "lvmthin"
    vg: str
    pure_connection_id: int | None = None


class InventoryTree(BaseModel):
    proxmox_connection_id: int
    vms: list[VmNode]
    unmapped_vm_count: int
    storages: list[InventoryStorage] = []
    unmapped_storages: list[UnmappedStorage] = []
    node_errors: dict[str, str] = {}


def _format_created(v: Any) -> str | None:
    """Pure returns snapshot.created as epoch milliseconds; emit ISO-8601."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(v / 1000.0, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return str(v)
    return str(v)


def _create_times_equal(a: datetime | None, b: datetime | None) -> bool:
    """Compare two ``vm_create_time`` values across SQLite roundtrip.

    SQLite returns naive datetimes even when the column was written with
    a tzinfo, so ``datetime.__eq__`` would otherwise wrongly report a
    persisted UTC time as different from an in-memory aware UTC time.
    """
    if a is None or b is None:
        return a is None and b is None
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return a == b


async def _build_vm_node(
    *,
    vmid: int,
    name: str,
    node: str,
    status: str,
    disks_raw: list[dict[str, str]],
    deleted: bool,
    storage_index: dict[str, tuple[int, str]],
    unmapped_reason_by_storage: dict[str, str],
    first_seen_by_tuple: dict[tuple[int, str, str], datetime],
    new_tuples_this_call: set[tuple[int, str, str]],
    get_snaps,
    remembered_vm_id: int | None = None,
    disk_first_seen_override: datetime | None = None,
) -> tuple[VmNode, bool]:
    """Resolve disks to Pure mappings, gather snapshots, build a VmNode.

    Returns ``(node, mapped_any)``. ``mapped_any`` is True when at least
    one disk resolved to a Pure-backed volume, used by the caller to bump
    the unmapped-VM counter.

    ``disk_first_seen_override`` replaces the per-(vmid,storage,volume)
    ``first_seen_by_tuple`` lookup with a single timestamp for every
    disk. The deleted-VM surfacing pass uses this so the predates-disk
    check anchors on the *deleted incarnation's* lifetime instead of
    the shared sighting row -- which can be overwritten by a new VM
    that has reused the same VMID and would otherwise wrongly mark
    every snapshot as predating the deleted VM's disks.
    """
    if disk_first_seen_override is not None and disk_first_seen_override.tzinfo is None:
        disk_first_seen_override = disk_first_seen_override.replace(tzinfo=timezone.utc)
    disks: list[VmDisk] = []
    snap_union: list[VmSnapshot] = []
    snap_by_name: dict[str, VmSnapshot] = {}
    mapped_any = False
    for d in disks_raw:
        cid_vol = storage_index.get(d["storage"])
        pv = None
        pcid = None
        if cid_vol:
            pcid, pv = cid_vol
            mapped_any = True
            disk_tuple = (vmid, d["storage"], d["volume"])
            if disk_first_seen_override is not None:
                disk_first_seen = disk_first_seen_override
                allow_predates = True
            else:
                disk_first_seen = first_seen_by_tuple.get(disk_tuple)
                # SQLite roundtrips DateTime as naive; assume UTC for compares.
                if disk_first_seen is not None and disk_first_seen.tzinfo is None:
                    disk_first_seen = disk_first_seen.replace(tzinfo=timezone.utc)
                # Suppress predates check for disks first seen during this
                # same request (cold-start safety).
                allow_predates = disk_tuple not in new_tuples_this_call
            for s in await get_snaps(pcid, pv):
                nm = s.get("name")
                if not nm:
                    continue
                # Flag snapshots taken before this disk was first seen:
                # they cannot contain its LV.
                created_raw = s.get("created")
                predates = False
                if (
                    allow_predates
                    and created_raw is not None
                    and disk_first_seen is not None
                ):
                    try:
                        snap_dt = datetime.fromtimestamp(
                            float(created_raw) / 1000.0, tz=timezone.utc
                        )
                        if snap_dt < disk_first_seen:
                            predates = True
                    except (OverflowError, OSError, ValueError, TypeError):
                        pass
                existing = snap_by_name.get(nm)
                if existing is None:
                    vs = VmSnapshot(
                        name=nm,
                        source_volume=s.get("source") or pv,
                        created=_format_created(created_raw),
                        provisioned=s.get("provisioned"),
                        destroyed=bool(s.get("destroyed")),
                        predates_disk=predates,
                    )
                    snap_by_name[nm] = vs
                    snap_union.append(vs)
                elif predates and not existing.predates_disk:
                    existing.predates_disk = True
        reason = None
        if not cid_vol:
            reason = unmapped_reason_by_storage.get(
                d["storage"],
                f"storage '{d['storage']}' is not backed by any configured "
                f"Pure array (or is not an LVM-on-Pure storage)",
            )
        disks.append(
            VmDisk(
                key=d["key"],
                storage=d["storage"],
                volume=d["volume"],
                size=d["size"],
                media=d.get("media", ""),
                pure_volume=pv,
                pure_connection_id=pcid,
                unmapped_reason=reason,
            )
        )
    return (
        VmNode(
            vmid=vmid, name=name, node=node, status=status,
            disks=disks, snapshots=snap_union, deleted=deleted,
            remembered_vm_id=remembered_vm_id,
        ),
        mapped_any,
    )


@router.get("/{proxmox_id}/tree", response_model=InventoryTree)
async def get_tree(proxmox_id: int, session: SessionDep, _: UserDep) -> InventoryTree:
    ctx = await load_proxmox_context(session, proxmox_id)
    if not ctx.ssh:
        raise HTTPException(400, "Proxmox connection has no SSH credential configured")

    # Only consider Pure arrays linked to this Proxmox cluster.
    pure_by_id: dict[int, PureService] = ctx.pure_by_id
    if not pure_by_id:
        raise HTTPException(
            400, "No Pure FlashArrays are linked to this Proxmox cluster"
        )

    report = await build_mapping_report(
        ctx.proxmox, pure_by_id, ctx.ssh, ssh_host_suffix=ctx.node_ssh_suffix
    )
    # Index: storage -> (pure_connection_id, pure_volume)
    storage_index: dict[str, tuple[int, str]] = {
        m.storage: (m.pure_connection_id, m.pure_volume) for m in report.mappings
    }
    # Index: storage -> reason (for unmapped storages)
    unmapped_reason_by_storage: dict[str, str] = {
        u.storage: u.reason for u in report.unmapped
    }

    # Snapshot cache keyed by (pure_conn_id, volume_name)
    snap_cache: dict[tuple[int, str], list[dict[str, Any]]] = {}

    async def get_snaps(cid: int, vol: str) -> list[dict[str, Any]]:
        key = (cid, vol)
        if key not in snap_cache:
            snap_cache[key] = await pure_by_id[cid].list_volume_snapshots(vol)
        return snap_cache[key]

    # Load existing disk sightings for this Proxmox connection so we can
    # compare snapshot timestamps to when each disk was first seen.
    sighting_rows = (
        await session.execute(
            select(VmDiskSighting).where(
                VmDiskSighting.proxmox_connection_id == proxmox_id
            )
        )
    ).scalars().all()
    first_seen_by_tuple: dict[tuple[int, str, str], datetime] = {
        (r.vmid, r.storage, r.volume): r.first_seen_at for r in sighting_rows
    }

    now = datetime.now(timezone.utc)
    new_sightings: list[VmDiskSighting] = []
    # Tuples whose sighting was first created during THIS request. We cannot
    # honestly claim an older snapshot "predates" a disk we are only seeing
    # for the first time right now, so the predates flag is suppressed for
    # these on the current response -- unless we can recover an authoritative
    # Proxmox qmcreate timestamp below, in which case the tuple is removed
    # from this set and treated like a persisted sighting.
    new_tuples_this_call: set[tuple[int, str, str]] = set()
    # Sighting rows whose first_seen_at we have rewound to a Proxmox create
    # event during this request; flushed once after the main loop.
    updated_sightings: list[VmDiskSighting] = []
    sighting_by_tuple: dict[tuple[int, str, str], VmDiskSighting] = {
        (r.vmid, r.storage, r.volume): r for r in sighting_rows
    }

    vms_raw = await ctx.proxmox.list_all_vms()

    # Look up Proxmox qmcreate events, one batch per node, so cold-start
    # sightings can be backdated to the actual VM creation time instead of
    # "now". Task retention is cluster-configurable; missing tasks just
    # leave the sighting alone.
    vm_create_time: dict[int, datetime] = {}
    seen_nodes = {v.get("node", "") for v in vms_raw if v.get("node")}
    for node_name in seen_nodes:
        try:
            tasks = await ctx.proxmox.list_node_tasks(
                node_name, typefilter="qmcreate", limit=1000
            )
        except Exception:
            tasks = []
        for t in tasks:
            try:
                tvmid = int(t.get("id") or 0)
            except (TypeError, ValueError):
                continue
            starttime = t.get("starttime")
            if not tvmid or not starttime:
                continue
            # VMIDs are reused after destroy+recreate, and failed
            # qmcreate attempts do not identify the current VM. Only
            # successful creations count, and we pick the latest one
            # so the timestamp reflects the currently-live VM.
            if (t.get("status") or "").strip() != "OK":
                continue
            try:
                t_dt = datetime.fromtimestamp(float(starttime), tz=timezone.utc)
            except (OverflowError, OSError, ValueError, TypeError):
                continue
            existing = vm_create_time.get(tvmid)
            if existing is None or t_dt > existing:
                vm_create_time[tvmid] = t_dt

    # Load remembered-VM rows up-front so we can both upsert the live ones
    # and identify deleted-but-still-snapshotted VMs in a single pass.
    remembered_rows = (
        await session.execute(
            select(RememberedVm).where(
                RememberedVm.proxmox_connection_id == proxmox_id
            )
        )
    ).scalars().all()
    # Multiple incarnations of the same VMID can coexist (different
    # ``vm_create_time``) so group rows by VMID instead of keying solely
    # by VMID -- otherwise the second incarnation would silently
    # overwrite or hide the first.
    remembered_by_vmid: dict[int, list[RememberedVm]] = {}
    for r in remembered_rows:
        remembered_by_vmid.setdefault(r.vmid, []).append(r)
    new_remembered: list[RememberedVm] = []
    # ``(vmid, vm_create_time)`` keys observed live during this refresh.
    # The deleted-VM surfacing pass below skips remembered rows whose key
    # is in this set.
    live_keys: set[tuple[int, datetime | None]] = set()

    vm_nodes: list[VmNode] = []
    unmapped = 0
    for v in vms_raw:
        vmid = int(v.get("vmid"))
        node = v.get("node", "")
        name = v.get("name") or f"vm-{vmid}"
        status = v.get("status", "unknown")
        try:
            cfg = await ctx.proxmox.get_vm_config(node, vmid)
        except Exception:
            cfg = {}
        disks_raw = extract_vm_disks(cfg)
        # Best authoritative timestamp for this VM's existence: prefer the
        # Proxmox qmcreate task over "now" for new tuples, and realign
        # previously stored first_seen_at values whenever the latest
        # successful qmcreate differs (e.g. VMID reuse after destroy,
        # or cold-start fallback to "now" before tasks were available).
        create_dt = vm_create_time.get(vmid)
        # Persist the latest successfully-fetched config for this VM so a
        # subsequent destroy in Proxmox doesn't lose the data needed to
        # restore from existing Pure snapshots.
        if cfg:
            cfg_text = json.dumps(cfg, default=str, sort_keys=True)
            candidates = remembered_by_vmid.get(vmid, [])
            mem: RememberedVm | None = None
            # Exact match on the create-time identifier.
            for c in candidates:
                if _create_times_equal(c.vm_create_time, create_dt):
                    mem = c
                    break
            # No exact match but we now know the create time and there is
            # exactly one legacy NULL-time row -- adopt it as a backfill
            # so we don't fork into a second remembered row at the moment
            # we first learn the create time. Only do this when the
            # qmcreate predates the row's ``last_seen_at``: a creation
            # event newer than the last refresh means this is a brand-new
            # VM that has reused a deleted VM's VMID, and adopting would
            # silently overwrite the deleted VM's remembered config.
            if mem is None and create_dt is not None:
                legacy = [c for c in candidates if c.vm_create_time is None]
                if len(legacy) == 1:
                    candidate = legacy[0]
                    last_seen = candidate.last_seen_at
                    if last_seen is not None and last_seen.tzinfo is None:
                        last_seen = last_seen.replace(tzinfo=timezone.utc)
                    if last_seen is None or create_dt <= last_seen:
                        mem = candidate
                        mem.vm_create_time = create_dt
            if mem is None:
                mem = RememberedVm(
                    proxmox_connection_id=proxmox_id,
                    vmid=vmid,
                    name=name,
                    node=node,
                    last_status=status,
                    config_json=cfg_text,
                    last_seen_at=now,
                    vm_create_time=create_dt,
                )
                new_remembered.append(mem)
                candidates.append(mem)
                remembered_by_vmid[vmid] = candidates
            else:
                mem.name = name
                mem.node = node
                mem.last_status = status
                mem.config_json = cfg_text
                mem.last_seen_at = now
            live_keys.add((vmid, mem.vm_create_time))
        else:
            # No live config available: we can't pin to a specific
            # incarnation, so suppress every remembered row for this
            # VMID instead of falsely listing them as deleted while the
            # VM still exists in Proxmox.
            live_keys.add((vmid, create_dt))
            for c in remembered_by_vmid.get(vmid, []):
                live_keys.add((vmid, c.vm_create_time))
        # Upsert a sighting for each disk we currently observe.
        for d in disks_raw:
            key_tuple = (vmid, d["storage"], d["volume"])
            if key_tuple not in first_seen_by_tuple:
                stamp = create_dt if create_dt is not None else now
                first_seen_by_tuple[key_tuple] = stamp
                row = VmDiskSighting(
                    proxmox_connection_id=proxmox_id,
                    vmid=vmid,
                    storage=d["storage"],
                    volume=d["volume"],
                    first_seen_at=stamp,
                )
                new_sightings.append(row)
                sighting_by_tuple[key_tuple] = row
                # Only treat as cold-start (suppress predates) when we had
                # to fall back to "now"; an authoritative create time is
                # as good as a persisted sighting.
                if create_dt is None:
                    new_tuples_this_call.add(key_tuple)
            elif create_dt is not None:
                existing_fs = first_seen_by_tuple[key_tuple]
                if existing_fs.tzinfo is None:
                    existing_fs = existing_fs.replace(tzinfo=timezone.utc)
                if create_dt != existing_fs:
                    first_seen_by_tuple[key_tuple] = create_dt
                    row = sighting_by_tuple.get(key_tuple)
                    if row is not None:
                        row.first_seen_at = create_dt
                        updated_sightings.append(row)
        node_obj, mapped = await _build_vm_node(
            vmid=vmid, name=name, node=node, status=status,
            disks_raw=disks_raw, deleted=False,
            storage_index=storage_index,
            unmapped_reason_by_storage=unmapped_reason_by_storage,
            first_seen_by_tuple=first_seen_by_tuple,
            new_tuples_this_call=new_tuples_this_call,
            get_snaps=get_snaps,
        )
        if not mapped:
            unmapped += 1
        vm_nodes.append(node_obj)

    # Surface VMs that exist in remembered_vms but whose specific
    # incarnation -- (vmid, vm_create_time) -- was not observed live
    # this refresh, as long as at least one Pure snapshot of their disks
    # still exists. Matching on the create-time tuple instead of just
    # the VMID lets a deleted VM remain in the tree even after a new VM
    # has reused its VMID (e.g. via a same-id ``new_vm`` restore).
    for mem in remembered_rows:
        if (mem.vmid, mem.vm_create_time) in live_keys:
            continue
        try:
            cfg = json.loads(mem.config_json or "{}") or {}
        except (TypeError, ValueError):
            cfg = {}
        if not cfg:
            continue
        disks_raw = extract_vm_disks(cfg)
        if not disks_raw:
            continue
        # Show the last-seen runtime status (running/stopped/...) rather
        # than re-using "deleted" as the status. The frontend already
        # renders a separate "deleted" pill when ``deleted=True`` and we
        # don't want both pills to say the same thing.
        # Anchor the predates-disk check to this incarnation's own
        # creation/last-seen time. ``vm_disk_sightings`` is keyed only
        # by (vmid, storage, volume), so once a new VM reuses the
        # VMID it overwrites the sighting and the live VM's disk
        # birthdate would otherwise leak into the deleted view --
        # making every legitimate snapshot look like it predates the
        # deleted VM's disks.
        disk_ref = mem.vm_create_time or mem.last_seen_at
        node_obj, _mapped = await _build_vm_node(
            vmid=mem.vmid, name=mem.name or f"vm-{mem.vmid}",
            node=mem.node or "", status=mem.last_status or "unknown",
            disks_raw=disks_raw, deleted=True,
            storage_index=storage_index,
            unmapped_reason_by_storage=unmapped_reason_by_storage,
            first_seen_by_tuple=first_seen_by_tuple,
            new_tuples_this_call=new_tuples_this_call,
            get_snaps=get_snaps,
            remembered_vm_id=mem.id,
            disk_first_seen_override=disk_ref,
        )
        if not node_obj.snapshots:
            # No snapshots survive on Pure -> nothing to restore from,
            # so don't show this remembered VM in the tree.
            continue
        vm_nodes.append(node_obj)

    if new_sightings:
        session.add_all(new_sightings)
    if new_remembered:
        session.add_all(new_remembered)
    if new_sightings or updated_sightings or new_remembered or remembered_rows:
        # remembered_rows already attached to session may have been mutated
        # in-place above; commit covers both new inserts and updates.
        await session.commit()

    # Cluster-wide LVM storages a restore can target. Restricted to
    # ``lvm``/``lvmthin`` because the runner allocates raw LVs and copies
    # via xcopy/dd; other storage types (NFS/dir/zfs) cannot accept that.
    storage_cfgs = await ctx.proxmox.list_storage_configs()
    inv_storages: list[InventoryStorage] = []
    for s in storage_cfgs:
        stype = s.get("type") or ""
        if stype not in ("lvm", "lvmthin"):
            continue
        sid = s.get("storage") or ""
        vg = s.get("vgname") or ""
        if not sid or not vg:
            continue
        pcid = None
        idx = storage_index.get(sid)
        if idx is not None:
            pcid = idx[0]
        inv_storages.append(
            InventoryStorage(storage=sid, type=stype, vg=vg, pure_connection_id=pcid)
        )

    return InventoryTree(
        proxmox_connection_id=proxmox_id,
        vms=sorted(vm_nodes, key=lambda x: x.vmid),
        unmapped_vm_count=unmapped,
        storages=sorted(inv_storages, key=lambda s: s.storage),
        unmapped_storages=[
            UnmappedStorage(
                storage=u.storage, vg=u.vg, node=u.node,
                pv_device=u.pv_device, wwn=u.wwn, reason=u.reason,
            )
            for u in report.unmapped
        ],
        node_errors=report.node_errors,
    )


class SnapshotCreateIn(BaseModel):
    pure_connection_id: int
    volume: str
    suffix: str | None = None


class SnapshotCreateOut(BaseModel):
    name: str


@router.post("/snapshots", response_model=SnapshotCreateOut)
async def create_snapshot(
    payload: SnapshotCreateIn, session: SessionDep, _: UserDep
) -> SnapshotCreateOut:
    row = await session.get(PureConnection, payload.pure_connection_id)
    if not row:
        raise HTTPException(404, "pure connection not found")
    pure = PureService.from_model(row)
    res = await pure.create_volume_snapshot(payload.volume, payload.suffix)
    name = res.get("name")
    if not name:
        raise HTTPException(500, "snapshot creation returned no name")
    return SnapshotCreateOut(name=name)
