from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from fastapi import Depends

from app.api.deps import SessionDep, UserDep, require_admin
from app.db import SessionLocal
from app.models.audit import RestoreJob
from app.models.inventory import RememberedVm, VmDiskSighting
from app.services.context import load_proxmox_context
from app.services.mapping import build_mapping_report, extract_vm_disks
from app.services.restore import RestoreOptions, RestoreRunner

router = APIRouter(prefix="/restore", tags=["restore"])


class RestoreRequest(BaseModel):
    kind: Literal["overwrite", "new_vm"]
    proxmox_connection_id: int
    node: str
    source_vmid: int
    # Proxmox storage id that backs the VM's disks (e.g. "local-lvm").
    # The backend resolves it to the underlying LVM VG name.
    source_storage: str
    # Optional destination storage for new_vm restores; defaults to
    # source_storage. Must be an LVM/LVM-thin storage. Overwrite restores
    # always land on the existing VM's storage and reject any mismatch.
    dest_storage: str | None = None
    snapshot_name: str  # Pure snapshot name, e.g. "vol.snap"
    options: RestoreOptions = RestoreOptions()
    # ``remembered_vms.id`` for restores from a deleted VM. VMIDs are
    # reused, so when several remembered incarnations share a VMID this
    # pin selects the exact one the user picked in the inventory tree.
    # Ignored when the source VM is still alive in Proxmox.
    remembered_vm_id: int | None = None


class RestoreJobOut(BaseModel):
    id: int
    kind: str
    status: str
    source_vmid: int
    source_node: str
    target_vmid: int | None
    target_node: str | None
    snapshot_ref: str
    error: str | None
    created_at: datetime
    updated_at: datetime


class RestoreJobDetail(RestoreJobOut):
    log: str
    options_json: str


