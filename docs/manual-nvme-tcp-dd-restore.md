# Manual NVMe-TCP restore of a Proxmox VM from a Pure FlashArray snapshot

End-to-end procedure to restore a Proxmox VM's disk(s) from a Pure FlashArray
volume snapshot when the volume is presented to Proxmox over **NVMe-TCP**,
using only the Pure FlashArray web GUI and the stock Proxmox tooling
(`qm`, `pvesm`, `lvm`, `nvme-cli`, `dd`, `blockdev`, `udevadm`).

Applies to Proxmox LVM-thick storage (one Pure volume ↔ one VG on a single
NVMe namespace). `qcow2` and raw-file storages are out of scope. Host-side
`dd` is used for the copy because the NVMe Copy opcode (0x19) operates on
LBAs within a single namespace and cannot offload a cross-volume clone to
the array.

## 0. Gather inputs

| Need | Where to look |
|---|---|
| Source VMID and node (e.g. `120` on `pve1`) | Proxmox UI, or `qm list` on any node |
| Proxmox storage ID and its underlying VG | `/etc/pve/storage.cfg` or `pvesm status` |
| Source Pure volume name | FlashArray GUI → **Storage → Volumes**; match its **Serial** against `nvme list` output on the Proxmox node (`SN` column) |
| Snapshot to restore from | FlashArray GUI → **Storage → Volumes → <volume> → Volume Snapshots** |
| Host or host group already connected to this Proxmox node for NVMe-TCP | FlashArray GUI → **Storage → Hosts**; the host uses the node's NQN from `/etc/nvme/hostnqn` |

Pick a short unique tag, e.g. `TAG=restore01`. Temp Pure volume will be
`restore-${TAG}` and temp LVM VG will be `restore_${TAG}` (LVM dislikes
dashes in VG names).

## 1. (Optional) Take a fresh snapshot from the Pure GUI

1. **Storage → Volumes →** click the source volume.
2. **Volume Snapshots** panel → **+** button.
3. Optional suffix (e.g. `pre-restore-2026-04-23`) → **Create**.
4. The snapshot appears in the list as `<volume>.<suffix>`.

Do this *before* touching Proxmox — it is your rollback point.

## 2. Sanity-check the snapshot timestamp vs. the current disk

Proxmox will reuse a VMID after you destroy a VM. If VM 120 today was
created *after* the snapshot was taken, the snapshot does not contain this
disk's data and restoring it will corrupt/erase it.

- **Pure GUI**: on the Volume Snapshots panel note the **Created** timestamp.
- **Proxmox shell** (any node):

  ```bash
  pvesh get /nodes/<NODE>/tasks --typefilter qmcreate --source all \
    | awk '$0 ~ / OK .* <VMID> /'
  ```

  The latest `OK` row is when the current VM was created. If it is newer
  than the snapshot's **Created** time, **stop** — choose a newer snapshot.

## 3. Clone the snapshot into a temporary volume (Pure GUI)

1. **Storage → Volumes →** source volume → **Volume Snapshots** panel.
2. **⋮** next to the snapshot → **Copy**.
3. Enter the **Destination** volume name (e.g. `restore-${TAG}`), leave the
   container blank, click **Copy**. Metadata-only; ~1 s.
4. Open the new `restore-…` volume. In the **Details** panel copy its
   **Serial** (the value without dashes; lowercase it for matching).

## 4. Connect the temp volume to this Proxmox node (Pure GUI)

If your cluster uses a **host group**:

1. **Storage → Volumes →** `restore-${TAG}` → **Connected Hosts** → **⋮ →
   Connect Host Groups…**.
2. Tick the host group containing the NVMe-TCP Proxmox nodes → **Connect**.

If the Proxmox node is connected as an **individual host** (by NQN):

1. Same **Connected Hosts** panel → **⋮ → Connect Hosts…**.
2. Tick the host whose NQN matches the contents of `/etc/nvme/hostnqn` on
   the target Proxmox node → **Connect**.

## 5. Make Proxmox see the new namespace

SSH to the target node. Pure exposes every connected volume as a namespace
on the single Pure NVMe subsystem the host is already attached to, so no
`nvme connect` is required — you just have to ask the existing controllers
to rescan:

```bash
SERIAL=<serial-from-pure-gui-lowercased>

# Trigger a namespace rescan on every NVMe controller the host has.
for c in /dev/nvme[0-9]*; do
  [ -c "$c" ] && nvme ns-rescan "$c" 2>/dev/null || true
done
udevadm settle

# Confirm the new namespace appeared. Pure reports the volume serial in
# the NVMe SN field, and exposes the EUI / NGUID containing the Pure OUI
# bytes 24a937.
nvme list | grep -i "$SERIAL"
ls -l /dev/disk/by-id/ | grep -i -E "24a937|$SERIAL"
```

