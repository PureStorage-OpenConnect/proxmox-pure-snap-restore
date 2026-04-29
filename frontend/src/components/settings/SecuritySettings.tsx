import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";

type TlsStatus = {
  present: boolean;
  subject?: string | null;
  issuer?: string | null;
  not_before?: string | null;
  not_after?: string | null;
  fingerprint_sha256?: string | null;
  self_signed?: boolean | null;
  san?: string[] | null;
  error?: string | null;
  reload_error?: string | null;
};

export default function SecuritySettings() {
  const qc = useQueryClient();
  const { data: status } = useQuery<TlsStatus>({
    queryKey: ["tls-status"],
    queryFn: async () => (await api.get("/security/tls")).data,
  });
  const [certFile, setCertFile] = useState<File | null>(null);
  const [keyFile, setKeyFile] = useState<File | null>(null);
  const [reloadAfter, setReloadAfter] = useState(true);
  const [cn, setCn] = useState("proxmox-pure-snap-restore");
  const [days, setDays] = useState(825);
  const [msg, setMsg] = useState<string | null>(null);

  const upload = useMutation({
    mutationFn: async () => {
      if (!certFile || !keyFile) throw new Error("select both cert and key files");
      const fd = new FormData();
      fd.append("cert", certFile);
      fd.append("key", keyFile);
      fd.append("reload", String(reloadAfter));
      const r = await api.post("/security/tls/upload", fd, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      return r.data as TlsStatus;
    },
    onSuccess: (s) => {
      setMsg(s.reload_error
        ? `Saved. ${s.reload_error}`
        : reloadAfter
          ? "Saved and signalled nginx to reload."
          : "Saved. Restart frontend to apply.");
      setCertFile(null);
      setKeyFile(null);
      qc.invalidateQueries({ queryKey: ["tls-status"] });
    },
    onError: (e: any) => setMsg(`✖ ${e?.response?.data?.detail ?? e.message}`),
  });

  const regenerate = useMutation({
    mutationFn: async () => {
      const r = await api.post("/security/tls/regenerate", {
        common_name: cn, days, reload: reloadAfter,
      });
      return r.data as TlsStatus;
    },
    onSuccess: (s) => {
      setMsg(s.reload_error
        ? `Generated. ${s.reload_error}`
        : reloadAfter
          ? "Generated self-signed cert and signalled nginx to reload."
          : "Generated self-signed cert. Restart frontend to apply.");
      qc.invalidateQueries({ queryKey: ["tls-status"] });
    },
    onError: (e: any) => setMsg(`✖ ${e?.response?.data?.detail ?? e.message}`),
  });

  const reload = useMutation({
    mutationFn: async () => (await api.post("/security/tls/reload")).data,
    onSuccess: (r: { ok: boolean; detail?: string }) =>
      setMsg(r.ok ? `✔ ${r.detail}` : `✖ ${r.detail}`),
    onError: (e: any) => setMsg(`✖ ${e?.response?.data?.detail ?? e.message}`),
  });

  const fmt = (s?: string | null) => (s ? new Date(s).toLocaleString() : "—");

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <div className="card">
        <h2 className="font-semibold mb-3">Current certificate</h2>
        {!status?.present && (
          <div className="text-sm text-muted">No certificate on disk yet.</div>
        )}
        {status?.present && status.error && (
          <div className="text-sm text-red-500">Failed to parse: {status.error}</div>
        )}
        {status?.present && !status.error && (
          <div className="text-sm flex flex-col gap-1">
            <div><span className="text-muted">Subject:</span> {status.subject}</div>
            <div><span className="text-muted">Issuer:</span> {status.issuer}</div>
            <div><span className="text-muted">Valid:</span> {fmt(status.not_before)} → {fmt(status.not_after)}</div>
            <div><span className="text-muted">SHA-256:</span> <code className="text-xs">{status.fingerprint_sha256}</code></div>
            {status.san && status.san.length > 0 &&
              <div><span className="text-muted">SAN:</span> {status.san.join(", ")}</div>}
            {status.self_signed && <span className="pill">self-signed</span>}
          </div>
        )}
        <div className="mt-4 flex gap-2">
          <button className="btn-outline" disabled={reload.isPending}
                  onClick={() => reload.mutate()}>Reload nginx now</button>
        </div>
        {msg && <div className="text-xs mt-3 text-muted whitespace-pre-wrap">{msg}</div>}
      </div>

      <div className="card flex flex-col gap-4">
        <div>
          <h2 className="font-semibold mb-3">Upload certificate</h2>
          <div className="flex flex-col gap-3">
            <div><label className="label">Certificate (PEM, full chain)</label>
              <input className="input" type="file" accept=".pem,.crt,.cer,application/x-pem-file"
                     onChange={(e) => setCertFile(e.target.files?.[0] ?? null)} /></div>
            <div><label className="label">Private key (PEM, unencrypted)</label>
              <input className="input" type="file" accept=".pem,.key,application/x-pem-file"
                     onChange={(e) => setKeyFile(e.target.files?.[0] ?? null)} /></div>
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={reloadAfter}
                     onChange={(e) => setReloadAfter(e.target.checked)} />
              Reload nginx after saving
            </label>
            <div>
              <button className="btn" disabled={upload.isPending || !certFile || !keyFile}
                      onClick={() => upload.mutate()}>Save certificate</button>
            </div>
          </div>
        </div>

        <div className="border-t border-default pt-4">
          <h2 className="font-semibold mb-3">Generate self-signed</h2>
          <div className="flex flex-col gap-3">
            <div className="grid grid-cols-3 gap-2">
              <div className="col-span-2"><label className="label">Common name</label>
                <input className="input" value={cn}
                       onChange={(e) => setCn(e.target.value)} /></div>
              <div><label className="label">Days valid</label>
                <input className="input" type="number" value={days}
                       onChange={(e) => setDays(Number(e.target.value))} /></div>
            </div>
            <div>
              <button className="btn-outline" disabled={regenerate.isPending}
                      onClick={() => regenerate.mutate()}>Generate &amp; install</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
