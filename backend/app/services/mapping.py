"""Correlate Pure FlashArray volumes with Proxmox LVM storages/VGs (1:1).

A Pure volume's `serial` (24 hex chars, e.g. F439F7C5A4AB425000BF5F99) is
embedded verbatim in whatever device identifier the Linux host sees:
  * SCSI WWN:   /dev/disk/by-id/scsi-3624a9370<serial_lower>  (mpath device)
  * NVMe path:  /dev/disk/by-id/nvme-Pure_Storage_FlashArray_<arr>_<ns>
  * NVMe NGUID: /sys/block/<dev>/wwid contains the serial
  * udevadm:    ID_SERIAL / ID_WWN / ID_WWN_WITH_EXTENSION

Strategy:
  * For each PV on a node, gather ALL identifier strings (udev + by-id).
  * Match each configured Pure volume's serial (case-insensitive) as a
    substring against the joined identifier blob.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.services.proxmox import ProxmoxService
from app.services.pure import PureService
from app.services.ssh import SshService, resolve_ssh_host


@dataclass
class NodeVgInfo:
    vg: str
    pv_device: str  # e.g. /dev/mapper/3624a9370... or /dev/nvme1n1
    ids: str  # blob of all identifier strings seen for the device (lowercased)
    wwn: str = ""  # first Pure OUI hex blob we recognised, for display only


# Pure Storage's IEEE OUI. Pure exposes both SCSI WWNs (NAA-6 prefixed with
# `3624a937`) and NVMe EUI/NGUIDs containing the same OUI `24a937`.
_PURE_HEX_RE = re.compile(r"[0-9a-f]*24a937[0-9a-f]{8,}", re.IGNORECASE)


def _first_pure_hex(text: str) -> str:
    m = _PURE_HEX_RE.search(text)
    return m.group(0).lower() if m else ""


def _nvme_eui_from_serial(serial: str) -> str:
    """Derive the NVMe namespace EUI/NGUID hex form from a Pure volume serial.

    Pure exposes the same volume identity over SCSI and NVMe but the NVMe
    namespace EUI splits the 24-hex Pure serial and inserts the Pure OUI
    (``24a937``) in the middle, prefixed with a NAA byte:

        SCSI WWN:        3624a9370 + <serial>                 (28 hex)
        NVMe EUI/NGUID:  00 + serial[:14] + 24a937 + serial[14:]  (32 hex)

    A plain substring search of ``serial`` against the host's identifier
    blob therefore matches SCSI but not NVMe. Returning the NVMe-shaped
    form lets the matcher cover both transports.
    """
    s = serial.lower()
    if len(s) != 24:
        return ""
    return s[:14] + "24a937" + s[14:]


async def collect_vg_pv_wwn(ssh: SshService, host: str) -> list[NodeVgInfo]:
    """Return list of NodeVgInfo (vg, pv_device, ids, wwn) for each PV on a node."""
    pvs = await ssh.run(
        host,
        "pvs --reportformat json -o pv_name,vg_name,pv_uuid",
        check=True,
    )
    try:
        pv_data = json.loads(pvs.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse `pvs` JSON output: {e}")

    entries: list[NodeVgInfo] = []
    for report in pv_data.get("report", []):
        for pv in report.get("pv", []):
            pv_name = pv.get("pv_name", "")
            vg_name = pv.get("vg_name", "")
            if not pv_name or not vg_name:
                continue
            ids = await _collect_device_ids(ssh, host, pv_name)
            entries.append(
                NodeVgInfo(
                    vg=vg_name,
                    pv_device=pv_name,
                    ids=ids.lower(),
                    wwn=_first_pure_hex(ids),
                )
            )
    return entries


async def _collect_device_ids(ssh: SshService, host: str, device: str) -> str:
    """Gather every stable identifier we can find for a block device.

    Returns a single concatenated string so callers can do substring matching
    against Pure volume serials.
    """
    parts: list[str] = []

    r = await ssh.run(host, f"udevadm info --query=property --name={device}")
    if r.ok:
        for line in r.stdout.splitlines():
            if line.startswith(
                ("ID_SERIAL", "ID_WWN", "ID_PATH", "DM_UUID", "DM_NAME")
            ):
                parts.append(line)

    # by-id symlinks that resolve to this device (scsi-*, wwn-*, nvme-*, dm-*).
    r2 = await ssh.run(
        host,
        "target=$(readlink -f " + device + " 2>/dev/null); "
        "for f in /dev/disk/by-id/*; do "
        "  [ \"$(readlink -f \"$f\" 2>/dev/null)\" = \"$target\" ] && echo \"$f\"; "
        "done",
    )
    if r2.ok:
        parts.append(r2.stdout)

    # sysfs wwid for NVMe (contains NGUID).
    short = device.split("/")[-1]
    r3 = await ssh.run(host, f"cat /sys/block/{short}/wwid 2>/dev/null")
    if r3.ok and r3.stdout.strip():
        parts.append(r3.stdout.strip())

    return "\n".join(parts)


@dataclass
class StorageMapping:
    storage: str  # Proxmox storage id
    node: str
    vg: str
    pv_device: str
    wwn: str
    pure_connection_id: int
    pure_volume: str  # Pure volume name
    pure_serial: str


@dataclass
class UnmappedVg:
    """A VG we saw on a node but could not link to any configured Pure volume."""
    node: str
    vg: str
    storage: str  # Proxmox storage id if known, else vg name
    pv_device: str
    wwn: str  # first Pure-OUI hex blob found (may be empty)
    reason: str


@dataclass
class MappingReport:
    mappings: list[StorageMapping] = field(default_factory=list)
    unmapped: list[UnmappedVg] = field(default_factory=list)
    node_errors: dict[str, str] = field(default_factory=dict)


async def build_storage_mapping(
    proxmox: ProxmoxService,
    pure_by_id: dict[int, PureService],
    ssh: SshService,
    ssh_host_suffix: str | None = None,
) -> list[StorageMapping]:
    """Back-compat wrapper returning only the mapped storages."""
    report = await build_mapping_report(
        proxmox, pure_by_id, ssh, ssh_host_suffix=ssh_host_suffix
    )
    return report.mappings


async def build_mapping_report(
    proxmox: ProxmoxService,
    pure_by_id: dict[int, PureService],
    ssh: SshService,
    ssh_host_suffix: str | None = None,
) -> MappingReport:
    """Build the full mapping report (matched + unmatched + node errors)."""
    # Index Pure volumes by every identifier form the host might report.
    # Each volume contributes the contiguous SCSI-form serial and, when
    # applicable, the NVMe EUI-form (which splices the Pure OUI ``24a937``
    # into the middle of the serial). Each pattern resolves to the same
    # Pure volume so substring matching works for both transports.
    pattern_to_vol: dict[str, tuple[int, str, str]] = {}
    for conn_id, pure in pure_by_id.items():
        vols = await pure.list_volumes()
        for v in vols:
            serial = (v.get("serial") or "").lower()
            if not serial:
                continue
            pattern_to_vol[serial] = (conn_id, v["name"], serial)
            nvme = _nvme_eui_from_serial(serial)
            if nvme:
                pattern_to_vol[nvme] = (conn_id, v["name"], serial)

    # Cluster-wide storage config carries vgname (node-level /storage does not).
    storages_by_vg: dict[str, str] = {}
    try:
        cluster_storages = await proxmox.list_storage_configs()
    except Exception:
        cluster_storages = []
    for s in cluster_storages:
        if s.get("type") in ("lvm", "lvmthin") and s.get("vgname"):
            storages_by_vg[s["vgname"]] = s["storage"]

    report = MappingReport()
    nodes = await proxmox.list_nodes()
    for node in nodes:
        node_name = node.get("node")
        if not node_name:
            continue
        ssh_host = resolve_ssh_host(node_name, ssh_host_suffix)
        try:
            infos = await collect_vg_pv_wwn(ssh, ssh_host)
        except Exception as e:
            report.node_errors[node_name] = f"{type(e).__name__}: {e}"
            continue
        for info in infos:
            matched: tuple[int, str, str] | None = None
            for pattern, (cid, vname, serial) in pattern_to_vol.items():
                if pattern and pattern in info.ids:
                    matched = (cid, vname, serial)
                    break
            storage = storages_by_vg.get(info.vg, info.vg)
            if matched:
                report.mappings.append(
                    StorageMapping(
                        storage=storage,
                        node=node_name,
                        vg=info.vg,
                        pv_device=info.pv_device,
                        wwn=info.wwn,
                        pure_connection_id=matched[0],
                        pure_volume=matched[1],
                        pure_serial=matched[2],
                    )
                )
            else:
                if not info.wwn:
                    reason = "no Pure identifier found on backing device"
                elif not pure_by_id:
                    reason = "no Pure connections configured"
                else:
                    reason = (
                        "backing device is on a Pure array not configured in "
                        "this app (identifier: " + info.wwn + ")"
                    )
                report.unmapped.append(
                    UnmappedVg(
                        node=node_name,
                        vg=info.vg,
                        storage=storage,
                        pv_device=info.pv_device,
                        wwn=info.wwn,
                        reason=reason,
                    )
                )
    return report


_DISK_RE = re.compile(r"^(?:(?:ide|sata|scsi|virtio|efidisk|tpmstate)\d+|unused\d+)$")


def extract_vm_disks(vm_config: dict[str, Any]) -> list[dict[str, str]]:
    """Return list of {key, storage, volume, size, media} for disks in a VM config.

    ``media`` is the value of the ``media=`` parameter in the disk line
    (e.g. ``cdrom`` for ISO mounts) or empty string for ordinary disks.
    """
    disks: list[dict[str, str]] = []
    for k, v in vm_config.items():
        if not isinstance(v, str) or not _DISK_RE.match(k):
            continue
        # Value format: "<storage>:<volume>,size=32G,media=cdrom,..."
        head = v.split(",", 1)[0]
        if ":" not in head:
            continue
        storage, volume = head.split(":", 1)
        size = ""
        media = ""
        for part in v.split(",")[1:]:
            if part.startswith("size="):
                size = part.split("=", 1)[1]
            elif part.startswith("media="):
                media = part.split("=", 1)[1]
        disks.append({
            "key": k, "storage": storage, "volume": volume,
            "size": size, "media": media,
        })
    return disks
