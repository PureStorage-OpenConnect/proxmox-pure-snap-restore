"""asyncssh-based executor for running LVM / lvm-xcopy / iSCSI commands on Proxmox nodes."""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any

import asyncssh

from app.models.connection import SshCredential
from app.services.crypto import decrypt


@dataclass
class SshResult:
    exit_status: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_status == 0


@dataclass
class SshService:
    username: str
    private_key: str | None
    passphrase: str | None
    password: str | None
    known_hosts: str | None
    strict_host_key: bool

    @classmethod
    def from_model(cls, row: SshCredential) -> "SshService":
        return cls(
            username=row.username,
            private_key=decrypt(row.private_key_enc) if row.private_key_enc else None,
            passphrase=decrypt(row.passphrase_enc) if row.passphrase_enc else None,
            password=decrypt(row.password_enc) if row.password_enc else None,
            known_hosts=row.known_hosts,
            strict_host_key=row.strict_host_key,
        )

    def _connect_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "username": self.username,
            "known_hosts": None if not self.strict_host_key else self._known_hosts_obj(),
        }
        if self.private_key:
            key = asyncssh.import_private_key(self.private_key, self.passphrase)
            kwargs["client_keys"] = [key]
        if self.password:
            kwargs["password"] = self.password
        return kwargs

    def _known_hosts_obj(self):
        if not self.known_hosts:
            return None
        return asyncssh.import_known_hosts(self.known_hosts)

    async def run(self, host: str, command: str, *, check: bool = False) -> SshResult:
        async with asyncssh.connect(host, **self._connect_kwargs()) as conn:
            res = await conn.run(command, check=False)
            result = SshResult(
                exit_status=int(res.exit_status or 0),
                stdout=str(res.stdout or ""),
                stderr=str(res.stderr or ""),
            )
        if check and not result.ok:
            raise RuntimeError(
                f"Command failed on {host} (exit {result.exit_status}): "
                f"{command}\nstdout: {result.stdout}\nstderr: {result.stderr}"
            )
        return result

# --- Higher-level helpers --------------------------------------------------

def resolve_ssh_host(node: str, suffix: str | None) -> str:
    """Append ``suffix`` to a short Proxmox node name so it's resolvable.

    Skipped when the name already contains a dot (already qualified) or when
    no suffix is configured.
    """
    if not node or not suffix:
        return node
    if "." in node:
        return node
    s = suffix if suffix.startswith(".") else f".{suffix}"
    return f"{node}{s}"


def q(s: str) -> str:
    return shlex.quote(s)


def cmd_rescan_scsi() -> str:
    # Works for both iSCSI/FC-attached Pure volumes (SCSI multipath) and
    # NVMe-TCP namespaces. rescan-scsi-bus.sh comes from sg3-utils
    # (commonly installed on Proxmox). ``nvme ns-rescan`` per controller
    # picks up newly attached namespaces and drops dead ones after a Pure
    # disconnect. Each step is wrapped in ``timeout`` so a stale
    # multipath map with queue_if_no_path cannot hang the restore flow.
    return "timeout 20 rescan-scsi-bus.sh -r >/dev/null 2>&1 || true; " \
           "timeout 10 iscsiadm -m session --rescan >/dev/null 2>&1 || true; " \
           "timeout 10 multipath -r >/dev/null 2>&1 || true; " \
           "for c in /sys/class/nvme/nvme[0-9]*; do " \
           "  [ -e \"$c/dev\" ] || continue; " \
           "  timeout 10 nvme ns-rescan \"/dev/$(basename $c)\" >/dev/null 2>&1 || true; " \
           "done; " \
           "timeout 20 pvscan --cache --activate ay >/dev/null 2>&1 || true"


