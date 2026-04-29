"""Tests for the restore cleanup contract.

Failed restores must unwind every sub-step that completed before the
failure point: the temp Pure volume, its host/host-group connection,
any imported temp VG, and any stale device state on the host. The
cleanup is also transport-aware: SCSI multipath maps and NVMe-TCP
namespaces use different teardown paths.

These tests stub the Pure / SSH services so we can assert exactly which
operations the runner issues for each partial-state shape.
"""
from __future__ import annotations

from typing import Any

import pytest

from app.services.restore import RestoreOptions, RestoreRunner, StagingResult, _clone_vm_config
from app.services.ssh import SshResult


class _FakePure:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def delete_volume(self, name: str) -> None:
        self.calls.append(("delete_volume", name))

    async def disconnect_volume_from_hostgroup(
        self, volume: str, host_group: str
    ) -> None:
        self.calls.append(("disconnect_hg", volume, host_group))

    async def disconnect_volume_from_host(self, volume: str, host: str) -> None:
        self.calls.append(("disconnect_host", volume, host))


class _FakeSsh:
    def __init__(self) -> None:
        self.commands: list[tuple[str, str]] = []

    async def run(self, host: str, command: str, *, check: bool = False) -> SshResult:
        self.commands.append((host, command))
        return SshResult(exit_status=0, stdout="", stderr="")


def _runner(pure: _FakePure, ssh: _FakeSsh, *, host_group: str | None = "hg-01") -> RestoreRunner:
    return RestoreRunner(
        proxmox=None,  # type: ignore[arg-type]
        pure=pure,  # type: ignore[arg-type]
        ssh=ssh,  # type: ignore[arg-type]
        pure_host_group=host_group,
    )


def _commands_match(commands: list[tuple[str, str]], pattern: str) -> bool:
    return any(pattern in c for _, c in commands)


@pytest.mark.asyncio
async def test_cleanup_skips_vg_when_never_imported() -> None:
    """If stage_snapshot fails before vgimportclone, cleanup must not
    try to deactivate or vgremove a non-existent VG."""
    pure, ssh = _FakePure(), _FakeSsh()
    runner = _runner(pure, ssh)
    partial = StagingResult(
        temp_pure_volume="pxrestore-x",
        temp_vg="pxrestore_x",
        pv_device="",
        lvs=[],
        wwn="3624a9370" + "ab" * 12,
        serial="ab" * 12,
        connected=True,
        vg_imported=False,
    )
    await runner.cleanup("pve-01", partial)
    assert not _commands_match(ssh.commands, "vgchange")
    assert not _commands_match(ssh.commands, "vgremove")


@pytest.mark.asyncio
async def test_cleanup_skips_disconnect_when_never_connected() -> None:
    """If connect_volume_to_hostgroup itself failed, cleanup must still
    eradicate the temp Pure volume but not call disconnect (which would
    raise on a never-existed connection)."""
    pure, ssh = _FakePure(), _FakeSsh()
    runner = _runner(pure, ssh)
    partial = StagingResult(
        temp_pure_volume="pxrestore-y",
        temp_vg="pxrestore_y",
        pv_device="",
        lvs=[],
        wwn="3624a9370" + "cd" * 12,
        serial="cd" * 12,
        connected=False,
        vg_imported=False,
    )
    await runner.cleanup("pve-01", partial)
    assert not any(c[0] == "disconnect_hg" for c in pure.calls)
    assert not any(c[0] == "disconnect_host" for c in pure.calls)
    assert ("delete_volume", "pxrestore-y") in pure.calls


@pytest.mark.asyncio
async def test_cleanup_runs_nvme_path_for_nvme_pv() -> None:
    """NVMe PVs must trigger ns-rescan against the spliced EUI and
    must not run the SCSI multipath teardown."""
    pure, ssh = _FakePure(), _FakeSsh()
    runner = _runner(pure, ssh)
    serial = "b973c8c8cb984677000151a2"
    partial = StagingResult(
        temp_pure_volume="pxrestore-z",
        temp_vg="pxrestore_z",
        pv_device="/dev/nvme0n7",
        lvs=[],
        wwn="3624a9370" + serial,
        serial=serial,
        connected=True,
        vg_imported=True,
    )
    await runner.cleanup("pve-01", partial)
    eui = "00b973c8c8cb984624a93777000151a2"
    assert _commands_match(ssh.commands, eui)
    # SCSI helper writes "dmsetup message ... fail_if_no_path" -- must not run.
    assert not _commands_match(ssh.commands, "fail_if_no_path")


