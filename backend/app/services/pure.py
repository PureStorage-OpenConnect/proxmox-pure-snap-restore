"""Thin wrapper over py-pure-client (FlashArray 2.x REST)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from app.models.connection import PureConnection
from app.services.crypto import decrypt


def _check(resp) -> list[Any]:
    """Convert a pypureclient ValidResponse to a list of items, raising on error."""
    from pypureclient.responses import ValidResponse  # type: ignore

    if isinstance(resp, ValidResponse):
        items = getattr(resp, "items", None)
        if items is None:
            return []
        return list(items)
    # ErrorResponse path
    errors = getattr(resp, "errors", None)
    msg = "; ".join(getattr(e, "message", str(e)) for e in (errors or []))
    raise RuntimeError(f"Pure API error: {msg or resp}")


@dataclass
class PureService:
    host: str
    api_token: str
    verify_ssl: bool
    _client: Any = None

    @classmethod
    def from_model(cls, row: PureConnection) -> "PureService":
        return cls(
            host=row.host,
            api_token=decrypt(row.api_token_enc),
            verify_ssl=row.verify_ssl,
        )

    def _connect(self):
        if self._client is not None:
            return self._client
        from pypureclient import flasharray  # type: ignore

        self._client = flasharray.Client(
            target=self.host,
            api_token=self.api_token,
            verify_ssl=self.verify_ssl,
        )
        return self._client

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    # ---- info / discovery ------------------------------------------------

    async def get_array_info(self) -> str:
        c = self._connect()
        arrays = await self._run(c.get_arrays)
        items = _check(arrays)
        if not items:
            return "unknown"
        a = items[0]
        return f"{getattr(a, 'name', '?')} ({getattr(a, 'version', '?')})"

    async def list_volumes(self) -> list[dict[str, Any]]:
        c = self._connect()
        resp = await self._run(c.get_volumes)
        out = []
        for v in _check(resp):
            out.append(
                {
                    "name": getattr(v, "name", None),
                    "serial": getattr(v, "serial", None),
                    "size": getattr(v, "provisioned", None),
                    "created": getattr(v, "created", None),
                    "destroyed": getattr(v, "destroyed", False),
                }
            )
        return out

    async def list_volume_snapshots(
        self, volume_name: str | None = None
    ) -> list[dict[str, Any]]:
        c = self._connect()
        kwargs: dict[str, Any] = {}
        if volume_name:
            kwargs["source_names"] = [volume_name]
        resp = await self._run(lambda: c.get_volume_snapshots(**kwargs))
        out = []
        for s in _check(resp):
            src = getattr(s, "source", None)
            out.append(
                {
                    "name": getattr(s, "name", None),  # e.g. "vol.snap"
                    "source": getattr(src, "name", None) if src else None,
                    "created": getattr(s, "created", None),
                    "provisioned": getattr(s, "provisioned", None),
                    "destroyed": getattr(s, "destroyed", False),
                }
            )
        return out

    async def list_hosts(self) -> list[dict[str, Any]]:
        c = self._connect()
        resp = await self._run(c.get_hosts)
        return [
            {
                "name": getattr(h, "name", None),
                "iqns": list(getattr(h, "iqns", []) or []),
                "nqns": list(getattr(h, "nqns", []) or []),
                "wwns": list(getattr(h, "wwns", []) or []),
                "host_group": (
                    getattr(getattr(h, "host_group", None), "name", None)
                    if getattr(h, "host_group", None) else None
                ),
            }
            for h in _check(resp)
        ]

    async def list_host_groups(self) -> list[dict[str, Any]]:
        c = self._connect()
        resp = await self._run(c.get_host_groups)
        return [{"name": getattr(g, "name", None)} for g in _check(resp)]

    # ---- restore primitives ----------------------------------------------

    async def copy_volume_from_snapshot(
        self, new_name: str, source_snapshot: str, overwrite: bool = False
    ) -> dict[str, Any]:
        """Create a new volume from a snapshot (fast, metadata-only clone)."""
        from pypureclient.flasharray import VolumePost, Reference  # type: ignore

        c = self._connect()
        body = VolumePost(source=Reference(name=source_snapshot))
        resp = await self._run(
            lambda: c.post_volumes(names=[new_name], volume=body, overwrite=overwrite)
        )
        items = _check(resp)
        v = items[0] if items else None
        return {"name": getattr(v, "name", new_name), "serial": getattr(v, "serial", None)}

    async def delete_volume(self, name: str) -> None:
        from pypureclient.flasharray import VolumePatch  # type: ignore

        c = self._connect()
        # Destroy (soft-delete) then eradicate. The destroy step is a
        # no-op when the volume is already in the destroyed state (e.g.
        # a previous cleanup ran the patch but failed before eradicate),
        # so swallow that specific error and proceed to eradicate so
        # the volume is actually freed.
        try:
            _check(
                await self._run(
                    lambda: c.patch_volumes(
                        names=[name], volume=VolumePatch(destroyed=True)
                    )
                )
            )
        except RuntimeError as e:
            if "has been destroyed" not in str(e).lower():
                raise
        _check(await self._run(lambda: c.delete_volumes(names=[name])))

    async def connect_volume_to_hostgroup(self, volume: str, host_group: str) -> None:
        c = self._connect()
        _check(
            await self._run(
                lambda: c.post_connections(
                    host_group_names=[host_group], volume_names=[volume]
                )
            )
        )

    async def disconnect_volume_from_hostgroup(self, volume: str, host_group: str) -> None:
        c = self._connect()
        _check(
            await self._run(
                lambda: c.delete_connections(
                    host_group_names=[host_group], volume_names=[volume]
                )
            )
        )

    async def connect_volume_to_host(self, volume: str, host: str) -> None:
        c = self._connect()
        _check(
            await self._run(
                lambda: c.post_connections(host_names=[host], volume_names=[volume])
            )
        )

    async def disconnect_volume_from_host(self, volume: str, host: str) -> None:
        c = self._connect()
        _check(
            await self._run(
                lambda: c.delete_connections(host_names=[host], volume_names=[volume])
            )
        )

    async def create_volume_snapshot(
        self, volume: str, suffix: str | None = None
    ) -> dict[str, Any]:
        from pypureclient.flasharray import VolumeSnapshotPost  # type: ignore

        c = self._connect()
        body = VolumeSnapshotPost(suffix=suffix) if suffix else None
        resp = await self._run(
            lambda: c.post_volume_snapshots(source_names=[volume], volume_snapshot=body)
        )
        items = _check(resp)
        s = items[0] if items else None
        return {"name": getattr(s, "name", None)}