def cmd_remove_stale_lun(wwn: str) -> str:
    """Gracefully tear down a multipath map whose backing Pure volume has
    been disconnected, so subsequent LVM/multipath scans do not block on
    ``queue_if_no_path`` I/O waiting for paths that will never return.

    Sequence:
      1. Disable queueing on the map so in-flight I/O fails fast with EIO.
      2. Enumerate the SCSI leg devices (``sd*``) currently under the map.
      3. Flush the multipath map itself (``multipath -f``).
      4. Delete each leg device via sysfs (``/sys/block/<sd>/device/delete``)
         so the kernel drops stale path state.

    All steps are idempotent and wrapped with timeouts; any failure is
    ignored so this helper is safe to call unconditionally during cleanup.
    """
    w = q(wwn)
    return (
        f"dmsetup message {w} 0 fail_if_no_path 2>/dev/null || true; "
        f"paths=$(timeout 5 multipath -l {w} 2>/dev/null "
        f"  | awk '{{for(i=1;i<=NF;i++) if ($i ~ /^sd[a-z]+$/) print $i}}' "
        f"  | sort -u); "
        f"timeout 10 multipath -f {w} 2>/dev/null || true; "
        f"for p in $paths; do "
        f"  if [ -e \"/sys/block/$p/device/delete\" ]; then "
        f"    echo 1 > \"/sys/block/$p/device/delete\" 2>/dev/null || true; "
        f"  fi; "
        f"done"
    )


def cmd_remove_stale_nvme_ns(eui: str) -> str:
    """Drop a dead NVMe namespace after its backing Pure volume is gone.

    Locates ``/sys/block/nvme*n*`` whose ``wwid`` contains the spliced
    Pure EUI, then triggers a ``nvme ns-rescan`` on the owning controller
    so the kernel re-enumerates and removes the orphan. ``nvme ns-rescan``
    is idempotent and only acts on the named controller, so this is safe
    to call alongside any other unrelated NVMe traffic on the host.
    """
    e = q(eui.lower())
    return (
        f"for ns in /sys/block/nvme[0-9]*n[0-9]*; do "
        f"  [ -e \"$ns/wwid\" ] || continue; "
        f"  if grep -qi {e} \"$ns/wwid\" 2>/dev/null; then "
        f"    ctrl=$(basename \"$(readlink -f \"$ns/device\")\"); "
        f"    timeout 10 nvme ns-rescan \"/dev/$ctrl\" >/dev/null 2>&1 || true; "
        f"  fi; "
        f"done"
    )


def cmd_vgimportclone(new_vg: str, device: str) -> str:
    return f"vgimportclone --basevgname {q(new_vg)} {q(device)}"


def cmd_activate_vg(vg: str) -> str:
    return f"vgchange -ay {q(vg)}"


def cmd_deactivate_vg(vg: str) -> str:
    return f"vgchange -an {q(vg)}"


def cmd_vgremove(vg: str) -> str:
    return f"vgremove -f {q(vg)}"


def cmd_lvs_json(vg: str | None = None) -> str:
    target = f" {q(vg)}" if vg else ""
    return f"lvs --reportformat json -o lv_name,vg_name,lv_size,lv_path{target}"


def cmd_lvm_xcopy(src_lv: str, dst_lv: str) -> str:
    # Upstream CLI: ``lvm-xcopy clone <source> <dest>``. ``--force`` is needed
    # because the source LV is active (we just activated the staged temp VG).
    # ``--driver=auto`` (default) picks SG_IO EXTENDED COPY for SCSI multipath
    # PVs and NVMe Copy for NVMe namespaces. Cross-VG NVMe clones use Copy
    # Format 2h (TP4130) and the driver auto-enables CDFE on the controller.
    # ``--alloc normal`` overrides lvm-xcopy's default tail allocation: tail
    # placement lands the destination LV near the very end of the target PV
    # (e.g. PE 5217279-5242878 on a 22 TiB namespace), and at least one Pure
    # firmware revision rejects the resulting NVMe Copy with status 0x4002
    # (Invalid Field in Command). Standard head allocation matches what
    # Proxmox would have produced and behaves consistently across firmwares.
    return f"lvm-xcopy clone {q(src_lv)} {q(dst_lv)} --alloc normal --force"