@pytest.mark.asyncio
async def test_cleanup_runs_both_paths_when_discovery_failed() -> None:
    """When pv_device is empty (host never enumerated the device) we
    can't infer transport, so cleanup must attempt both SCSI and NVMe
    teardown -- each helper is a no-op if its target doesn't exist."""
    pure, ssh = _FakePure(), _FakeSsh()
    runner = _runner(pure, ssh)
    serial = "b973c8c8cb984677000151a2"
    partial = StagingResult(
        temp_pure_volume="pxrestore-w",
        temp_vg="pxrestore_w",
        pv_device="",
        lvs=[],
        wwn="3624a9370" + serial,
        serial=serial,
        connected=True,
        vg_imported=False,
    )
    await runner.cleanup("pve-01", partial)
    assert _commands_match(ssh.commands, "fail_if_no_path")  # SCSI teardown
    assert _commands_match(ssh.commands, "00b973c8c8cb984624a93777000151a2")  # NVMe


def test_clone_vm_config_drops_unrestorable_disk_keys() -> None:
    """new_vm_flow passes ``drop_keys`` for data disks on storages we
    aren't restoring (no Pure backing); the cloned config must omit
    them entirely so the new VM doesn't reference the source VM's LVs.
    CDROM/ISO entries (not in src_disks, not in drop_keys) are carried
    across unchanged so the new VM still mounts the same media."""
    src_cfg = {
        "name": "test-vm",
        "scsi0": "pure-nvme-01:vm-100-disk-0,size=32G",
        "scsi1": "other-storage:vm-100-disk-1,size=64G",
        "ide2": "local:iso/ubuntu.iso,media=cdrom,size=2G",
        "memory": 8192,
        "net0": "virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0",
    }
    src_disks = [{
        "key": "scsi0", "storage": "pure-nvme-01",
        "volume": "vm-100-disk-0", "size": "32G", "media": "",
    }]
    disk_map = {"scsi0": "pure-nvme-01:vm-200-disk-0"}
    out = _clone_vm_config(
        src_cfg, src_disks, disk_map,
        RestoreOptions(link_down=False, preserve_mac=True),
        new_vmid=200, source_vmid=100,
        drop_keys={"scsi1"},
    )
    assert "scsi1" not in out  # dropped
    assert out["scsi0"].startswith("pure-nvme-01:vm-200-disk-0")  # rewritten
    assert out["ide2"] == "local:iso/ubuntu.iso,media=cdrom,size=2G"  # passthrough
    assert out["memory"] == 8192



@pytest.mark.asyncio
async def test_copy_lv_force_dd_skips_xcopy() -> None:
    """Cross-array restores can't use lvm-xcopy / NVMe Copy because the
    primitives are array-local. ``force_dd=True`` must short-circuit the
    xcopy attempt entirely so we don't pay its latency only to fail.
    The host fallback runs qemu-img convert (replaces the older dd path)."""
    pure, ssh = _FakePure(), _FakeSsh()
    runner = _runner(pure, ssh)
    staging = StagingResult(
        temp_pure_volume="pxrestore-d",
        temp_vg="pxrestore_d",
        pv_device="/dev/mapper/3624a9370" + "ee" * 12,
        lvs=[],
        wwn="3624a9370" + "ee" * 12,
        serial="ee" * 12,
        connected=True,
        vg_imported=True,
    )
    await runner._copy_lv(
        "pve-01", staging,
        "/dev/pxrestore_d/vm-100-disk-0", "dst-vg", "vm-200-disk-0",
        force_dd=True,
    )
    assert not _commands_match(ssh.commands, "lvm-xcopy")
    assert _commands_match(ssh.commands, "qemu-img convert")


@pytest.mark.asyncio
async def test_copy_lv_default_attempts_xcopy_first() -> None:
    """Same-array restores must keep the fast path: lvm-xcopy is tried
    before dd so the array offloads the bytes."""
    pure, ssh = _FakePure(), _FakeSsh()
    runner = _runner(pure, ssh)
    staging = StagingResult(
        temp_pure_volume="pxrestore-e",
        temp_vg="pxrestore_e",
        pv_device="/dev/mapper/3624a9370" + "ff" * 12,
        lvs=[],
        wwn="3624a9370" + "ff" * 12,
        serial="ff" * 12,
        connected=True,
        vg_imported=True,
    )
    await runner._copy_lv(
        "pve-01", staging,
        "/dev/pxrestore_e/vm-100-disk-0", "dst-vg", "vm-200-disk-0",
    )
    assert _commands_match(ssh.commands, "lvm-xcopy")
    # SCSI: a successful xcopy means the host fallback is never invoked.
    assert not _commands_match(ssh.commands, "qemu-img convert")
