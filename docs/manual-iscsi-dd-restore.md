# Manual iSCSI restore of a Proxmox VM from a Pure FlashArray snapshot

End-to-end procedure to restore a Proxmox VM's disk(s) from a Pure FlashArray
volume snapshot using **only** the Pure FlashArray web GUI and the stock
command-line tools shipped with a Proxmox VE node (`qm`, `pvesm`, `lvm`,
`iscsiadm`, `multipath`, `rescan-scsi-bus.sh`, `dd`, `blockdev`).

Applies to Proxmox LVM-thick storage (one Pure volume ↔ one VG). `qcow2` and
raw-file storages are out of scope.

## 0. Gather inputs

| Need | Where to look |
|---|---|
| Source VMID + node (e.g. `120` on `pve1`) | Proxmox UI, or `qm list` on any node |
| Proxmox storage ID (e.g. `pure-flasharray-01`) and its VG name | `/etc/pve/storage.cfg` on any node, or `pvesm status` |
| Source Pure volume name | FlashArray GUI → **Storage → Volumes**; match the serial/WWN against the Proxmox PV (`pvs -o pv_name,pv_uuid,pv_attr` + `lsblk -o NAME,SERIAL,WWN`) |
| Snapshot to restore from | FlashArray GUI → **Storage → Volumes → <volume> → Volume Snapshots** |
| Host group containing the Proxmox cluster | FlashArray GUI → **Storage → Hosts → Host Groups** |

Pick a short unique tag for the temporary names used below, e.g.
`TAG=restore01`. Throughout this doc the temp Pure volume is
`restore-${TAG}` and the temp LVM VG is `restore_${TAG}` (LVM dislikes
dashes in VG names).

## 1. (Optional) Take a fresh snapshot from the Pure GUI

If you want to restore from a point-in-time **right now** rather than an
existing scheduled snapshot:

1. **Storage → Volumes →** click the source volume.
2. In the **Volume Snapshots** panel, click the **+** button.
3. (Optional) Enter a suffix like `pre-restore-2026-04-23`. Click **Create**.
4. The snapshot appears in the list as `<volume>.<suffix>`.

> Do this *before* you touch anything on Proxmox — it gives you an exact
> rollback point if the restore goes wrong.

## 2. Sanity-check the snapshot timestamp vs. the current disk

Proxmox will happily reuse a VMID after you destroy a VM. If the VM sitting
on VMID 120 today was created *after* the snapshot was taken, the snapshot
does not contain this disk's data and restoring it will corrupt/erase it.

- **Pure GUI**: on the Volume Snapshots panel note the **Created** timestamp.
- **Proxmox shell** (any node):

  ```bash
  pvesh get /nodes/<NODE>/tasks --typefilter qmcreate --source all \
    | awk '$0 ~ / OK .* <VMID> /'
  ```

  The latest `OK` row is when the current VM was created. If it is newer
  than the snapshot's **Created** time, **stop** — pick a newer snapshot.

## 3. Clone the snapshot into a temporary volume (Pure GUI)

1. **Storage → Volumes →** source volume → **Volume Snapshots** panel.
2. Click the **⋮** next to the snapshot → **Copy**.
3. Enter the **Destination** volume name (e.g. `restore-${TAG}`). Leave the
   container blank (root). Click **Copy**. This is metadata-only and
   finishes in ~1 s.
4. Navigate to **Storage → Volumes →** the new `restore-…` volume.
   In the **Details** panel copy its **Serial** (32 hex chars).
   The multipath WWID on the Proxmox side will be
   `3624a9370` + the serial in lowercase.

## 4. Connect the temp volume to the Proxmox cluster's host group (Pure GUI)

1. **Storage → Volumes →** `restore-${TAG}` → **Connected Hosts** panel →
   **⋮ → Connect Host Groups…**.
2. Tick the host group that contains all Proxmox nodes in the cluster.
   Click **Connect**. (No LUN override needed.)
3. Confirm the connection is now listed with the host group's name.

## 5. Make Proxmox see the new LUN