Identify the namespace node — it will look like `/dev/nvme1n4`. Capture it:

```bash
# Column layout of `nvme list` is: Node SN Model Namespace Usage Format FW
NS_DEV=$(nvme list | awk -v s="$SERIAL" 'tolower($2)==tolower(s){print $1; exit}')
echo "$NS_DEV"    # e.g. /dev/nvme1n4
```

`$NS_DEV` must exist as a character device before continuing. If native
NVMe multipath is enabled on the host (`cat /sys/module/nvme_core/parameters/multipath`
prints `Y`), `$NS_DEV` is already the multipath node aggregating all
controllers; otherwise each controller presents its own namespace node and
any of them can be used with `vgimportclone`.

## 6. Import the clone as a separate VG

The cloned namespace carries the *same* LVM UUIDs as the live source VG,
so `vgchange -ay` alone will refuse to activate it. `vgimportclone`
rewrites the UUIDs on the clone and gives it a new name:

```bash
TEMP_VG="restore_${TAG}"
vgimportclone --basevgname "$TEMP_VG" "$NS_DEV"
vgchange -ay "$TEMP_VG"
lvs -o lv_name,vg_name,lv_size,lv_path "$TEMP_VG"
```

Verify every `vm-<VMID>-disk-N` you intend to restore is listed.

## 7. Stop the VM (overwrite mode only)

Skip this section if you plan to restore into a new VMID.

```bash
qm stop <VMID>
while [ "$(qm status <VMID> | awk '{print $2}')" != "stopped" ]; do sleep 1; done
```

## 8. Restore each disk with `dd` (overwrite mode)

Run this block **once per disk**. `<SRC_VG>` is the live VG the VM already
uses (from `/etc/pve/storage.cfg` or `pvesm status`); `$TEMP_VG` is from
step 6.

```bash
LV="vm-<VMID>-disk-<DISK_N>"
SRC_VG="<live-vg-from-storage.cfg>"
BACKUP="${LV}.bak-${TAG}"
SRC="/dev/${TEMP_VG}/${LV}"
DST="/dev/${SRC_VG}/${LV}"

# 8a. Rename the live LV so we can roll back if dd fails.
lvrename "$SRC_VG" "$LV" "$BACKUP"

# 8b. Recreate the destination LV at the EXACT source byte count.
bytes=$(blockdev --getsize64 "$SRC")
lvcreate -Wy --yes -L "${bytes}B" -n "$LV" "$SRC_VG"

# 8c. Host-side copy. iflag/oflag=direct keeps the page cache out of the
#     transfer; bs=8M is a good balance on 25/100 GbE NVMe-TCP.
#     conv=fsync flushes before dd returns.
dd if="$SRC" of="$DST" bs=8M iflag=direct oflag=direct conv=fsync status=progress

# 8d. Success — drop the backup.
lvremove -f "${SRC_VG}/${BACKUP}"
```

**Rollback if `dd` fails**:
`lvremove -f "${SRC_VG}/${LV}" && lvrename "$SRC_VG" "$BACKUP" "$LV"`

## 9. Start the VM (optional, recommended with links down first)

```bash
for n in $(qm config <VMID> | awk -F: '/^net[0-9]+:/{print $1}'); do
  cur=$(qm config <VMID> | awk -F': ' "/^${n}:/{print \$2}")
  qm set <VMID> --${n} "${cur},link_down=1"
done
qm start <VMID>
```

Re-enable links from the Proxmox UI (VM → Hardware → Network Device → Edit,
untick "Disconnect") after verifying the guest.

## Alternative to sections 7–9: restore into a NEW VM

Use this path instead of sections 7–9 when you want a side-by-side restored
VM (e.g. to diff state, recover a file, verify before cutover). The source
VM is never stopped or modified. Sections 1–6 and the cleanup in section 10
still apply verbatim.

**A1. Pick a new VMID**

```bash
NEW_VMID=$(pvesh get /cluster/nextid)
echo "$NEW_VMID"
```

**A2. Create new LVs and `dd`-clone the staged data into them** — once per
disk `N = 0, 1, …` referenced by the source VM:

```bash
N=0
SRC_LV="vm-<SRC_VMID>-disk-${N}"
NEW_LV="vm-${NEW_VMID}-disk-${N}"
SRC_VG="<live-vg-from-storage.cfg>"
SRC="/dev/${TEMP_VG}/${SRC_LV}"
DST="/dev/${SRC_VG}/${NEW_LV}"

bytes=$(blockdev --getsize64 "$SRC")
lvcreate -Wy --yes -L "${bytes}B" -n "$NEW_LV" "$SRC_VG"
dd if="$SRC" of="$DST" bs=8M iflag=direct oflag=direct conv=fsync status=progress
```

