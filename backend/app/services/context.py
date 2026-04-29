"""Shared helpers for loading connections + service wrappers from the DB."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.connection import ProxmoxConnection, PureConnection, SshCredential
from app.services.proxmox import ProxmoxService
from app.services.pure import PureService
from app.services.ssh import SshService


@dataclass
class PureTarget:
    """A Pure FlashArray linked to a Proxmox cluster + the host group used
    to attach restore volumes on that array for this cluster."""
    connection_id: int
    service: PureService
    host_group: str | None


@dataclass
class ProxmoxContext:
    row: ProxmoxConnection
    proxmox: ProxmoxService
    ssh: SshService | None
    # All Pure arrays linked to this Proxmox cluster.
    pure_targets: list[PureTarget] = field(default_factory=list)
    node_ssh_suffix: str | None = None

    @property
    def pure_by_id(self) -> dict[int, PureService]:
        return {t.connection_id: t.service for t in self.pure_targets}

    @property
    def host_group_by_id(self) -> dict[int, str | None]:
        return {t.connection_id: t.host_group for t in self.pure_targets}


async def load_proxmox_context(
    session: AsyncSession, proxmox_id: int
) -> ProxmoxContext:
    row = await session.get(ProxmoxConnection, proxmox_id)
    if not row:
        raise LookupError(f"Proxmox connection {proxmox_id} not found")

    ssh_row = (
        await session.get(SshCredential, row.ssh_credential_id)
        if row.ssh_credential_id
        else None
    )

    targets: list[PureTarget] = []
    for lnk in row.pure_links:
        pure_row = await session.get(PureConnection, lnk.pure_connection_id)
        if pure_row is None:
            continue
        targets.append(
            PureTarget(
                connection_id=lnk.pure_connection_id,
                service=PureService.from_model(pure_row),
                host_group=lnk.pure_host_group,
            )
        )

    return ProxmoxContext(
        row=row,
        proxmox=ProxmoxService.from_model(row),
        ssh=SshService.from_model(ssh_row) if ssh_row else None,
        pure_targets=targets,
        node_ssh_suffix=row.node_ssh_suffix,
    )
