import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import RestoreDialog from "../components/RestoreDialog";

type Disk = { key: string; storage: string; volume: string; size: string; media?: string; pure_volume: string | null; pure_connection_id: number | null; unmapped_reason: string | null };
type Snap = { name: string; source_volume: string; created: string | null; provisioned: number | null; destroyed: boolean; predates_disk: boolean };
type VM = { vmid: number; name: string; node: string; status: string; disks: Disk[]; snapshots: Snap[]; deleted?: boolean; remembered_vm_id?: number | null };
type UnmappedStorage = { storage: string; vg: string; node: string; pv_device: string; wwn: string; reason: string };
type InventoryStorage = { storage: string; type: string; vg: string; pure_connection_id: number | null };
type Tree = { proxmox_connection_id: number; vms: VM[]; unmapped_vm_count: number; storages?: InventoryStorage[]; unmapped_storages: UnmappedStorage[]; node_errors: Record<string, string> };
type Pm = { id: number; name: string };

const CACHE_PREFIX = "pps.inventory.tree.v1:";

function readCachedTree(id: number | null): { data: Tree; updatedAt: number } | null {
  if (id == null) return null;
  try {
    const raw = localStorage.getItem(CACHE_PREFIX + id);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { data: Tree; updatedAt: number };
    return parsed?.data ? parsed : null;
  } catch { return null; }
}

function writeCachedTree(id: number, data: Tree): void {
  try {
    localStorage.setItem(CACHE_PREFIX + id, JSON.stringify({ data, updatedAt: Date.now() }));
  } catch { /* quota / serialization — ignore */ }
}

