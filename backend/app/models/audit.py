from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class RestoreJob(Base):
    __tablename__ = "restore_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # "overwrite" | "new_vm"
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # pending|running|success|failed|cancelled

    source_vmid: Mapped[int] = mapped_column(Integer)
    source_node: Mapped[str] = mapped_column(String(64))
    target_vmid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_node: Mapped[str | None] = mapped_column(String(64), nullable=True)

    pure_connection_id: Mapped[int] = mapped_column(Integer)
    proxmox_connection_id: Mapped[int] = mapped_column(Integer)
    snapshot_ref: Mapped[str] = mapped_column(String(255))  # e.g. "vol.name.snapname"

    options_json: Mapped[str] = mapped_column(Text, default="{}")
    log: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
