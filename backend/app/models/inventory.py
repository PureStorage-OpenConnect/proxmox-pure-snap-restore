from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class VmDiskSighting(Base):
    """First time a given (proxmox connection, VM, disk volume) was observed.

    Used to flag Pure snapshots that predate a disk's creation: a snapshot
    taken before a disk existed cannot contain that disk's LV, so restores
    from it would fail. The inventory endpoint upserts a row on every refresh.
    """

    __tablename__ = "vm_disk_sightings"
    __table_args__ = (
        UniqueConstraint(
            "proxmox_connection_id", "vmid", "storage", "volume",
            name="uq_vm_disk_sightings_tuple",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    proxmox_connection_id: Mapped[int] = mapped_column(Integer, index=True)
    vmid: Mapped[int] = mapped_column(Integer)
    storage: Mapped[str] = mapped_column(String(128))
    volume: Mapped[str] = mapped_column(String(255))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RememberedVm(Base):
    """Last-known config of a VM seen via /inventory/{id}/tree.

    Lets the inventory keep surfacing a VM (and its still-existing Pure
    snapshots) after the VM has been destroyed in Proxmox, and lets
    new_vm_flow restore from the stored config without a live Proxmox
    lookup. Upserted on every successful inventory refresh.

    Identity is ``(proxmox_connection_id, vmid, vm_create_time)`` rather
    than just ``(proxmox_connection_id, vmid)`` because Proxmox VMIDs are
    reused after destroy+recreate (or after a same-VMID restore). Two
    different incarnations of vmid 103 must be remembered as distinct
    rows so the older one is not silently overwritten -- otherwise the
    deleted VM disappears from the inventory tree the moment a new VM
    claims its VMID.
    """

    __tablename__ = "remembered_vms"
    __table_args__ = (
        UniqueConstraint(
            "proxmox_connection_id", "vmid", "vm_create_time",
            name="uq_remembered_vms_tuple_v2",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    proxmox_connection_id: Mapped[int] = mapped_column(Integer, index=True)
    vmid: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(255), default="")
    node: Mapped[str] = mapped_column(String(128), default="")
    last_status: Mapped[str] = mapped_column(String(32), default="")
    # Full Proxmox VM config dict (qm config output), JSON-encoded. Used
    # when the VM no longer exists in Proxmox and we need to allocate
    # disks / clone the config from cold storage.
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Latest successful Proxmox ``qmcreate`` task time for this VMID at
    # the time of the upsert; ``NULL`` when the cluster has aged the task
    # out of its retention window. SQLite treats each NULL as distinct in
    # a UNIQUE constraint, so multiple legacy rows can coexist; the
    # upsert path backfills a single NULL row when an authoritative
    # create time becomes known later.
    vm_create_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
