"""Thin wrapper over proxmoxer.

All blocking proxmoxer calls are dispatched to a thread pool so they don't block
the event loop.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from proxmoxer import ProxmoxAPI

from app.models.connection import ProxmoxConnection
from app.services.crypto import decrypt


@dataclass
class ProxmoxService:
    client: ProxmoxAPI

    @classmethod
    def from_model(cls, row: ProxmoxConnection) -> "ProxmoxService":
        secret = decrypt(row.secret_enc)
        kwargs: dict[str, Any] = {
            "host": row.host,
            "port": row.port,
            "verify_ssl": row.verify_ssl,
            "user": row.username,
        }
        if row.auth_mode == "token":
            if not row.token_name:
                raise ValueError("token_name is required for token auth")
            kwargs["token_name"] = row.token_name
            kwargs["token_value"] = secret
        else:
            kwargs["password"] = secret
        client = ProxmoxAPI(**kwargs)
        return cls(client=client)

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def get_version(self) -> str:
        v = await self._run(lambda: self.client.version.get())
        return v.get("version", "unknown")

    async def list_nodes(self) -> list[dict[str, Any]]:
        return await self._run(lambda: self.client.nodes.get())

    async def list_vms(self, node: str) -> list[dict[str, Any]]:
        return await self._run(lambda: self.client.nodes(node).qemu.get())

    async def list_all_vms(self) -> list[dict[str, Any]]:
        """Return all cluster VMs via /cluster/resources?type=vm."""
        return await self._run(
            lambda: self.client.cluster.resources.get(type="vm")
        )

    async def list_storages(self, node: str) -> list[dict[str, Any]]:
        return await self._run(lambda: self.client.nodes(node).storage.get())

    async def list_node_tasks(
        self,
        node: str,
        *,
        typefilter: str | None = None,
        vmid: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent tasks on ``node``; supports Proxmox typefilter/vmid."""
        params: dict[str, Any] = {}
        if typefilter:
            params["typefilter"] = typefilter
        if vmid is not None:
            params["vmid"] = vmid
        if limit is not None:
            params["limit"] = limit
        return await self._run(
            lambda: self.client.nodes(node).tasks.get(**params)
        )

    async def list_storage_configs(self) -> list[dict[str, Any]]:
        """Cluster-wide storage config (/storage) with full fields like vgname."""
        return await self._run(lambda: self.client.storage.get())

    async def get_storage_config(self, storage: str) -> dict[str, Any]:
        return await self._run(lambda: self.client.storage(storage).get())

    async def get_vm_config(self, node: str, vmid: int) -> dict[str, Any]:
        return await self._run(
            lambda: self.client.nodes(node).qemu(vmid).config.get()
        )

    async def vm_status(self, node: str, vmid: int) -> dict[str, Any]:
        return await self._run(
            lambda: self.client.nodes(node).qemu(vmid).status.current.get()
        )

    async def vm_stop(self, node: str, vmid: int) -> str:
        return await self._run(
            lambda: self.client.nodes(node).qemu(vmid).status.stop.post()
        )

    async def vm_shutdown(self, node: str, vmid: int, timeout: int = 120) -> str:
        return await self._run(
            lambda: self.client.nodes(node).qemu(vmid).status.shutdown.post(
                timeout=timeout
            )
        )

    async def vm_start(self, node: str, vmid: int) -> str:
        return await self._run(
            lambda: self.client.nodes(node).qemu(vmid).status.start.post()
        )

    async def set_vm_config(self, node: str, vmid: int, **kwargs) -> Any:
        return await self._run(
            lambda: self.client.nodes(node).qemu(vmid).config.set(**kwargs)
        )

    async def next_vmid(self) -> int:
        res = await self._run(lambda: self.client.cluster.nextid.get())
        return int(res)

    async def create_vm(self, node: str, vmid: int, **kwargs) -> Any:
        return await self._run(
            lambda: self.client.nodes(node).qemu.create(vmid=vmid, **kwargs)
        )

    async def allocate_disk(
        self, node: str, storage: str, vmid: int, filename: str, size: str
    ) -> dict[str, Any]:
        """Allocate a new LV in an LVM storage (size like '32G')."""
        return await self._run(
            lambda: self.client.nodes(node).storage(storage).content.post(
                vmid=vmid, filename=filename, size=size
            )
        )

    async def delete_volume(self, node: str, storage: str, volid: str) -> Any:
        return await self._run(
            lambda: self.client.nodes(node).storage(storage).content(volid).delete()
        )
