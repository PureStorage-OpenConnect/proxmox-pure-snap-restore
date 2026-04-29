"""Restore orchestration.

Two flows, sharing a common "stage and clone" phase:

  stage_snapshot():
    1. On the Pure array, create a temp volume from the selected snapshot
       (`<source>-restoreXXXX`). 1-sec metadata-only clone.
    2. Connect the temp volume to the Proxmox cluster's host group on the
       array.
    3. SSH to target node: rescan SCSI/iSCSI, pvscan, locate the new PV
       device via WWN.
    4. `vgimportclone` onto a temporary VG name to avoid UUID collision with
       the source VG.
    5. Activate the temp VG.
    Returns the temp VG name and the list of LVs within it.

  overwrite_flow():
    6a. Stop the target VM.
    7a. For each disk, `lvm-xcopy` from temp_vg/<lv> to target_vg/<lv>.
        Falls back to host-side `dd` only on NVMe-TCP if the controller
        does not support cross-namespace NVMe Copy (TP4130 / Format 2h).
    8a. Optionally start the VM with all NICs set link_down=1.

  new_vm_flow():
    6b. Fetch source VM config, allocate new LVs in the original target
        storage under a fresh VMID.
    7b. `lvm-xcopy` temp_vg/<lv> -> target_vg/<newlv> for each disk
        (same `dd` fallback rule on NVMe-TCP).
    8b. Create the new VM with identical config but link_down=1 (and
        optionally keep MACs).

  cleanup():
    9. Deactivate + vgremove temp VG, disconnect + destroy temp Pure volume.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from app.services.mapping import _nvme_eui_from_serial, extract_vm_disks
from app.services.proxmox import ProxmoxService
from app.services.pure import PureService
from app.services.ssh import (
    SshService,
    cmd_activate_vg,
    cmd_deactivate_vg,
    cmd_install_lvm_xcopy,
    cmd_lvm_xcopy,
    cmd_lvremove,
    cmd_lvrename,
    cmd_lvs_json,
    cmd_node_initiators,
    cmd_qemu_img_clone,
    cmd_remove_stale_lun,
    cmd_remove_stale_nvme_ns,
    cmd_rescan_scsi,
    cmd_vgimportclone,
    cmd_vgremove,
    parse_node_initiators,
    resolve_ssh_host,
)

log = logging.getLogger(__name__)


class RestoreOptions(BaseModel):
    # Applied to started VMs at the end of overwrite/new-vm flows.
    start_vm: bool = False
    link_down: bool = True
    preserve_mac: bool = True
    # For new_vm flow:
    target_vmid: int | None = None  # optional; auto-assigned when None
    new_name_suffix: str = "-restore"
    # Override the copy primitive: skip lvm-xcopy / NVMe Copy and run a
    # host-side ``qemu-img convert`` even when source and destination are
    # on the same Pure array. Useful as a manual escape hatch when array
    # firmware rejects xcopy / Copy commands (e.g. Pure rev that returns
    # 0x4002 Invalid Field on cross-namespace NVMe Copy) -- the host
    # path always works, at the cost of read+write bandwidth across the
    # SAN. Cross-array restores already imply host copy regardless.
    force_host_copy: bool = False


@dataclass
class StagingResult:
    temp_pure_volume: str
    temp_vg: str
    pv_device: str
    lvs: list[dict[str, str]]  # [{lv_name, lv_path, lv_size}]
    wwn: str = ""  # multipath WWID of the staged volume (e.g. 3624a9370...)
    serial: str = ""  # raw 24-hex Pure volume serial (lowercased)
    # Tracks how far stage_snapshot got, so cleanup() can unwind only the
    # steps that actually completed when the flow aborted partway through.
    connected: bool = False
    vg_imported: bool = False


@dataclass
class RestoreRunner:
    proxmox: ProxmoxService
    pure: PureService
    ssh: SshService
    pure_host_group: str | None = None
    ssh_host_suffix: str | None = None
    logs: list[str] = field(default_factory=list)
    # Cache of resolved per-node connect target: ("group", name) or ("host", name).
    _node_target_cache: dict[str, tuple[str, str]] = field(default_factory=dict)

    def log(self, msg: str) -> None:
        self.logs.append(msg)
        log.info(msg)

    def _host(self, node: str) -> str:
        return resolve_ssh_host(node, self.ssh_host_suffix)

    async def _resolve_connect_target(self, node: str) -> tuple[str, str]:
        """Return ("group", <hg>) if pure_host_group is configured, else
        ("host", <host_name>) by matching the node's IQN/NQN/WWN against the
        hosts defined on the Pure array."""
        if self.pure_host_group:
            return ("group", self.pure_host_group)
        if node in self._node_target_cache:
            return self._node_target_cache[node]

        self.log(f"[{node}] no pure_host_group configured; resolving Pure host by initiator")
        r = await self.ssh.run(self._host(node), cmd_node_initiators(), check=False)
        ids = parse_node_initiators(r.stdout)
        self.log(
            f"[{node}] initiators: iqns={ids['iqns']} nqns={ids['nqns']} wwns={ids['wwns']}"
        )
        if not (ids["iqns"] or ids["nqns"] or ids["wwns"]):
            raise RuntimeError(
                f"Could not read any initiator identity from {node} "
                f"(/etc/iscsi/initiatorname.iscsi, /etc/nvme/hostnqn, fc_host)"
            )

        hosts = await self.pure.list_hosts()
        node_iqns = {s.lower() for s in ids["iqns"]}
        node_nqns = {s.lower() for s in ids["nqns"]}
        node_wwns = {s.lower().replace(":", "") for s in ids["wwns"]}
        match: dict[str, Any] | None = None
        for h in hosts:
            h_iqns = {str(s).lower() for s in h.get("iqns") or []}
            h_nqns = {str(s).lower() for s in h.get("nqns") or []}
            h_wwns = {str(s).lower().replace(":", "") for s in h.get("wwns") or []}
            if (node_iqns & h_iqns) or (node_nqns & h_nqns) or (node_wwns & h_wwns):
                match = h
                break
        if not match:
            raise RuntimeError(
                f"No Pure host on {self.pure.host} matches node {node}'s "
                f"initiators ({ids}). Configure pure_host_group or create/tag "
                f"the Pure host with the node's IQN/NQN/WWN."
            )
        target = ("host", match["name"])
        self.log(f"[{node}] matched Pure host {match['name']!r} (hg={match.get('host_group')})")
        self._node_target_cache[node] = target
        return target

    async def _connect_volume(self, node: str, volume: str) -> None:
        kind, name = await self._resolve_connect_target(node)
        if kind == "group":
            self.log(f"Connecting {volume} to host group {name!r}")
            await self.pure.connect_volume_to_hostgroup(volume, name)
        else:
            self.log(f"Connecting {volume} to host {name!r} (node={node})")
            await self.pure.connect_volume_to_host(volume, name)

    async def _disconnect_volume(self, node: str, volume: str) -> None:
        kind, name = await self._resolve_connect_target(node)
        if kind == "group":
            self.log(f"Disconnecting {volume} from host group {name!r}")
            await self.pure.disconnect_volume_from_hostgroup(volume, name)
        else:
            self.log(f"Disconnecting {volume} from host {name!r}")
            await self.pure.disconnect_volume_from_host(volume, name)

    async def _ensure_xcopy(self, node: str) -> None:
        self.log(f"[{node}] ensuring lvm-xcopy is installed...")
        r = await self.ssh.run(self._host(node), cmd_install_lvm_xcopy(), check=True)
        self.log(f"[{node}] lvm-xcopy at: {r.stdout.strip()}")

    async def _copy_lv(
        self,
        node: str,
        staging: StagingResult,
        src_lv_path: str,
        dst_vg: str,
        dst_lv: str,
        *,
        force_dd: bool = False,
    ) -> None:
        # Always try lvm-xcopy first. Its `auto` driver picks SG_IO XCOPY for
        # SCSI multipath PVs and NVMe Copy for NVMe namespaces. Cross-VG
        # NVMe clones use Copy Format 2h (TP4130) and the driver enables
        # CDFE on the controller automatically. Fall back to host-side dd
        # only when the NVMe controller / firmware lacks F2h support: in
        # that case lvm-xcopy exits non-zero with status 0x4002 (Invalid
        # Field in Command). For SCSI a non-zero exit is a real error and
        # is propagated -- masking it with a host copy would hide array
        # problems. ``force_dd`` (legacy name; now drives qemu-img) skips
        # xcopy entirely when the destination LV is on a different Pure
        # array (or non-Pure storage); xcopy / NVMe Copy cannot span
        # controllers so the host has to read+write the bytes. qemu-img
        # convert with parallel coroutines + O_DIRECT is ~3x faster than
        # bs=8M dd on Pure NVMe-TCP because dd serializes one block at a
        # time while qemu-img keeps multiple I/Os in flight.
        dst = f"{dst_vg}/{dst_lv}"
        is_nvme = staging.pv_device.startswith("/dev/nvme")
        transport = "NVMe" if is_nvme else "SCSI/FC"
        if force_dd:
            self.log(
                f"[{node}] qemu-img clone (cross-array): {src_lv_path} -> {dst}"
            )
            await self.ssh.run(
                self._host(node),
                cmd_qemu_img_clone(src_lv_path, dst_vg, dst_lv),
                check=True,
            )
            return
        self.log(f"[{node}] xcopy ({transport}): {src_lv_path} -> {dst}")
        try:
            await self.ssh.run(
                self._host(node), cmd_lvm_xcopy(src_lv_path, dst), check=True
            )
            return
        except RuntimeError as e:
            if not is_nvme:
                raise
            self.log(
                f"[{node}] lvm-xcopy failed on NVMe (likely no cross-namespace "
                f"Copy support on this controller); falling back to qemu-img: {e}"
            )
        self.log(f"[{node}] qemu-img clone (NVMe fallback): {src_lv_path} -> {dst}")
        await self.ssh.run(
            self._host(node),
            cmd_qemu_img_clone(src_lv_path, dst_vg, dst_lv),
            check=True,
        )

    async def _find_pv_by_wwn(self, node: str, wwn: str, serial: str = "") -> str:
        # After rescan, locate /dev/mapper/<wwn> for SCSI-attached volumes
        # or /dev/nvmeXnY for NVMe-TCP namespaces. Pure exposes the same
        # volume identity over both transports but the on-host identifier
        # differs: SCSI uses the 28-hex WWN (NAA-6 prefix ``3624a937``),
        # NVMe uses a 32-hex EUI/NGUID that splices the Pure OUI
        # ``24a937`` into the middle of the 24-hex volume serial.
        eui_short = _nvme_eui_from_serial(serial) if serial else ""
        eui = f"00{eui_short}" if eui_short else ""
        candidates = [
            f"/dev/disk/by-id/dm-uuid-mpath-{wwn}",
            f"/dev/disk/by-id/scsi-{wwn}",
            f"/dev/disk/by-id/wwn-0x{wwn[-16:]}",
        ]
        if eui:
            candidates.extend([
                f"/dev/disk/by-id/nvme-eui.{eui}",
                f"/dev/disk/by-id/nvme-uuid.{eui}",
            ])
        probe = " ".join(candidates)
        r = await self.ssh.run(
            self._host(node),
            f"for f in {probe}; do "
            f"  if [ -e \"$f\" ]; then readlink -f \"$f\"; break; fi; done",
        )
        dev = (r.stdout or "").strip()
        if dev:
            return dev
        # Fallback: NVMe namespaces whose by-id symlinks haven't settled
        # yet (or whose udev rules differ across distros) can still be
        # located by their sysfs ``wwid`` attribute, which always carries
        # the EUI/NGUID once the controller exposes the namespace.
        if eui:
            r = await self.ssh.run(
                self._host(node),
                f"for ns in /sys/block/nvme[0-9]*n[0-9]*; do "
                f"  [ -e \"$ns/wwid\" ] || continue; "
                f"  if grep -qi {eui} \"$ns/wwid\" 2>/dev/null; then "
                f"    echo \"/dev/$(basename $ns)\"; break; "
                f"  fi; "
                f"done",
            )
            dev = (r.stdout or "").strip()
            if dev:
                return dev
        raise RuntimeError(
            f"Could not find device for WWN {wwn} (eui {eui or 'n/a'}) on {node}"
        )

    async def stage_snapshot(
        self, node: str, snapshot_name: str, temp_prefix: str = "pxrestore"
    ) -> StagingResult:
        tag = secrets.token_hex(3)
        temp_vol = f"{temp_prefix}-{tag}"
        temp_vg = f"{temp_prefix}_{tag}"
        self.log(f"Creating temp Pure volume {temp_vol!r} from snapshot {snapshot_name!r}")
        info = await self.pure.copy_volume_from_snapshot(temp_vol, snapshot_name)
        serial = (info.get("serial") or "").lower()
        wwn = f"3624a9370{serial}" if serial else ""

        # The temp Pure volume already exists at this point. Track every
        # subsequent step so that if anything raises we can hand a partial
        # StagingResult to cleanup() and unwind exactly what completed.
        staging = StagingResult(
            temp_pure_volume=temp_vol,
            temp_vg=temp_vg,
            pv_device="",
            lvs=[],
            wwn=wwn,
            serial=serial,
        )
        try:
            await self._connect_volume(node, temp_vol)
            staging.connected = True

            self.log(f"[{node}] rescanning storage fabric")
            await self.ssh.run(self._host(node), cmd_rescan_scsi(), check=False)
            # Give udev a moment.
            await asyncio.sleep(2)

            if not wwn:
                raise RuntimeError("Pure did not return a serial for the new volume")
            pv_dev = await self._find_pv_by_wwn(node, wwn, serial)
            staging.pv_device = pv_dev
            self.log(f"[{node}] new PV device: {pv_dev}")

            self.log(f"[{node}] vgimportclone -> {temp_vg}")
            await self.ssh.run(self._host(node), cmd_vgimportclone(temp_vg, pv_dev), check=True)
            await self.ssh.run(self._host(node), cmd_activate_vg(temp_vg), check=True)
            staging.vg_imported = True

            lvs_r = await self.ssh.run(self._host(node), cmd_lvs_json(temp_vg), check=True)
            lvs: list[dict[str, str]] = []
            try:
                data = json.loads(lvs_r.stdout)
                for rep in data.get("report", []):
                    for lv in rep.get("lv", []):
                        lvs.append(
                            {
                                "lv_name": lv.get("lv_name", ""),
                                "lv_path": lv.get("lv_path", ""),
                                "lv_size": lv.get("lv_size", ""),
                            }
                        )
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Failed to parse lvs JSON: {e}")
            staging.lvs = lvs
            self.log(f"[{node}] staged LVs: {[lv['lv_name'] for lv in lvs]}")
            return staging
        except Exception as e:
            self.log(f"stage_snapshot failed ({e!s}); unwinding partial staging")
            try:
                await self.cleanup(node, staging)
            except Exception as ce:
                self.log(f"partial cleanup error: {ce}")
            raise

    async def cleanup(self, node: str, staging: StagingResult) -> None:
        # Each step is best-effort and idempotent: cleanup runs both on the
        # happy path (after a successful flow) and after partial failures
        # inside stage_snapshot, so it must skip work that never happened
        # (e.g. don't vgremove a VG that was never imported) and tolerate
        # already-gone resources.
        is_nvme = staging.pv_device.startswith("/dev/nvme")
        if staging.vg_imported:
            try:
                self.log(f"[{node}] deactivating and removing temp VG {staging.temp_vg}")
                await self.ssh.run(
                    self._host(node), cmd_deactivate_vg(staging.temp_vg), check=False
                )
                await self.ssh.run(
                    self._host(node), cmd_vgremove(staging.temp_vg), check=False
                )
            except Exception as e:
                self.log(f"[{node}] VG cleanup warning: {e}")
        if staging.connected:
            try:
                await self._disconnect_volume(node, staging.temp_pure_volume)
            except Exception as e:
                self.log(f"Pure disconnect warning: {e}")
        # Gracefully tear down the stale device state before the Pure
        # volume is destroyed. For SCSI multipath this prevents any
        # subsequent scan (pvscan, rescan-scsi-bus.sh) from blocking on
        # queue_if_no_path I/O against paths that will never return. For
        # NVMe-TCP the namespace is dropped via ns-rescan against the
        # owning controller. When discovery itself failed (pv_device
        # empty) we don't know which transport the host saw, so attempt
        # both -- each helper is a no-op if its target doesn't exist.
        run_scsi = staging.wwn and (not is_nvme or not staging.pv_device)
        run_nvme = staging.serial and (is_nvme or not staging.pv_device)
        if run_scsi:
            try:
                self.log(f"[{node}] removing stale multipath map {staging.wwn}")
                await self.ssh.run(
                    self._host(node), cmd_remove_stale_lun(staging.wwn), check=False
                )
            except Exception as e:
                self.log(f"[{node}] stale LUN cleanup warning: {e}")
        if run_nvme:
            try:
                eui_short = _nvme_eui_from_serial(staging.serial)
                eui = f"00{eui_short}" if eui_short else ""
                if eui:
                    self.log(f"[{node}] dropping stale NVMe namespace eui.{eui}")
                    await self.ssh.run(
                        self._host(node), cmd_remove_stale_nvme_ns(eui), check=False
                    )
            except Exception as e:
                self.log(f"[{node}] stale NVMe ns cleanup warning: {e}")
        try:
            self.log(f"Destroying temp Pure volume {staging.temp_pure_volume}")
            await self.pure.delete_volume(staging.temp_pure_volume)
        except Exception as e:
            self.log(f"Pure volume destroy warning: {e}")
        # Refresh fabric state after volume removal (timeout-bounded).
        await self.ssh.run(self._host(node), cmd_rescan_scsi(), check=False)

    # --- Overwrite flow ----------------------------------------------------

    async def overwrite_flow(
        self,
        node: str,
        vmid: int,
        source_vg: str,
        snapshot_name: str,
        options: RestoreOptions,
    ) -> dict[str, Any]:
        await self._ensure_xcopy(node)
        # Discover current VM disks to know which LVs to overwrite.
        cfg = await self.proxmox.get_vm_config(node, vmid)
        all_disks = extract_vm_disks(cfg)
        if not all_disks:
            raise RuntimeError(f"VM {vmid} has no LVM disks to overwrite")

        # Stage the snapshot BEFORE stopping the VM so we can validate the
        # snapshot contains every expected LV. Aborting here leaves the VM
        # running and only costs a Pure clone (reverted by cleanup()).
        staging = await self.stage_snapshot(node, snapshot_name)
        try:
            staged_by_name = {lv["lv_name"]: lv for lv in staging.lvs}
            # Only overwrite disks whose LV is present in the staged source
            # VG. CDROM/ISO entries and disks on other (non-Pure) storages
            # are left untouched on the running VM.
            disks = [
                d for d in all_disks
                if d.get("media") != "cdrom" and d["volume"] in staged_by_name
            ]
            skipped = [d for d in all_disks if d not in disks]
            for d in skipped:
                reason = "media=cdrom" if d.get("media") == "cdrom" else (
                    f"volume {d['volume']!r} not on Pure-backed source storage"
                )
                self.log(
                    f"[skip] disk {d['key']} ({d['storage']}:{d['volume']}) "
                    f"left unchanged: {reason}"
                )
            if not disks:
                raise RuntimeError(
                    f"VM {vmid} has no Pure-backed disks to restore from "
                    f"snapshot {snapshot_name!r}"
                )

            # Stop VM first (full stop; shutdown is unsafe if OS is unresponsive).
            status = await self.proxmox.vm_status(node, vmid)
            was_running = status.get("status") == "running"
            if was_running:
                self.log(f"Stopping VM {vmid} on {node}")
                await self.proxmox.vm_stop(node, vmid)
                for _ in range(60):
                    s = await self.proxmox.vm_status(node, vmid)
                    if s.get("status") == "stopped":
                        break
                    await asyncio.sleep(2)

            for d in disks:
                lv_name = d["volume"]  # e.g. "vm-100-disk-0"
                src = staged_by_name[lv_name]
                # lvm-xcopy requires the destination LV to not exist; rename
                # the current target LV to a backup name so we can roll back
                # if the copy fails, then let lvm-xcopy recreate it.
                backup = f"{lv_name}.pps-bak-{secrets.token_hex(3)}"
                self.log(f"Renaming {source_vg}/{lv_name} -> {backup}")
                await self.ssh.run(
                    self._host(node), cmd_lvrename(source_vg, lv_name, backup), check=True
                )
                try:
                    await self._copy_lv(
                        node, staging, src["lv_path"], source_vg, lv_name,
                        force_dd=options.force_host_copy,
                    )
                except Exception:
                    self.log(f"copy failed; rolling back {source_vg}/{lv_name}")
                    await self.ssh.run(
                        self._host(node),
                        f"{cmd_lvremove(source_vg, lv_name)} || true",
                        check=False,
                    )
                    await self.ssh.run(
                        self._host(node),
                        cmd_lvrename(source_vg, backup, lv_name),
                        check=False,
                    )
                    raise
                self.log(f"Removing backup LV {source_vg}/{backup}")
                await self.ssh.run(
                    self._host(node), cmd_lvremove(source_vg, backup), check=False
                )

            if options.start_vm:
                await _apply_link_down(self.proxmox, node, vmid, options)
                self.log(f"Starting VM {vmid}")
                await self.proxmox.vm_start(node, vmid)
            return {"vmid": vmid, "disks_restored": [d["volume"] for d in disks]}
        finally:
            await self.cleanup(node, staging)

    # --- New-VM flow -------------------------------------------------------

    async def new_vm_flow(
        self,
        node: str,
        source_vmid: int,
        source_vg: str,
        source_storage: str,
        snapshot_name: str,
        options: RestoreOptions,
        *,
        dest_storage: str | None = None,
        dest_vg: str | None = None,
        cross_array: bool = False,
        src_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # ``source_storage``/``source_vg`` describe where the VM's existing
        # LVs live (which Pure array we cloned the snapshot from). The
        # destination is where the new VM's disks get allocated; defaults
        # to the source so callers that don't care can keep the old call
        # shape. ``cross_array`` forces dd because xcopy/NVMe Copy can't
        # span Pure controllers. ``src_cfg`` lets the caller hand in a
        # remembered VM config when the source VM has been deleted from
        # Proxmox (no live qm config to query).
        dest_storage = dest_storage or source_storage
        dest_vg = dest_vg or source_vg
        await self._ensure_xcopy(node)
        if src_cfg is None:
            src_cfg = await self.proxmox.get_vm_config(node, source_vmid)
        all_src_disks = extract_vm_disks(src_cfg)
        if not all_src_disks:
            raise RuntimeError(f"Source VM {source_vmid} has no LVM disks")

        new_vmid = options.target_vmid or await self.proxmox.next_vmid()
        self.log(f"Allocating target VMID {new_vmid}")

        staging = await self.stage_snapshot(node, snapshot_name)
        # Track Proxmox volume allocations + on-disk LVs the new-VM flow
        # creates, so a failure between any two disks (or before
        # create_vm) can roll back exactly what completed instead of
        # leaving orphaned volids registered in Proxmox storage.
        allocated_volids: list[str] = []
        allocated_lvs: list[str] = []
        vm_created = False
        try:
            staged_by_name = {lv["lv_name"]: lv for lv in staging.lvs}
            # Partition source disks: only LVs in the staged source VG can
            # be xcopy'd. media=cdrom entries (ISOs) carry over to the new
            # VM unchanged. Everything else (data disks on other storages)
            # is dropped from the new VM with a warning.
            src_disks: list[dict[str, str]] = []
            passthrough: list[dict[str, str]] = []
            dropped: list[dict[str, str]] = []
            for d in all_src_disks:
                if d["volume"] in staged_by_name and d.get("media") != "cdrom":
                    src_disks.append(d)
                elif d.get("media") == "cdrom":
                    passthrough.append(d)
                else:
                    dropped.append(d)
            for d in passthrough:
                self.log(
                    f"[skip] disk {d['key']} ({d['storage']}:{d['volume']}) "
                    f"carried to new VM unchanged: media=cdrom"
                )
            for d in dropped:
                self.log(
                    f"[skip] disk {d['key']} ({d['storage']}:{d['volume']}) "
                    f"dropped from new VM: not on Pure-backed source storage"
                )
            if not src_disks:
                raise RuntimeError(
                    f"Source VM {source_vmid} has no Pure-backed disks to "
                    f"restore from snapshot {snapshot_name!r}"
                )
            # Allocate new LVs via Proxmox storage API and xcopy into them.
            if cross_array:
                self.log(
                    f"Destination {dest_storage} is on a different Pure array "
                    f"(or non-Pure); using dd for cross-array copy"
                )
            disk_map: dict[str, str] = {}  # key -> new volid
            for d in src_disks:
                src_lv_name = d["volume"]
                src = staged_by_name[src_lv_name]
                new_lv_name = src_lv_name.replace(
                    f"vm-{source_vmid}-", f"vm-{new_vmid}-"
                )
                size = d["size"] or src["lv_size"].rstrip("B") or "0"
                size_arg = _normalize_size(size)
                self.log(f"Allocating {dest_storage}:{new_lv_name} size {size_arg}")
                alloc = await self.proxmox.allocate_disk(
                    node=node,
                    storage=dest_storage,
                    vmid=new_vmid,
                    filename=new_lv_name,
                    size=size_arg,
                )
                new_volid = alloc if isinstance(alloc, str) else (
                    alloc.get("data") if isinstance(alloc, dict) else None
                )
                if not new_volid:
                    new_volid = f"{dest_storage}:{new_lv_name}"
                disk_map[d["key"]] = new_volid
                allocated_volids.append(new_volid)
                # Proxmox just created an empty LV at this path; the copy
                # step will recreate it with the cloned data so drop it first.
                self.log(f"Removing empty allocation {dest_vg}/{new_lv_name}")
                await self.ssh.run(
                    self._host(node), cmd_lvremove(dest_vg, new_lv_name), check=True
                )
                await self._copy_lv(
                    node, staging, src["lv_path"], dest_vg, new_lv_name,
                    force_dd=cross_array or options.force_host_copy,
                )
                allocated_lvs.append(new_lv_name)

            # Build new VM config from source (rewriting storage volumes).
            new_cfg = _clone_vm_config(
                src_cfg, src_disks, disk_map, options, new_vmid, source_vmid,
                drop_keys={d["key"] for d in dropped},
            )
            self.log(f"Creating new VM {new_vmid} on {node}")
            await self.proxmox.create_vm(node, new_vmid, **new_cfg)
            vm_created = True

            if options.start_vm:
                await _apply_link_down(self.proxmox, node, new_vmid, options)
                await self.proxmox.vm_start(node, new_vmid)
            return {"vmid": new_vmid, "disks_restored": list(disk_map.values())}
        except Exception:
            # Roll back partial new-VM state before staging cleanup runs.
            # Order: drop any cloned LVs first, then free Proxmox volid
            # registrations. A VM is never created until after every disk
            # finishes copying, so vm_created is False whenever we land
            # here unless create_vm itself or a post-create step failed.
            if not vm_created:
                for lv_name in allocated_lvs:
                    try:
                        self.log(f"[rollback] removing cloned LV {dest_vg}/{lv_name}")
                        await self.ssh.run(
                            self._host(node),
                            f"{cmd_lvremove(dest_vg, lv_name)} || true",
                            check=False,
                        )
                    except Exception as ce:
                        self.log(f"[rollback] LV remove warning ({lv_name}): {ce}")
                for volid in allocated_volids:
                    try:
                        self.log(f"[rollback] freeing Proxmox volume {volid}")
                        await self.proxmox.delete_volume(node, dest_storage, volid)
                    except Exception as ce:
                        self.log(f"[rollback] volume free warning ({volid}): {ce}")
            raise
        finally:
            await self.cleanup(node, staging)


# ---- helpers --------------------------------------------------------------

def _normalize_size(size: str) -> str:
    s = size.strip()
    if not s:
        return "0"
    if s[-1].isdigit():
        # assume bytes; convert to K rounded up
        try:
            return f"{max(1, int(s) // 1024)}K"
        except ValueError:
            return s
    return s


def _clone_vm_config(
    src_cfg: dict[str, Any],
    src_disks: list[dict[str, str]],
    disk_map: dict[str, str],
    options: RestoreOptions,
    new_vmid: int,
    source_vmid: int,
    drop_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Produce kwargs for Proxmox qemu create from a source config dict.

    ``drop_keys`` are disk keys to omit from the new VM (e.g. data disks
    on storages other than the Pure-backed source). CDROMs/ISOs are
    carried over by virtue of NOT being in either ``src_disks`` or
    ``drop_keys``.
    """
    skip = {"digest", "meta", "vmgenid", "smbios1"}
    disk_keys = {d["key"] for d in src_disks}
    drop = drop_keys or set()
    out: dict[str, Any] = {}
    for k, v in src_cfg.items():
        if k in skip or k in drop:
            continue
        if k in disk_keys:
            new_volid = disk_map[k]
            tail = str(v).split(",", 1)[1] if "," in str(v) else ""
            out[k] = f"{new_volid},{tail}" if tail else new_volid
            continue
        if k.startswith("net") and isinstance(v, str):
            if options.link_down and "link_down=1" not in v:
                v = v + ",link_down=1"
            if not options.preserve_mac:
                # strip explicit MAC: format is e.g. "virtio=AA:BB:..,bridge=vmbr0"
                parts = v.split(",")
                head = parts[0]
                if "=" in head:
                    model = head.split("=", 1)[0]
                    parts[0] = model
                    v = ",".join(parts)
        if k == "name":
            v = f"{v}{options.new_name_suffix}"
        out[k] = v
    out.setdefault("name", f"vm-{source_vmid}{options.new_name_suffix}")
    return out


async def _apply_link_down(
    proxmox: ProxmoxService, node: str, vmid: int, options: RestoreOptions
) -> None:
    if not options.link_down:
        return
    cfg = await proxmox.get_vm_config(node, vmid)
    changes: dict[str, Any] = {}
    for k, v in cfg.items():
        if k.startswith("net") and isinstance(v, str) and "link_down=1" not in v:
            changes[k] = v + ",link_down=1"
    if changes:
        await proxmox.set_vm_config(node, vmid, **changes)