Proxmox's LVM storage plugin auto-discovers LVs named
`vm-<vmid>-disk-<n>`; no `pvesm alloc` is required.

**A3. Build the new VM's config**

Proxmox keeps per-VM config under `/etc/pve/qemu-server/<VMID>.conf` on
the cluster filesystem (every node sees the same file). Copying it is the
simplest reliable way to replicate a complex VM config:

```bash
SRC_CONF=/etc/pve/qemu-server/<SRC_VMID>.conf
NEW_CONF=/etc/pve/qemu-server/${NEW_VMID}.conf

# Copy, rewriting every disk reference from old VMID to new VMID.
sed "s/vm-<SRC_VMID>-disk-/vm-${NEW_VMID}-disk-/g" "$SRC_CONF" > "$NEW_CONF"

# Give the new VM a distinct name and a fresh vmgenid so the guest OS
# treats it as a brand-new instance.
qm set "$NEW_VMID" --name "<SRC_NAME>-restore" --vmgenid 1
```

**Optional — regenerate MAC addresses** so the restored VM doesn't collide
on the network with the still-running source. Edit `$NEW_CONF` and, on
each `netN:` line, replace the leading `<model>=<MAC>,…` with just
`<model>,…`. Proxmox will assign a fresh MAC on next start. Example:

```
# Before:
net0: virtio=BC:24:11:AA:BB:CC,bridge=vmbr0,firewall=1
# After:
net0: virtio,bridge=vmbr0,firewall=1
```

**A4. Start the new VM (with links down first)**

```bash
for n in $(qm config "$NEW_VMID" | awk -F: '/^net[0-9]+:/{print $1}'); do
  cur=$(qm config "$NEW_VMID" | awk -F': ' "/^${n}:/{print \$2}")
  qm set "$NEW_VMID" --${n} "${cur},link_down=1"
done
qm start "$NEW_VMID"
```

Proceed to section 10 to tear down the staging VG, Pure temp volume, and
rescan state — that part is identical for both flows.

## 10. Clean up the staging

On the Proxmox node:

```bash
vgchange -an "$TEMP_VG" || true
vgremove -f  "$TEMP_VG" || true
```

In the Pure GUI:

1. **Storage → Volumes →** `restore-${TAG}` → **Connected Hosts** → click
   the trash icon next to the host/host group → **Disconnect**.
2. Same page → **⋮ → Destroy**. Confirm.
3. (Optional) **Storage → Volumes → Destroyed** → select the volume →
   **⋮ → Eradicate** to reclaim capacity immediately (otherwise the array
   auto-eradicates after the configured grace period, default 24 h).

Back on the Proxmox node, drop the now-gone namespace so stale
`/dev/nvme*n*` / `/dev/disk/by-id/nvme-*` entries do not linger:

```bash
for c in /dev/nvme[0-9]*; do
  [ -c "$c" ] && nvme ns-rescan "$c" 2>/dev/null || true
done
udevadm settle
nvme list                 # the namespace you used should be gone
ls -l /dev/disk/by-id/ | grep -i 24a937   # should no longer list it
```

Do **not** run `nvme disconnect` against the Pure subsystem — that tears
down *every* Pure NVMe namespace on this host, including the live VM
storage.

## Notes

- **Why `dd` and not `cp`/`pv`**: `iflag=direct oflag=direct` bypasses the
  kernel page cache so the copy doesn't evict everything else on the node;
  `conv=fsync` guarantees the data is durable when `dd` exits.
- **Throughput**: this is a host-driven copy over the NVMe-TCP fabric.
  Expect to be limited by the slower of network bandwidth, host CPU, and
  target storage's write ceiling. Plan downtime accordingly for multi-TB
  volumes.
- **Per disk, serially**: do not parallelise step 8 across multiple disks
  of the same VM — if one `dd` fails you want the others untouched.
- **`vgimportclone` is not optional.** Skipping it will leave the cloned
  VG unactivated (duplicate UUIDs) and step 8 will fail on
  `blockdev --getsize64` because `$SRC` will not exist.
- **Do not connect a snapshot directly as a namespace.** Always copy the
  snapshot to a new volume first (step 3). Connecting the *source* volume
  a second time would collide with the live Proxmox mount.
- **Native NVMe multipath**: if `nvme_core.multipath=Y` (default on modern
  Proxmox kernels), the namespace node in `/dev/` is the multipath
  aggregate and there is no `dm-mpath` cleanup to do. If the module was
  booted with `multipath=N`, each controller presents its own namespace
  node — use any one for `vgimportclone`; the others become stale after
  step 10's rescan and clear on their own.
