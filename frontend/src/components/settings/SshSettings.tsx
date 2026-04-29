import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";

type Ssh = { id: number; name: string; username: string; has_private_key: boolean; has_password: boolean; strict_host_key: boolean };

const empty = {
  name: "", username: "root", private_key: "", passphrase: "", password: "",
  known_hosts: "", strict_host_key: false,
};

export default function SshSettings() {
  const qc = useQueryClient();
  const { data: rows = [] } = useQuery<Ssh[]>({
    queryKey: ["ssh"],
    queryFn: async () => (await api.get("/connections/ssh")).data,
  });
  const [form, setForm] = useState({ ...empty });
  const [editingId, setEditingId] = useState<number | null>(null);
  const [testHost, setTestHost] = useState<Record<number, string>>({});
  const [result, setResult] = useState<Record<number, string>>({});

  const create = useMutation({
    mutationFn: async () => (await api.post("/connections/ssh", form)).data,
    onSuccess: () => { setForm({ ...empty }); qc.invalidateQueries({ queryKey: ["ssh"] }); },
  });
  const update = useMutation({
    mutationFn: async () => {
      const { private_key, passphrase, password, ...rest } = form;
      const payload: Record<string, unknown> = { ...rest };
      if (private_key) payload.private_key = private_key;
      if (passphrase) payload.passphrase = passphrase;
      if (password) payload.password = password;
      return (await api.patch(`/connections/ssh/${editingId}`, payload)).data;
    },
    onSuccess: () => {
      setEditingId(null);
      setForm({ ...empty });
      qc.invalidateQueries({ queryKey: ["ssh"] });
    },
  });
  const del = useMutation({
    mutationFn: async (id: number) => api.delete(`/connections/ssh/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ssh"] }),
  });

  function startEdit(r: Ssh) {
    setEditingId(r.id);
    setForm({
      name: r.name,
      username: r.username,
      private_key: "",
      passphrase: "",
      password: "",
      known_hosts: "",
      strict_host_key: r.strict_host_key,
    });
  }
  function cancelEdit() {
    setEditingId(null);
    setForm({ ...empty });
  }

  async function test(id: number) {
    const host = testHost[id];
    if (!host) return;
    const r = await api.post(`/connections/ssh/${id}/test`, null, { params: { host } });
    setResult((m) => ({ ...m, [id]: r.data.ok ? `✔ ${r.data.detail}` : `✖ ${r.data.detail}` }));
  }

  const editing = editingId !== null;
  const secretHint = editing ? " (leave blank to keep unchanged)" : "";

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <div className="card">
        <h2 className="font-semibold mb-3">{editing ? "Edit SSH credential" : "Add SSH credential"}</h2>
        <div className="flex flex-col gap-3">
          <div><label className="label">Name</label>
            <input className="input" value={form.name}
                   onChange={(e) => setForm({ ...form, name: e.target.value })} /></div>
          <div><label className="label">Username</label>
            <input className="input" value={form.username}
                   onChange={(e) => setForm({ ...form, username: e.target.value })} /></div>
          <div><label className="label">Private key (PEM){secretHint}</label>
            <textarea className="input font-mono text-xs h-32" value={form.private_key}
                      onChange={(e) => setForm({ ...form, private_key: e.target.value })} /></div>
          <div><label className="label">Passphrase (optional){secretHint}</label>
            <input className="input" type="password" value={form.passphrase}
                   onChange={(e) => setForm({ ...form, passphrase: e.target.value })} /></div>
          <div><label className="label">Password (alt to key){secretHint}</label>
            <input className="input" type="password" value={form.password}
                   onChange={(e) => setForm({ ...form, password: e.target.value })} /></div>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={form.strict_host_key}
                   onChange={(e) => setForm({ ...form, strict_host_key: e.target.checked })} />
            Strict host key checking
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
        <h2 className="font-semibold mb-3">Configured credentials</h2>
        <div className="flex flex-col gap-2">
          {rows.length === 0 && <div className="text-sm text-muted">None yet.</div>}
          {rows.map((r) => (
            <div key={r.id} className="border border-default rounded p-3">
              <div className="flex items-center gap-2 flex-wrap">
                <div className="font-medium">{r.name}</div>
                <span className="pill">{r.username}</span>
                {r.has_private_key && <span className="pill">key</span>}
                {r.has_password && <span className="pill">pw</span>}
                <div className="ml-auto flex gap-2">
                  <input className="input w-40" placeholder="test host"
                         value={testHost[r.id] || ""}
                         onChange={(e) => setTestHost({ ...testHost, [r.id]: e.target.value })} />
                  <button className="btn-outline" onClick={() => test(r.id)}>Test</button>
                  <button className="btn-outline" onClick={() => startEdit(r)}>Edit</button>
                  <button className="btn-danger" onClick={() => del.mutate(r.id)}>Delete</button>
                </div>
              </div>
              {result[r.id] && <pre className="text-xs mt-2 whitespace-pre-wrap text-muted">{result[r.id]}</pre>}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
