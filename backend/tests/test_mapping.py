"""Tests for the Pure ↔ Proxmox storage mapping resolver.

Covers the substring matcher's two transports (SCSI WWN and NVMe EUI/NGUID)
across multiple linked Pure arrays. The NVMe form splices Pure's IEEE OUI
(``24a937``) into the middle of the volume serial, which a naive substring
search misses; ``_nvme_eui_from_serial`` reconstructs that form so the
matcher hits regardless of transport.
"""
from __future__ import annotations

from typing import Any

import pytest

from app.services import mapping
from app.services.mapping import (
    NodeVgInfo,
    _nvme_eui_from_serial,
    build_mapping_report,
    extract_vm_disks,
)


# Two real-world-shaped Pure volume serials (24 lowercase hex chars).
SERIAL_SCSI = "f439f7c5a4ab425000bf5f99"
SERIAL_NVME = "b973c8c8cb984677000151a2"


class _FakePure:
    def __init__(self, vols: list[dict[str, Any]]) -> None:
        self._vols = vols

    async def list_volumes(self) -> list[dict[str, Any]]:
        return list(self._vols)


class _FakeProxmox:
    def __init__(
        self,
        storages: list[dict[str, Any]],
        nodes: list[dict[str, Any]],
    ) -> None:
        self._storages = storages
        self._nodes = nodes

    async def list_storage_configs(self) -> list[dict[str, Any]]:
        return list(self._storages)

    async def list_nodes(self) -> list[dict[str, Any]]:
        return list(self._nodes)


def test_nvme_eui_form_inserts_pure_oui_in_middle() -> None:
    eui = _nvme_eui_from_serial(SERIAL_NVME)
    # 30 hex chars: serial[:14] + "24a937" + serial[14:]. The on-host
    # EUI carries an additional NAA prefix byte (``00``) which the
    # mapper accounts for separately when building the full EUI string.
    assert eui == "b973c8c8cb9846" + "24a937" + "77000151a2"
    assert len(eui) == 30  # 24 (serial) + 6 (OUI)


def test_nvme_eui_form_rejects_wrong_length() -> None:
    assert _nvme_eui_from_serial("") == ""
    assert _nvme_eui_from_serial("deadbeef") == ""


def test_nvme_eui_form_lowercases_input() -> None:
    eui_upper = _nvme_eui_from_serial(SERIAL_NVME.upper())
    assert eui_upper == _nvme_eui_from_serial(SERIAL_NVME)


@pytest.mark.asyncio
async def test_build_mapping_report_matches_scsi_and_nvme(monkeypatch) -> None:
    """A SCSI multipath PV and an NVMe namespace PV from two different
    linked Pure arrays must both resolve to their owning volume."""
    pure_a = _FakePure([{"name": "scsi-vol", "serial": SERIAL_SCSI.upper()}])
    pure_b = _FakePure([{"name": "nvme-vol", "serial": SERIAL_NVME.upper()}])
    pure_by_id = {1: pure_a, 2: pure_b}

    proxmox = _FakeProxmox(
        storages=[
            {"type": "lvm", "vgname": "scsi-vg", "storage": "pure-scsi-01"},
            {"type": "lvm", "vgname": "nvme-vg", "storage": "pure-nvme-01"},
        ],
        nodes=[{"node": "pve-01"}],
    )

    # SCSI WWN form: 3624a9370 + serial. NVMe EUI form: 00 + serial[:14] + 24a937 + serial[14:].
    scsi_ids = (
        "id_serial=3624a9370" + SERIAL_SCSI + "\n"
        "/dev/disk/by-id/scsi-3624a9370" + SERIAL_SCSI + "\n"
    )
    nvme_ids = (
        "id_wwn=eui.00b973c8c8cb984624a93777000151a2\n"
        "eui.00b973c8c8cb984624a93777000151a2\n"
    )

    async def fake_collect(_ssh, _host):
        return [
            NodeVgInfo(
                vg="scsi-vg",
                pv_device="/dev/mapper/3624a9370" + SERIAL_SCSI,
                ids=scsi_ids.lower(),
                wwn="3624a9370" + SERIAL_SCSI,
            ),
            NodeVgInfo(
                vg="nvme-vg",
                pv_device="/dev/nvme0n1",
                ids=nvme_ids.lower(),
                wwn="00b973c8c8cb984624a93777000151a2",
            ),
        ]

    monkeypatch.setattr(mapping, "collect_vg_pv_wwn", fake_collect)

    report = await build_mapping_report(proxmox, pure_by_id, ssh=None)

    assert report.node_errors == {}
    by_storage = {m.storage: m for m in report.mappings}
    assert set(by_storage) == {"pure-scsi-01", "pure-nvme-01"}
    assert by_storage["pure-scsi-01"].pure_connection_id == 1
    assert by_storage["pure-scsi-01"].pure_volume == "scsi-vol"
    assert by_storage["pure-nvme-01"].pure_connection_id == 2
    assert by_storage["pure-nvme-01"].pure_volume == "nvme-vol"
    assert report.unmapped == []


@pytest.mark.asyncio
async def test_build_mapping_report_flags_unconfigured_array(monkeypatch) -> None:
    """An NVMe namespace whose serial is not on any linked array must
    surface in ``unmapped`` with the Pure-OUI identifier preserved."""
    pure_by_id = {1: _FakePure([{"name": "scsi-vol", "serial": SERIAL_SCSI}])}
    proxmox = _FakeProxmox(
        storages=[{"type": "lvm", "vgname": "foreign-vg", "storage": "foreign"}],
        nodes=[{"node": "pve-01"}],
    )
    foreign_eui = "00f0e0eb50cfe84624a9377c000136ff"

    async def fake_collect(_ssh, _host):
        return [
            NodeVgInfo(
                vg="foreign-vg",
                pv_device="/dev/nvme1n1",
                ids="id_wwn=eui." + foreign_eui,
                wwn=foreign_eui,
            )
        ]

    monkeypatch.setattr(mapping, "collect_vg_pv_wwn", fake_collect)

    report = await build_mapping_report(proxmox, pure_by_id, ssh=None)

    assert report.mappings == []
    assert len(report.unmapped) == 1
    u = report.unmapped[0]
    assert u.storage == "foreign"
    assert u.wwn == foreign_eui
    assert "not configured in this app" in u.reason


def test_extract_vm_disks_captures_media_for_cdrom() -> None:
    """A CDROM/ISO entry must surface ``media=cdrom`` so restore flows
    can carry it across to a new VM (or skip it on overwrite) without
    treating it as a missing LV."""
    cfg = {
        "scsi0": "local-lvm:vm-100-disk-0,size=32G",
        "ide2": "local:iso/ubuntu-22.04.iso,media=cdrom,size=2G",
        "ide0": "local-lvm:vm-100-cloudinit,media=cdrom",
    }
    by_key = {d["key"]: d for d in extract_vm_disks(cfg)}
    assert by_key["scsi0"]["media"] == ""
    assert by_key["ide2"]["media"] == "cdrom"
    assert by_key["ide2"]["volume"] == "iso/ubuntu-22.04.iso"
    assert by_key["ide0"]["media"] == "cdrom"


def test_extract_vm_disks_keeps_size_and_storage() -> None:
    """Adding the ``media`` field must not regress the existing fields."""
    disks = extract_vm_disks({"scsi1": "pure-nvme-01:vm-101-disk-0,size=64G"})
    assert disks == [{
        "key": "scsi1", "storage": "pure-nvme-01",
        "volume": "vm-101-disk-0", "size": "64G", "media": "",
    }]
