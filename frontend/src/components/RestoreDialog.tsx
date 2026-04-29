import { useMemo, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api } from "../lib/api";

type Disk = {
  key: string; storage: string; volume: string; size: string;
  media?: string; pure_volume: string | null; pure_connection_id?: number | null;
};
type Snap = { name: string; source_volume: string; predates_disk?: boolean };
type VM = { vmid: number; name: string; node: string; disks: Disk[]; deleted?: boolean; remembered_vm_id?: number | null };
type InventoryStorage = {
  storage: string; type: string; vg: string;
  pure_connection_id: number | null;
};

export default function RestoreDialog({
  vm, snapshot, proxmoxConnectionId, storages, onClose,
}: {
  vm: VM; snapshot: Snap; proxmoxConnectionId: number;
  storages: InventoryStorage[]; onClose: () => void;
}) {
  const nav = useNavigate();
  // Deleted VMs have no live disks to overwrite; the only viable flow is
  // new_vm restored from the remembered config, so lock the radio to it.
  const [kind, setKind] = useState<"overwrite" | "new_vm">(
    vm.deleted ? "new_vm" : "overwrite",
  );
  const [startVm, setStartVm] = useState(false);
  const [linkDown, setLinkDown] = useState(true);
  const [preserveMac, setPreserveMac] = useState(true);
  const [newVmid, setNewVmid] = useState<string>("");
  const [nameSuffix, setNameSuffix] = useState("-restore");
  // Manual override for the copy primitive. When false the backend uses
  // lvm-xcopy / NVMe Copy on intra-array restores (and falls back to
  // qemu-img on its own when the controller rejects it). When true the
  // backend skips xcopy entirely and runs qemu-img convert from the
  // host -- the escape hatch for arrays whose firmware misbehaves.
  const [forceHostCopy, setForceHostCopy] = useState(false);

  // Restorable disks are non-CDROM Pure-backed disks. The first one's
  // storage is what the backend will resolve to a Pure target, so prefer
  // that over disk[0] (which may be a CDROM/ISO on local storage).
  const restorable = useMemo(
    () => vm.disks.filter((d) => d.media !== "cdrom" && !!d.pure_volume),
    [vm],
  );
  const skipped = useMemo(
    () => vm.disks.filter((d) => !(d.media !== "cdrom" && !!d.pure_volume)),
    [vm],
  );
  const sourceStorage = useMemo(
    () => restorable[0]?.storage || vm.disks[0]?.storage || "",
    [restorable, vm],
  );
  const sourcePureCid = useMemo(
    () => restorable[0]?.pure_connection_id ?? null,
    [restorable],
  );

  // Default destination = source storage. The user can override only on
  // the new_vm flow; overwrite is constrained to the existing VM's
  // storage so the dropdown is hidden / locked there.
  const [destStorage, setDestStorage] = useState<string>("");
  const effectiveDest = destStorage || sourceStorage;
  const destInfo = useMemo(
    () => storages.find((s) => s.storage === effectiveDest) || null,
    [storages, effectiveDest],
  );
  // Native copy (xcopy / NVMe Copy) only works when the dest VG is on
  // the same Pure array as the source. Anything else falls back to a
  // host-driven qemu-img convert.
  const sameArray =
    destInfo != null
      && sourcePureCid != null
      && destInfo.pure_connection_id === sourcePureCid;
  // ``willUseHostCopy`` reflects what the backend will actually do:
  // true whenever cross-array forces host copy OR the user has manually
  // overridden the primitive.
  const willUseHostCopy = !sameArray || forceHostCopy;

  const submit = useMutation({
    mutationFn: async () => {
      // Overwrite always lands on the source storage; only forward
      // dest_storage when it actually differs to keep the request small.
      const dest = kind === "new_vm" ? effectiveDest : sourceStorage;
      const body: any = {
        kind,
        proxmox_connection_id: proxmoxConnectionId,
        node: vm.node,
        source_vmid: vm.vmid,
        source_storage: sourceStorage,
        dest_storage: dest && dest !== sourceStorage ? dest : null,
        snapshot_name: snapshot.name,
        // Pin the restore to the specific remembered_vms row when the
        // source VM is deleted; VMIDs are reused so the backend
        // otherwise has to guess between incarnations.
        remembered_vm_id: vm.deleted ? vm.remembered_vm_id ?? null : null,
        options: {
          start_vm: startVm,
          link_down: linkDown,
          preserve_mac: preserveMac,
          target_vmid: kind === "new_vm" && newVmid ? Number(newVmid) : null,
          new_name_suffix: nameSuffix,
          force_host_copy: forceHostCopy,
        },
      };
      return (await api.post("/restore", body)).data;
    },
    onSuccess: (res) => { onClose(); nav(`/jobs?highlight=${res.id}`); },
  });

  return (
    <div className="fixed inset-0 bg-black/60 z-50 flex items-center justify-center p-4">
      <div className="card w-[560px] max-w-full shadow-xl">
        <h2 className="font-semibold text-lg mb-1">Restore VM {vm.vmid} ({vm.name})</h2>
        <div className="text-xs text-muted mb-4">
          from <span className="font-mono">{snapshot.name}</span> on node <span className="font-mono">{vm.node}</span>
        </div>

        {vm.deleted && (
          <div className="surface-2 rounded p-2 text-xs text-warn mb-3">
            ⚠ This VM has been removed from Proxmox. Restore is only
            available as a new VM, built from the remembered configuration.
          </div>
        )}
        <div className="flex gap-4 mb-3">
          <label
            className={`flex items-center gap-2 text-sm ${vm.deleted ? "opacity-50" : ""}`}
            title={vm.deleted ? "Source VM no longer exists in Proxmox" : undefined}
          >
            <input
              type="radio" name="kind"
              checked={kind === "overwrite"}
              disabled={vm.deleted}
              onChange={() => setKind("overwrite")}
            />
            Overwrite existing disks
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="radio" name="kind" checked={kind === "new_vm"} onChange={() => setKind("new_vm")} />
            Create new VM
          </label>
        </div>

        {kind === "new_vm" && (
          <div className="grid grid-cols-2 gap-3 mb-3">
            <div><label className="label">New VMID (blank = auto)</label>
              <input className="input" value={newVmid} onChange={(e) => setNewVmid(e.target.value)} /></div>
            <div><label className="label">Name suffix</label>
              <input className="input" value={nameSuffix} onChange={(e) => setNameSuffix(e.target.value)} /></div>
            <div className="col-span-2">
              <label className="label">Destination storage</label>
              <select
                className="input"
                value={destStorage || sourceStorage}
                onChange={(e) => setDestStorage(e.target.value)}
              >
                {storages.length === 0 && (
                  <option value={sourceStorage}>{sourceStorage} (default)</option>
                )}
                {storages.map((s) => {
                  const native = s.pure_connection_id != null
                    && s.pure_connection_id === sourcePureCid;
                  const tag = native ? "native copy" : "host copy (qemu-img)";
                  return (
                    <option key={s.storage} value={s.storage}>
                      {s.storage} ({s.type}) — {tag}
                      {s.storage === sourceStorage ? " — current" : ""}
                    </option>
                  );
                })}
              </select>
            </div>
          </div>
        )}

        <div className="flex flex-col gap-2 mb-4">
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={startVm} onChange={(e) => setStartVm(e.target.checked)} />
            Start VM after restore
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={linkDown} onChange={(e) => setLinkDown(e.target.checked)} />
            Boot with network disabled (link_down=1 on all NICs)
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={preserveMac} onChange={(e) => setPreserveMac(e.target.checked)} />
            Preserve MAC addresses (new VM only)
          </label>
          <label
            className="flex items-center gap-2 text-sm"
            title="Force the backend to copy the LV with qemu-img convert from the host instead of issuing lvm-xcopy / NVMe Copy on the array. Use this when the array firmware rejects native copy (e.g. Pure firmware that returns 0x4002 Invalid Field). Cross-array restores already use host copy regardless."
          >
            <input
              type="checkbox"
              checked={forceHostCopy}
              onChange={(e) => setForceHostCopy(e.target.checked)}
              disabled={!sameArray}
            />
            Force host copy (qemu-img) instead of native xcopy / NVMe Copy
          </label>
        </div>

        <div className="surface-2 rounded p-3 text-xs text-strong mb-4">
          <div>Source storage: <span className="font-mono">{sourceStorage}</span></div>
          {kind === "new_vm" && effectiveDest !== sourceStorage && (
            <div>
              Destination storage: <span className="font-mono">{effectiveDest}</span>
              {willUseHostCopy ? (
                <span
                  className="pill pill-warn ml-2"
                  title={
                    sameArray && forceHostCopy
                      ? "Manually overridden: the backend will run qemu-img convert from the host even though the array could offload the copy."
                      : "Source and destination are on different Pure arrays (or destination is non-Pure); the host will read+write the data with qemu-img convert (parallel coroutines + O_DIRECT)."
                  }
                >
                  host copy (qemu-img){sameArray && forceHostCopy ? " — forced" : ""}
                </span>
              ) : (
                <span
                  className="pill ml-2"
                  title="Source and destination are on the same Pure array; the array offloads the copy via XCOPY/NVMe Copy."
                >
                  native copy
                </span>
              )}
            </div>
          )}
          {kind === "overwrite" && forceHostCopy && (
            <div className="text-warn mt-1">
              Copy primitive overridden: the backend will use qemu-img convert
              from the host instead of native xcopy / NVMe Copy.
            </div>
          )}
          <div>
            Restoring: <span className="font-mono">
              {restorable.map((d) => d.volume).join(", ") || "(none)"}
            </span>
          </div>
          {skipped.length > 0 && (
            <div className="text-warn mt-1">
              ⚠ The following disks are not on a Pure-backed source storage and
              will be {kind === "new_vm" ? "skipped on the new VM" : "left unchanged"}:
              <ul className="list-disc ml-5 mt-1">
                {skipped.map((d) => (
                  <li key={d.key} className="font-mono">
                    {d.key}: {d.storage}:{d.volume}
                    {d.media === "cdrom" ? " (cdrom)" : ""}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {restorable.length === 0 && (
            <div className="text-err mt-1">
              ⛔ This VM has no Pure-backed disks. Nothing to restore.
            </div>
          )}
          {snapshot.predates_disk && (
            <div className="text-err mt-1">
              ⛔ This snapshot predates one or more of the VM's current disks and
              cannot contain their LVs. Restore is disabled for this snapshot.
            </div>
          )}
          {kind === "overwrite" && <div className="text-warn mt-1">⚠ VM will be stopped and its current disks overwritten.</div>}
        </div>

        <div className="flex justify-end items-center gap-2">
          {submit.isPending && (
            <div className="text-xs text-muted mr-auto">
              Validating snapshot and resolving target Pure array. This can
              take a few seconds on clusters with many nodes…
            </div>
          )}
          <button className="btn-outline" onClick={onClose} disabled={submit.isPending}>Cancel</button>
          <button
            className="btn"
            onClick={() => submit.mutate()}
            disabled={
              submit.isPending || !!snapshot.predates_disk || restorable.length === 0
            }
            title={
              snapshot.predates_disk
                ? "Snapshot predates this VM's disk"
                : restorable.length === 0
                  ? "VM has no Pure-backed disks to restore"
                  : undefined
            }
          >
            {submit.isPending ? "Starting…" : "Start restore"}
          </button>
        </div>
        {submit.error && <div className="text-err text-sm mt-2">
          {(submit.error as any).response?.data?.detail || String(submit.error)}
        </div>}
      </div>
    </div>
  );
}
