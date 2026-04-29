import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";

type Pure = { id: number; name: string; host: string; verify_ssl: boolean };

const empty = { name: "", host: "", api_token: "", verify_ssl: false };

export default function PureSettings() {
  const qc = useQueryClient();
  const { data: rows = [] } = useQuery<Pure[]>({
    queryKey: ["pure"],
    queryFn: async () => (await api.get("/connections/pure")).data,
  });
  const [form, setForm] = useState({ ...empty });
  const [editingId, setEditingId] = useState<number | null>(null);
  const [result, setResult] = useState<Record<number, string>>({});

  const create = useMutation({
    mutationFn: async () => (await api.post("/connections/pure", form)).data,
    onSuccess: () => {
      setForm({ ...empty });
      qc.invalidateQueries({ queryKey: ["pure"] });
    },
  });
  const update = useMutation({
    mutationFn: async () => {
      const { api_token, ...rest } = form;
      const payload: Record<string, unknown> = { ...rest };
      if (api_token) payload.api_token = api_token;
      return (await api.patch(`/connections/pure/${editingId}`, payload)).data;
    },
    onSuccess: () => {
      setEditingId(null);
      setForm({ ...empty });
      qc.invalidateQueries({ queryKey: ["pure"] });
    },
  });
  const del = useMutation({
    mutationFn: async (id: number) => api.delete(`/connections/pure/${id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["pure"] }),
  });

  function startEdit(r: Pure) {
    setEditingId(r.id);
    setForm({ name: r.name, host: r.host, api_token: "", verify_ssl: r.verify_ssl });
  }
  function cancelEdit() {
    setEditingId(null);
    setForm({ ...empty });
  }

  async function test(id: number) {
    const r = await api.post(`/connections/pure/${id}/test`);
    setResult((m) => ({ ...m, [id]: r.data.ok ? `✔ ${r.data.detail}` : `✖ ${r.data.detail}` }));
  }

  const editing = editingId !== null;

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <div className="card">
        <h2 className="font-semibold mb-3">{editing ? "Edit FlashArray" : "Add FlashArray"}</h2>
        <div className="flex flex-col gap-3">
          <div><label className="label">Name</label>
            <input className="input" value={form.name}
                   onChange={(e) => setForm({ ...form, name: e.target.value })} /></div>
          <div><label className="label">Host</label>
            <input className="input" value={form.host}
                   onChange={(e) => setForm({ ...form, host: e.target.value })} /></div>
          <div><label className="label">API Token{editing ? " (leave blank to keep unchanged)" : ""}</label>
            <input className="input" value={form.api_token} type="password"
                   onChange={(e) => setForm({ ...form, api_token: e.target.value })} /></div>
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
        <h2 className="font-semibold mb-3">Configured arrays</h2>
        <div className="flex flex-col gap-2">
          {rows.length === 0 && <div className="text-sm text-muted">None yet.</div>}
          {rows.map((r) => (
            <div key={r.id} className="border border-default rounded p-3">
              <div className="flex items-center gap-2">
                <div className="font-medium">{r.name}</div>
                <span className="pill">{r.host}</span>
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