SSH to the target node (typically the one that owns the VM you're restoring):

```bash
rescan-scsi-bus.sh -r
iscsiadm -m session --rescan
multipath -r
pvscan --cache --activate ay

# Confirm the new device is present. Use the serial from step 3.
SERIAL=<lowercase-serial-from-gui>
WWID="3624a9370${SERIAL}"
ls -l /dev/disk/by-id/ | grep -i "$SERIAL"
ls -l /dev/mapper/"$WWID"
lsblk -o NAME,SIZE,WWN,SERIAL | grep -i "$SERIAL"
```

`/dev/mapper/${WWID}` must exist before continuing.

## 6. Import the clone as a separate VG

The cloned volume carries the *same* LVM UUIDs as the source VG, so
`vgchange -ay` alone will refuse to activate it. `vgimportclone` (part of
`lvm2`) rewrites the UUIDs on the clone and gives it a new name:

```bash
TEMP_VG="restore_${TAG}"
vgimportclone --basevgname "$TEMP_VG" /dev/mapper/"$WWID"
vgchange -ay "$TEMP_VG"
lvs -o lv_name,vg_name,lv_size,lv_path "$TEMP_VG"
```

Verify every `vm-<VMID>-disk-N` you intend to restore is listed.

## 7. Stop the VM (overwrite mode only)

Skip this section if you plan to restore into a new VMID instead.

```bash
qm stop <VMID>
while [ "$(qm status <VMID> | awk '{print $2}')" != "stopped" ]; do sleep 1; done
```

## 8. Restore each disk with `dd` (overwrite mode)

Run this block **once per disk**. Substitute `<VMID>`, `<DISK_N>`,
`<SRC_VG>` (the VG the live VM is using — from `/etc/pve/storage.cfg` or
`pvesm status`), and `$TEMP_VG` from step 6.

```bash
LV="vm-<VMID>-disk-<DISK_N>"
SRC_VG="<live-vg-from-storage.cfg>"
BACKUP="${LV}.bak-${TAG}"
SRC="/dev/${TEMP_VG}/${LV}"
DST="/dev/${SRC_VG}/${LV}"

# 8a. Rename the live LV so we can roll back if dd fails.
lvrename "$SRC_VG" "$LV" "$BACKUP"

# 8b. Recreate the destination LV at the EXACT source size (bytes).
bytes=$(blockdev --getsize64 "$SRC")
lvcreate -Wy --yes -L "${bytes}B" -n "$LV" "$SRC_VG"

# 8c. Copy. iflag/oflag=direct keeps the page cache out of the transfer;
#     bs=8M is a good balance on 10/25/100 GbE iSCSI. conv=fsync flushes
#     before dd returns so a crash right after won't lose data.
dd if="$SRC" of="$DST" bs=8M iflag=direct oflag=direct conv=fsync status=progress

# 8d. Success — drop the backup.
lvremove -f "${SRC_VG}/${BACKUP}"
```

**Rollback if `dd` fails**:
`lvremove -f "${SRC_VG}/${LV}" && lvrename "$SRC_VG" "$BACKUP" "$LV"`

## 9. Start the VM (optional, recommended with links down first)

Bringing a restored VM up with its NICs "live" can cause split-brain with
whatever replaced it on the network. Set every NIC `link_down=1` first:

```bash
for n in $(qm config <VMID> | awk -F: '/^net[0-9]+:/{print $1}'); do
  cur=$(qm config <VMID> | awk -F': ' "/^${n}:/{print \$2}")
  qm set <VMID> --${n} "${cur},link_down=1"
done
qm start <VMID>
```

Re-enable links from the Proxmox UI (VM → Hardware → Network Device → Edit,
untick "Disconnect") once you've verified the guest.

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

# Drop the stale multipath map before deleting the Pure volume, otherwise
# future rescans can hang on queued I/O to paths that will never return.
dmsetup message "$WWID" 0 fail_if_no_path 2>/dev/null || true
for p in $(multipath -l "$WWID" 2>/dev/null \
           | awk '{for(i=1;i<=NF;i++) if ($i ~ /^sd[a-z]+$/) print $i}' \
           | sort -u); do
  echo 1 > "/sys/block/${p}/device/delete" 2>/dev/null || true
done
multipath -f "$WWID" 2>/dev/null || true
```

In the Pure GUI:

1. **Storage → Volumes →** `restore-${TAG}` → **Connected Hosts** → click
   the trash icon next to the host group → **Disconnect**.
2. Same page → **⋮ → Destroy**. Confirm.
3. (Optional) **Storage → Volumes → Destroyed** → select the volume →
   **⋮ → Eradicate** to reclaim capacity immediately (otherwise the array
   auto-eradicates after the configured grace period, default 24 h).

Final rescan on the Proxmox node to forget the now-gone LUN:

```bash
rescan-scsi-bus.sh -r
multipath -r
```

## Notes

- **Why `dd` instead of `cp` / `pv`**: `iflag=direct oflag=direct` bypasses
  the kernel page cache so the copy doesn't evict everything else on the
  node; `conv=fsync` guarantees the data is on disk when `dd` exits.
- **Throughput**: this is a host-driven copy. Expect to be limited by the
  slower of the fabric bandwidth, the host CPU, and the target storage's
  write ceiling. For multi-TB volumes plan the downtime accordingly.
- **Per disk, serially**: do not parallelise step 8 across multiple disks of
  the same VM — if one `dd` fails you want the others untouched so rollback
  is one command.
- **`vgimportclone` is not optional.** Skipping it will silently leave the
  cloned VG unactivated (duplicate UUIDs), and step 8 will fail on
  `blockdev --getsize64` because `$SRC` won't exist.
- **Never connect the *source* volume's snapshots directly.** Always copy
  the snapshot to a new volume first (step 3). Connecting a snapshot as a
  LUN is not supported and connecting the source volume a second time
  would collide with the live Proxmox mount.