def cmd_qemu_img_clone(src_lv_path: str, dst_vg: str, dst_lv: str) -> str:
    # Host-driven copy used as a fallback for NVMe-TCP environments whose
    # controller / firmware does not support cross-namespace NVMe Copy
    # (TP4130 / Copy Format 2h), and for cross-array restores where
    # XCOPY/NVMe-Copy primitives don't apply. Size the destination to the
    # exact source byte count (LVM rounds up to the next extent), then
    # use ``qemu-img convert`` with parallel coroutines + O_DIRECT on
    # both ends. ``-m 8`` is the measured sweet spot on Pure NVMe-TCP
    # (~3x dd's bs=8M throughput); higher concurrency hits diminishing
    # returns and can regress under contention. ``-n`` skips target
    # creation since lvcreate already made the LV.
    src = q(src_lv_path)
    dvg = q(dst_vg)
    dlv = q(dst_lv)
    dst_path = q(f"/dev/{dst_vg}/{dst_lv}")
    return (
        "set -e; "
        f"bytes=$(blockdev --getsize64 {src}); "
        f"lvcreate -Wy --yes -L \"${{bytes}}B\" -n {dlv} {dvg}; "
        f"qemu-img convert -n -p -t none -T none -W -m 8 "
        f"-f raw -O raw {src} {dst_path}"
    )


def cmd_lvremove(vg: str, lv: str) -> str:
    return f"lvremove -f {q(vg)}/{q(lv)}"


def cmd_lvrename(vg: str, old: str, new: str) -> str:
    return f"lvrename {q(vg)} {q(old)} {q(new)}"


def cmd_node_initiators() -> str:
    """Print the node's iSCSI IQN, NVMe hostnqn, and FC WWNs, one per line."""
    return (
        "awk -F'=' '/^InitiatorName/{print \"IQN=\" $2}' "
        "/etc/iscsi/initiatorname.iscsi 2>/dev/null || true; "
        "[ -r /etc/nvme/hostnqn ] && echo NQN=$(cat /etc/nvme/hostnqn) || true; "
        "for p in /sys/class/fc_host/*/port_name; do "
        "  [ -e \"$p\" ] && echo WWN=$(cat \"$p\" | sed 's/^0x//'); done"
    )


def parse_node_initiators(stdout: str) -> dict[str, list[str]]:
    """Parse the output of cmd_node_initiators into {'iqns','nqns','wwns'}."""
    out: dict[str, list[str]] = {"iqns": [], "nqns": [], "wwns": []}
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        tag, _, val = line.partition("=")
        val = val.strip()
        if not val:
            continue
        if tag == "IQN":
            out["iqns"].append(val)
        elif tag == "NQN":
            out["nqns"].append(val)
        elif tag == "WWN":
            out["wwns"].append(val)
    return out


def cmd_install_lvm_xcopy() -> str:
    """Clone lvm-xcopy from upstream GitHub and install a launcher script.

    Upstream is a pure-Python package (stdlib only) under ``src/lvm_xcopy``.
    We check out the repo to ``/usr/local/lib/lvm-xcopy`` and drop a small
    launcher at ``/usr/local/bin/lvm-xcopy`` that runs
    ``python3 -m lvm_xcopy`` with ``PYTHONPATH`` pointed at ``src``. No pip
    install, no system-package modifications.

    Also ensures ``nvme-cli`` is present: lvm-xcopy's ``nvme`` driver (used
    automatically when a PV resolves to ``/dev/nvmeXnY``) shells out to
    ``nvme id-ns`` to discover per-namespace MSSRL/MCL/MSRC copy limits.
    Without the package the driver cannot plan the Copy ranges.
    """
    return (
        "set -e; "
        "need_apt=; "
        "command -v git  >/dev/null 2>&1 || need_apt=1; "
        "command -v nvme >/dev/null 2>&1 || need_apt=1; "
        "if [ -n \"$need_apt\" ]; then "
        "  apt-get update && "
        "  apt-get install -y --no-install-recommends git nvme-cli; "
        "fi; "
        "if ! command -v lvm-xcopy >/dev/null 2>&1; then "
        "  dst=/usr/local/lib/lvm-xcopy; "
        "  rm -rf \"$dst\"; "
        "  git clone --depth 1 https://github.com/PureStorage-OpenConnect/lvm-xcopy \"$dst\"; "
        "  printf '%s\\n' '#!/bin/sh' "
        "    'exec env PYTHONPATH=/usr/local/lib/lvm-xcopy/src python3 -m lvm_xcopy \"$@\"' "
        "    > /usr/local/bin/lvm-xcopy; "
        "  chmod 0755 /usr/local/bin/lvm-xcopy; "
        "fi; "
        "command -v lvm-xcopy"
    )