def _to_out(job: RestoreJob) -> RestoreJobOut:
    return RestoreJobOut(
        id=job.id,
        kind=job.kind,
        status=job.status,
        source_vmid=job.source_vmid,
        source_node=job.source_node,
        target_vmid=job.target_vmid,
        target_node=job.target_node,
        snapshot_ref=job.snapshot_ref,
        error=job.error,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


async def _load_source_vm_config(
    session, ctx, payload: "RestoreRequest"
) -> tuple[dict[str, Any], bool]:
    """Return (config, deleted) for the source VM.

    Tries the live Proxmox ``qm config`` first and falls back to the
    ``remembered_vms`` row recorded by the inventory refresh when the VM
    has been destroyed. Raises HTTPException 404 if neither is available.
    """
    try:
        cfg = await ctx.proxmox.get_vm_config(payload.node, payload.source_vmid)
        if cfg:
            return cfg, False
    except Exception:
        cfg = {}
    # Prefer the explicit remembered_vm_id when the caller supplied one
    # (the inventory tree pins each deleted VM to a specific row id), so
    # restores stay tied to the incarnation the user picked even if the
    # same VMID has multiple remembered rows.
    mem: RememberedVm | None = None
    if payload.remembered_vm_id is not None:
        mem = await session.get(RememberedVm, payload.remembered_vm_id)
        if mem is not None and (
            mem.proxmox_connection_id != payload.proxmox_connection_id
            or mem.vmid != payload.source_vmid
        ):
            # The pinned row belongs to a different connection/VMID; treat
            # as missing rather than restoring the wrong VM.
            mem = None
    if mem is None:
        # Fallback: pick the most recently observed remembered row. With
        # the v2 schema there can be more than one row per VMID, but the
        # latest is the safest default for callers that haven't been
        # updated to pass remembered_vm_id yet.
        mem = (
            await session.execute(
                select(RememberedVm)
                .where(
                    RememberedVm.proxmox_connection_id == payload.proxmox_connection_id,
                    RememberedVm.vmid == payload.source_vmid,
                )
                .order_by(RememberedVm.last_seen_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if mem is None or not mem.config_json:
        raise HTTPException(
            404,
            f"VM {payload.source_vmid} is not present on Proxmox and has no "
            f"remembered configuration; cannot restore.",
        )
    try:
        remembered = json.loads(mem.config_json) or {}
    except (TypeError, ValueError):
        remembered = {}
    if not remembered:
        raise HTTPException(
            404,
            f"VM {payload.source_vmid} has no usable remembered configuration; "
            f"cannot restore.",
        )
    return remembered, True


async def _reject_if_snapshot_predates_disk(
    session, ctx, payload: "RestoreRequest", report, cfg: dict[str, Any]
) -> None:
    """Refuse restores from a snapshot older than the source VM's disks.

    Mirrors the predates-disk inventory flag: if the Pure snapshot was
    taken before the current VM's disk was first observed (derived from
    the latest qmcreate task on Proxmox), the snapshot cannot contain
    the disk's LV and the restore would fail deep inside stage_snapshot.

    ``report`` is the pre-built mapping report so callers can avoid
    rebuilding it when several pre-flight checks need it back to back.
    ``cfg`` is the source VM config (live or remembered) loaded by the
    caller.
    """
    disks_raw = extract_vm_disks(cfg)
    if not disks_raw:
        return

    sightings = (
        await session.execute(
            select(VmDiskSighting).where(
                VmDiskSighting.proxmox_connection_id == payload.proxmox_connection_id,
                VmDiskSighting.vmid == payload.source_vmid,
            )
        )
    ).scalars().all()
    first_seen_by_vol: dict[tuple[str, str], datetime] = {}
    for r in sightings:
        fs = r.first_seen_at
        if fs is not None and fs.tzinfo is None:
            fs = fs.replace(tzinfo=timezone.utc)
        first_seen_by_vol[(r.storage, r.volume)] = fs  # type: ignore[assignment]

    pure_by_id = ctx.pure_by_id
    if not pure_by_id:
        return
    storage_index: dict[str, tuple[int, str]] = {}
    for m in report.mappings:
        storage_index[m.storage] = (m.pure_connection_id, m.pure_volume)

    for d in disks_raw:
        first_seen = first_seen_by_vol.get((d["storage"], d["volume"]))
        if first_seen is None:
            continue
        cid_vol = storage_index.get(d["storage"])
        if not cid_vol:
            continue
        pcid, pv = cid_vol
        pure = pure_by_id.get(pcid)
        if pure is None:
            continue
        try:
            snaps = await pure.list_volume_snapshots(pv)
        except Exception:
            continue
        snap = next((s for s in snaps if s.get("name") == payload.snapshot_name), None)
        if not snap:
            continue
        created_raw = snap.get("created")
        if created_raw is None:
            continue
        try:
            snap_dt = datetime.fromtimestamp(
                float(created_raw) / 1000.0, tz=timezone.utc
            )
        except (OverflowError, OSError, ValueError, TypeError):
            continue
        if snap_dt < first_seen:
            raise HTTPException(
                409,
                f"Snapshot {payload.snapshot_name!r} was taken at "
                f"{snap_dt.isoformat()} but disk {d['volume']!r} on VM "
                f"{payload.source_vmid} was first observed at "
                f"{first_seen.isoformat()}; the snapshot predates this disk "
                f"and cannot contain its LV. Refusing restore.",
            )


async def _resolve_target_for_storage(ctx, source_storage: str, report):
    """Find the Pure target whose volume backs ``source_storage``.

    ``report`` is the pre-built mapping report; callers reuse one report
    across pre-flight checks to avoid the SSH+Pure round-trips required
    to build it.
    """
    for m in report.mappings:
        if m.storage == source_storage:
            for tgt in ctx.pure_targets:
                if tgt.connection_id == m.pure_connection_id:
                    return tgt
    raise HTTPException(
        400,
        f"Storage {source_storage!r} could not be mapped to any Pure array "
        f"linked to this Proxmox cluster",
    )


@router.post("", response_model=RestoreJobOut, dependencies=[Depends(require_admin)])
async def start_restore(
    payload: RestoreRequest, session: SessionDep
) -> RestoreJobOut:
    ctx = await load_proxmox_context(session, payload.proxmox_connection_id)
    if not ctx.ssh or not ctx.pure_targets:
        raise HTTPException(
            400,
            "Proxmox connection must have an SSH credential and at least one "
            "Pure FlashArray linked.",
        )

    # One mapping report covers both pre-flight checks (predates + target
    # resolution). Building it twice doubles the SSH+Pure latency the user
    # waits on with the modal still showing "Starting...".
    report = await build_mapping_report(
        ctx.proxmox, ctx.pure_by_id, ctx.ssh, ssh_host_suffix=ctx.node_ssh_suffix
    )

    src_cfg, deleted = await _load_source_vm_config(session, ctx, payload)
    if deleted and payload.kind == "overwrite":
        raise HTTPException(
            409,
            f"VM {payload.source_vmid} is no longer present on Proxmox; "
            f"only 'Create new VM' restores are possible from its remembered "
            f"configuration.",
        )

    await _reject_if_snapshot_predates_disk(session, ctx, payload, report, src_cfg)

    target = await _resolve_target_for_storage(ctx, payload.source_storage, report)

    # Validate dest_storage early so the user gets immediate feedback
    # (instead of failing mid-flow once a Pure clone has already been
    # made). Overwrite must land on the existing VM's storage; new_vm
    # may use any LVM storage on the cluster.
    dest_storage = payload.dest_storage or payload.source_storage
    if payload.kind == "overwrite" and dest_storage != payload.source_storage:
        raise HTTPException(
            400,
            "Overwrite restores must land on the VM's existing storage; "
            "use 'Create new VM' to restore to a different storage.",
        )
    if dest_storage != payload.source_storage:
        try:
            dest_cfg = await ctx.proxmox.get_storage_config(dest_storage)
        except Exception as e:
            raise HTTPException(400, f"Destination storage {dest_storage!r} not found: {e}")
        if (dest_cfg.get("type") or "") not in ("lvm", "lvmthin"):
            raise HTTPException(
                400,
                f"Destination storage {dest_storage!r} must be LVM or LVM-thin "
                f"(got type={dest_cfg.get('type')!r})",
            )
        if not dest_cfg.get("vgname"):
            raise HTTPException(
                400, f"Destination storage {dest_storage!r} has no vgname"
            )

    job = RestoreJob(
        kind=payload.kind,
        status="pending",
        source_vmid=payload.source_vmid,
        source_node=payload.node,
        pure_connection_id=target.connection_id,
        proxmox_connection_id=ctx.row.id,
        snapshot_ref=payload.snapshot_name,
        options_json=json.dumps(payload.options.model_dump()),
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)

    asyncio.create_task(_run_job(job.id, payload))
    return _to_out(job)


@router.get("", response_model=list[RestoreJobOut])
async def list_jobs(session: SessionDep, _: UserDep) -> list[RestoreJobOut]:
    rows = (
        await session.execute(
            select(RestoreJob).order_by(RestoreJob.id.desc()).limit(200)
        )
    ).scalars().all()
    return [_to_out(r) for r in rows]


@router.get("/{job_id}", response_model=RestoreJobDetail)
async def get_job(job_id: int, session: SessionDep, _: UserDep) -> RestoreJobDetail:
    row = await session.get(RestoreJob, job_id)
    if not row:
        raise HTTPException(404, "not found")
    base = _to_out(row)
    return RestoreJobDetail(
        **base.model_dump(), log=row.log or "", options_json=row.options_json or "{}"
    )


async def _flush_logs_periodically(
    job_id: int, runner: RestoreRunner, stop_event: asyncio.Event
) -> None:
    """Persist ``runner.logs`` to ``restore_jobs.log`` while the flow runs.

    Uses its own session so it doesn't race with the orchestration session.
    Polls for changes every second and writes only when the buffer grew.
    """
    last_len = 0
    async with SessionLocal() as session:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            cur_len = len(runner.logs)
            if cur_len == last_len:
                continue
            last_len = cur_len
            try:
                row = await session.get(RestoreJob, job_id)
                if row is None:
                    continue
                row.log = "\n".join(runner.logs)
                await session.commit()
            except Exception:
                # Don't let a transient flush error kill the job.
                await session.rollback()


async def _run_job(job_id: int, req: RestoreRequest) -> None:
    """Runs in a detached task. Owns its own DB session."""
    async with SessionLocal() as session:
        job = await session.get(RestoreJob, job_id)
        if not job:
            return
        job.status = "running"
        await session.commit()

        runner: RestoreRunner | None = None
        flush_task: asyncio.Task[None] | None = None
        stop_event = asyncio.Event()
        try:
            ctx = await load_proxmox_context(session, req.proxmox_connection_id)
            if not ctx.ssh or not ctx.pure_targets:
                raise RuntimeError("missing ssh/pure bindings")

            report = await build_mapping_report(
                ctx.proxmox, ctx.pure_by_id, ctx.ssh,
                ssh_host_suffix=ctx.node_ssh_suffix,
            )
            target = await _resolve_target_for_storage(
                ctx, req.source_storage, report
            )
            # Re-resolve source config in this background session: the live
            # VM may have been deleted between the API call and now, in
            # which case the remembered_vms row is the only source of truth.
            src_cfg, _deleted = await _load_source_vm_config(session, ctx, req)

            runner = RestoreRunner(
                proxmox=ctx.proxmox,
                pure=target.service,
                ssh=ctx.ssh,
                pure_host_group=target.host_group,
                ssh_host_suffix=ctx.node_ssh_suffix,
            )
            flush_task = asyncio.create_task(
                _flush_logs_periodically(job_id, runner, stop_event)
            )

            # Resolve storage id -> underlying LVM VG name.
            storage_cfg = await ctx.proxmox.get_storage_config(req.source_storage)
            source_vg = storage_cfg.get("vgname")
            if not source_vg:
                raise RuntimeError(
                    f"Proxmox storage {req.source_storage!r} is not LVM "
                    f"(no vgname in config)"
                )

            # Destination resolution for new_vm: same array as source =>
            # native xcopy/NVMe Copy; otherwise force dd. Overwrite is
            # already constrained to source_storage by start_restore.
            dest_storage = req.dest_storage or req.source_storage
            dest_vg = source_vg
            cross_array = False
            if dest_storage != req.source_storage:
                dest_cfg = await ctx.proxmox.get_storage_config(dest_storage)
                dest_vg = dest_cfg.get("vgname") or ""
                if not dest_vg:
                    raise RuntimeError(
                        f"Destination storage {dest_storage!r} has no vgname"
                    )
                dest_target = next(
                    (m for m in report.mappings if m.storage == dest_storage),
                    None,
                )
                cross_array = (
                    dest_target is None
                    or dest_target.pure_connection_id != target.connection_id
                )

            if req.kind == "overwrite":
                result = await runner.overwrite_flow(
                    node=req.node,
                    vmid=req.source_vmid,
                    source_vg=source_vg,
                    snapshot_name=req.snapshot_name,
                    options=req.options,
                )
            else:
                result = await runner.new_vm_flow(
                    node=req.node,
                    source_vmid=req.source_vmid,
                    source_vg=source_vg,
                    source_storage=req.source_storage,
                    snapshot_name=req.snapshot_name,
                    options=req.options,
                    dest_storage=dest_storage,
                    dest_vg=dest_vg,
                    cross_array=cross_array,
                    src_cfg=src_cfg,
                )
            job.target_vmid = result["vmid"]
            job.target_node = req.node
            job.status = "success"
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
        finally:
            # Stop the flusher and do one final synchronous write so the
            # terminal log state is always in the DB regardless of timing.
            stop_event.set()
            if flush_task is not None:
                try:
                    await asyncio.wait_for(flush_task, timeout=5.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    flush_task.cancel()
            if runner is not None:
                job.log = "\n".join(runner.logs)
            await session.commit()
