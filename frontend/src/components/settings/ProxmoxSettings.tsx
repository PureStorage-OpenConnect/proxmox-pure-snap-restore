import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";

type PureArrayLink = {
  pure_connection_id: number;
  pure_host_group: string | null;
};
type Proxmox = {
  id: number; name: string; host: string; port: number; auth_mode: string;
  username: string; token_name: string | null; verify_ssl: boolean;
  ssh_credential_id: number | null;
  pure_arrays: PureArrayLink[];
  node_ssh_suffix: string | null;
};
type Ref = { id: number; name: string };

type FormPureLink = { pure_connection_id: number | null; pure_host_group: string };

const empty = {
  name: "", host: "", port: 8006, verify_ssl: false,
  auth_mode: "token", username: "root@pam", token_name: "", secret: "",
  ssh_credential_id: null as number | null,
  pure_arrays: [] as FormPureLink[],
  node_ssh_suffix: "",
};

export default function ProxmoxSettings() {
  const qc = useQueryClient();
  const { data: rows = [] } = useQuery<Proxmox[]>({
    queryKey: ["proxmox"], queryFn: async () => (await api.get("/connections/proxmox")).data,
  });
  const { data: ssh = [] } = useQuery<Ref[]>({
    queryKey: ["ssh"], queryFn: async () => (await api.get("/connections/ssh")).data,
  });
  const { data: pure = [] } = useQuery<Ref[]>({
    queryKey: ["pure"], queryFn: async () => (await api.get("/connections/pure")).data,
  });
  const [form, setForm] = useState({ ...empty });
  const [editingId, setEditingId] = useState<number | null>(null);
  const [result, setResult] = useState<Record<number, string>>({});

  function buildPayload(): Record<string, unknown> {
    const { secret, token_name, node_ssh_suffix, pure_arrays, ...rest } = form;
    const payload: Record<string, unknown> = {
      ...rest,
      token_name: token_name || null,
      node_ssh_suffix: node_ssh_suffix || null,
      pure_arrays: pure_arrays
        .filter((p) => p.pure_connection_id !== null)
        .map((p) => ({
          pure_connection_id: p.pure_connection_id as number,
          pure_host_group: p.pure_host_group ? p.pure_host_group : null,
        })),
    };
    if (secret) payload.secret = secret;
    return payload;
  }

  const create = useMutation({
    mutationFn: async () =>
      (await api.post("/connections/proxmox", buildPayload())).data,
    onSuccess: () => { setForm({ ...empty }); qc.invalidateQueries({ queryKey: ["proxmox"] }); },
  });
  const update = useMutation({
    mutationFn: async () =>
      (await api.patch(`/connections/proxmox/${editingId}`, buildPayload())).data,
    onSuccess: () => {
      setEditingId(null);
      setForm({ ...empty });
      qc.invalidateQueries({ queryKey: ["proxmox"] });
    },
  });
  const del = useMutation({
    mutationFn: async (id: number) => api.delete(`/connections/proxmox/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["proxmox"] }),
  });

  function startEdit(r: Proxmox) {
    setEditingId(r.id);
    setForm({
      name: r.name,
      host: r.host,
      port: r.port,
      verify_ssl: r.verify_ssl,
      auth_mode: r.auth_mode,
      username: r.username,
      token_name: r.token_name ?? "",
      secret: "",
      ssh_credential_id: r.ssh_credential_id,
      pure_arrays: r.pure_arrays.map((p) => ({
        pure_connection_id: p.pure_connection_id,
        pure_host_group: p.pure_host_group ?? "",
      })),
      node_ssh_suffix: r.node_ssh_suffix ?? "",
    });
  }

  function addPureRow() {
    setForm({
      ...form,
      pure_arrays: [...form.pure_arrays, { pure_connection_id: null, pure_host_group: "" }],
    });
  }
  function removePureRow(idx: number) {
    setForm({
      ...form,
      pure_arrays: form.pure_arrays.filter((_, i) => i !== idx),
    });
  }
  function setPureRow(idx: number, patch: Partial<FormPureLink>) {
    setForm({
      ...form,
      pure_arrays: form.pure_arrays.map((row, i) =>
        i === idx ? { ...row, ...patch } : row
      ),
    });
  }
  const pureNameById = (id: number | null) =>
    id == null ? "" : (pure.find((p) => p.id === id)?.name ?? `#${id}`);
  function cancelEdit() {
    setEditingId(null);
    setForm({ ...empty });
  }

  async function test(id: number) {
    const r = await api.post(`/connections/proxmox/${id}/test`);
    setResult((m) => ({ ...m, [id]: r.data.ok ? `✔ ${r.data.detail}` : `✖ ${r.data.detail}` }));
  }

  const editing = editingId !== null;

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <div className="card">
        <h2 className="font-semibold mb-3">{editing ? "Edit Proxmox cluster" : "Add Proxmox cluster"}</h2>
        <div className="flex flex-col gap-3">
          <div><label className="label">Name</label>
            <input className="input" value={form.name}
                   onChange={(e) => setForm({ ...form, name: e.target.value })} /></div>
          <div className="grid grid-cols-3 gap-2">
            <div className="col-span-2"><label className="label">Host</label>
              <input className="input" value={form.host}
                     onChange={(e) => setForm({ ...form, host: e.target.value })} /></div>
            <div><label className="label">Port</label>
              <input className="input" type="number" value={form.port}
                     onChange={(e) => setForm({ ...form, port: Number(e.target.value) })} /></div>
          </div>
          <div><label className="label">Auth mode</label>
            <select className="input" value={form.auth_mode}
                    onChange={(e) => setForm({ ...form, auth_mode: e.target.value })}>
              <option value="token">API token</option>
              <option value="password">Password</option>
            </select></div>
          <div><label className="label">User (e.g. root@pam)</label>
            <input className="input" value={form.username}
                   onChange={(e) => setForm({ ...form, username: e.target.value })} /></div>
          {form.auth_mode === "token" && (
            <div><label className="label">Token name</label>
              <input className="input" value={form.token_name}
                     onChange={(e) => setForm({ ...form, token_name: e.target.value })} /></div>
          )}
          <div><label className="label">
              {form.auth_mode === "token" ? "Token value" : "Password"}
              {editing ? " (leave blank to keep unchanged)" : ""}
            </label>
            <input className="input" type="password" value={form.secret}
                   onChange={(e) => setForm({ ...form, secret: e.target.value })} /></div>

          <div><label className="label">SSH credential (for nodes)</label>
            <select className="input" value={form.ssh_credential_id ?? ""}
                    onChange={(e) => setForm({ ...form, ssh_credential_id: e.target.value ? Number(e.target.value) : null })}>
              <option value="">(none)</option>
              {ssh.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select></div>
          <div>
            <div className="flex items-center justify-between mb-1">
              <label className="label mb-0">Pure FlashArrays</label>
              <button type="button" className="btn-outline" onClick={addPureRow}>
                + Add array
              </button>
            </div>
            {form.pure_arrays.length === 0 && (
              <div className="text-xs text-muted mb-2">
                No arrays linked. Add at least one to enable inventory and restores.
              </div>
            )}
            <div className="flex flex-col gap-2">
              {form.pure_arrays.map((row, idx) => {
                const otherIds = form.pure_arrays
                  .filter((_, i) => i !== idx)
                  .map((r2) => r2.pure_connection_id);
                return (
                  <div key={idx} className="grid grid-cols-12 gap-2 items-end">
                    <div className="col-span-5">
                      <label className="label">Array</label>
                      <select className="input"
                              value={row.pure_connection_id ?? ""}
                              onChange={(e) => setPureRow(idx, {
                                pure_connection_id: e.target.value ? Number(e.target.value) : null,
                              })}>
                        <option value="">(select)</option>
                        {pure
                          .filter((s) => !otherIds.includes(s.id))
                          .map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                      </select>
                    </div>
                    <div className="col-span-6">
                      <label className="label">Host group on this array</label>
                      <input className="input" value={row.pure_host_group}
                             placeholder="(auto: match by initiator)"
                             onChange={(e) => setPureRow(idx, { pure_host_group: e.target.value })} />
                    </div>
                    <div className="col-span-1">
                      <button type="button" className="btn-danger w-full"
                              onClick={() => removePureRow(idx)}>×</button>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
          <div><label className="label">Node SSH suffix (optional, e.g. .example.com)</label>
            <input className="input" placeholder=".example.com" value={form.node_ssh_suffix}
                   onChange={(e) => setForm({ ...form, node_ssh_suffix: e.target.value })} /></div>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={form.verify_ssl}
                   onChange={(e) => setForm({ ...form, verify_ssl: e.target.checked })} />
            Verify SSL
          </label>
          <div className="flex gap-2">
            {editing ? (
              <>
                <button className="btn" disabled={update.isPending}
                        onClick={() => update.mutate()}>Save</button>
                <button className="btn-outline" onClick={cancelEdit}>Cancel</button>
              </>
            ) : (
              <button className="btn" disabled={create.isPending}
                      onClick={() => create.mutate()}>Add</button>
            )}
          </div>
        </div>
      </div>

      <div className="card">
        <h2 className="font-semibold mb-3">Configured clusters</h2>
        <div className="flex flex-col gap-2">
          {rows.length === 0 && <div className="text-sm text-muted">None yet.</div>}
          {rows.map((r) => (
            <div key={r.id} className="border border-default rounded p-3">
              <div className="flex items-center gap-2 flex-wrap">
                <div className="font-medium">{r.name}</div>
                <span className="pill">{r.host}:{r.port}</span>
                <span className="pill">{r.auth_mode}</span>
                {r.pure_arrays.map((p) => (
                  <span key={p.pure_connection_id} className="pill">
                    {pureNameById(p.pure_connection_id)}
                    {p.pure_host_group ? ` · hg:${p.pure_host_group}` : ""}
                  </span>
                ))}
                <div className="ml-auto flex gap-2">
                  <button className="btn-outline" onClick={() => test(r.id)}>Test</button>
                  <button className="btn-outline" onClick={() => startEdit(r)}>Edit</button>
                  <button className="btn-danger" onClick={() => del.mutate(r.id)}>Delete</button>
                </div>
              </div>
              {result[r.id] && <div className="text-xs mt-2 text-muted">{result[r.id]}</div>}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