export default function InventoryPage() {
  const { data: clusters = [] } = useQuery<Pm[]>({
    queryKey: ["proxmox"], queryFn: async () => (await api.get("/connections/proxmox")).data,
  });
  const [pmId, setPmId] = useState<number | null>(null);
  const [filter, setFilter] = useState("");
  const [onlyMapped, setOnlyMapped] = useState(false);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [diagOpen, setDiagOpen] = useState(false);
  const [target, setTarget] = useState<{ vm: VM; snap: Snap } | null>(null);

  const chosen = pmId ?? clusters[0]?.id ?? null;
  const cached = useMemo(() => readCachedTree(chosen), [chosen]);

  const { data: tree, isFetching, refetch, error, dataUpdatedAt } = useQuery<Tree>({
    queryKey: ["tree", chosen],
    queryFn: async () => {
      const data = (await api.get(`/inventory/${chosen}/tree`)).data as Tree;
      if (chosen != null) writeCachedTree(chosen, data);
      return data;
    },
    enabled: chosen != null,
    initialData: cached?.data,
    // Render cached data immediately, but force an async background refresh.
    initialDataUpdatedAt: cached?.updatedAt ?? 0,
    staleTime: 0,
  });

  const vms = useMemo(() => {
    if (!tree) return [];
    const q = filter.toLowerCase();
    return tree.vms.filter((v) => {
      if (q && !v.name.toLowerCase().includes(q) && !String(v.vmid).includes(q)) return false;
      if (onlyMapped && !v.disks.some((d) => d.pure_volume)) return false;
      return true;
    });
  }, [tree, filter, onlyMapped]);

  const showingCached = !!cached && isFetching;
  const cacheAge = dataUpdatedAt ? new Date(dataUpdatedAt) : null;

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-3 flex-wrap">
        <label className="label m-0">Cluster</label>
        <select className="input w-64" value={chosen ?? ""}
                onChange={(e) => setPmId(Number(e.target.value))}>
          {clusters.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
        </select>
        <input className="input w-72" placeholder="filter by name/vmid"
               value={filter} onChange={(e) => setFilter(e.target.value)} />
        <label className="text-xs text-muted flex items-center gap-1 select-none">
          <input type="checkbox" checked={onlyMapped}
                 onChange={(e) => setOnlyMapped(e.target.checked)} />
          Only mapped
        </label>
        <button className="btn" onClick={() => refetch()} disabled={isFetching}>
          {isFetching ? "Loading..." : "Refresh"}
        </button>
        {tree && <span className="text-xs text-muted">
          {tree.vms.length} VMs, {tree.unmapped_vm_count} unmapped
        </span>}
        {showingCached && (
          <span className="text-xs text-warn">
            showing cached{cacheAge ? ` (${cacheAge.toLocaleTimeString()})` : ""} — refreshing...
          </span>
        )}
      </div>

      {error && <div className="text-err text-sm">{(error as any).response?.data?.detail || String(error)}</div>}

      {tree && (tree.unmapped_storages.length > 0 || Object.keys(tree.node_errors).length > 0) && (
        <div className="card text-xs">
          <div
            className="flex items-center gap-2 cursor-pointer select-none"
            onClick={() => setDiagOpen((v) => !v)}
          >
            <span className="w-4 text-subtle">{diagOpen ? "▾" : "▸"}</span>
            <span className="text-strong">Mapping diagnostics</span>
            <span className="text-subtle">
              ({tree.unmapped_storages.length} unmapped storage{tree.unmapped_storages.length === 1 ? "" : "s"}
              {Object.keys(tree.node_errors).length > 0
                ? `, ${Object.keys(tree.node_errors).length} node error${Object.keys(tree.node_errors).length === 1 ? "" : "s"}`
                : ""})
            </span>
          </div>
          {diagOpen && (
            <div className="mt-2">
              {Object.entries(tree.node_errors).map(([n, e]) => (
                <div key={n} className="text-err">SSH error on {n}: {e}</div>
              ))}
              {tree.unmapped_storages.length > 0 && (
                <>
                  <div className="text-muted mb-1">
                    LVM storage(s) not linked to any configured Pure array:
                  </div>
                  {tree.unmapped_storages.map((u) => (
                    <div key={`${u.node}:${u.vg}`} className="text-strong">
                      <span className="pill">{u.node}</span>
                      <span className="pill">{u.storage}</span>
                      <span className="text-subtle">vg={u.vg} pv={u.pv_device}</span>
                      <span className="text-warn ml-2">{u.reason}</span>
                    </div>
                  ))}
                </>
              )}
            </div>
          )}
        </div>
      )}

      <div className="card">
        {vms.length === 0 && !isFetching && <div className="text-muted text-sm">No VMs.</div>}
        <div className="flex flex-col">
          {vms.map((vm) => {
            // VMIDs can repeat in the tree: a live VM and one or more
            // remembered (deleted) incarnations may share the same VMID.
            // Disambiguate the React key and expand-state key by mixing
            // in the remembered_vm_id for deleted rows.
            const rowKey = vm.deleted
              ? `d${vm.remembered_vm_id ?? vm.vmid}`
              : `l${vm.vmid}`;
            const open = expanded[rowKey];
            const mapped = vm.disks.some((d) => d.pure_volume);
            return (
              <div key={rowKey} className="border-b border-default last:border-0">
                <div className="tree-row" onClick={() => setExpanded({ ...expanded, [rowKey]: !open })}>
                  <span className="w-4 text-subtle">{open ? "▾" : "▸"}</span>
                  <span className="font-medium">{vm.name}</span>
                  <span className="pill">{vm.vmid}</span>
                  <span className="pill">{vm.node}</span>
                  {/* Suppress the runtime status pill on deleted VMs:
                      ``vm.status`` is the cached value from the last
                      live refresh, so a VM that was running at the
                      moment it got destroyed would otherwise keep the
                      "running" pill forever. */}
                  {!vm.deleted && <span className="pill">{vm.status}</span>}
                  {vm.deleted && (
                    <span
                      className="pill pill-err"
                      title="VM has been removed from Proxmox; restore is only possible as a new VM from remembered config."
                    >
                      deleted
                    </span>
                  )}
                  {!mapped && <span className="pill pill-warn">unmapped</span>}
                  <span className="ml-auto text-xs text-muted">{vm.snapshots.length} snapshots</span>
                </div>
                {open && (
                  <div className="pl-8 pb-2">
                    <div className="text-xs text-muted mb-1">Disks</div>
                    {vm.disks.map((d) => (
                      <div key={d.key} className="text-xs text-strong flex gap-2 flex-wrap">
                        <span className="pill">{d.key}</span>
                        <span>{d.storage}:{d.volume}</span>
                        {d.size && <span className="text-subtle">({d.size})</span>}
                        {d.pure_volume && <span className="pill pill-ok">pure:{d.pure_volume}</span>}
                        {!d.pure_volume && d.unmapped_reason && (
                          <span className="text-warn">{d.unmapped_reason}</span>
                        )}
                      </div>
                    ))}
                    <div className="text-xs text-muted mt-2 mb-1">Snapshots</div>
                    {vm.snapshots.length === 0 && <div className="text-xs text-subtle">No snapshots on mapped volumes.</div>}
                    {vm.snapshots.map((s) => (
                      <div key={s.name} className="tree-row">
                        <span className="w-4" />
                        <span className="font-mono text-xs">{s.name}</span>
                        {s.created && <span className="text-xs text-subtle">{new Date(s.created).toLocaleString()}</span>}
                        {s.predates_disk && (
                          <span
                            className="pill pill-err"
                            title="This snapshot was taken before one of the VM's current disks was first observed; it cannot contain that disk and restore is disabled."
                          >
                            predates disk
                          </span>
                        )}
                        <div className="ml-auto">
                          <button
                            className="btn"
                            onClick={() => setTarget({ vm, snap: s })}
                            disabled={!!s.predates_disk}
                            title={s.predates_disk ? "Snapshot predates this VM's disk" : undefined}
                          >
                            Restore...
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {target && chosen != null && (
        <RestoreDialog
          vm={target.vm}
          snapshot={target.snap}
          proxmoxConnectionId={chosen}
          storages={tree?.storages || []}
          onClose={() => setTarget(null)}
        />
      )}
    </div>
  );
}
