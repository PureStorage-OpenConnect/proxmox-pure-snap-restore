import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";

type Job = {
  id: number; kind: string; status: string;
  source_vmid: number; source_node: string;
  target_vmid: number | null; target_node: string | null;
  snapshot_ref: string; error: string | null;
  created_at: string; updated_at: string;
};

type JobDetail = Job & { log: string; options_json: string };

export default function JobsPage() {
  const [selected, setSelected] = useState<number | null>(null);

  const jobsQ = useQuery<Job[]>({
    queryKey: ["jobs"],
    queryFn: async () => (await api.get("/restore")).data,
    refetchInterval: 3000,
  });

  const detailQ = useQuery<JobDetail>({
    queryKey: ["job", selected],
    queryFn: async () => (await api.get(`/restore/${selected}`)).data,
    enabled: selected != null,
    refetchInterval: (q) => {
      const d = q.state.data as JobDetail | undefined;
      return d && (d.status === "running" || d.status === "pending") ? 1000 : false;
    },
  });

  // Auto-scroll the log pane to the bottom as new lines stream in, but only
  // while the user is already near the bottom (don't steal their scroll).
  const logRef = useRef<HTMLPreElement | null>(null);
  const logLen = detailQ.data?.log?.length ?? 0;
  useEffect(() => {
    const el = logRef.current;
    if (!el) return;
    const nearBottom =
      el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    if (nearBottom) {
      el.scrollTop = el.scrollHeight;
    }
  }, [logLen]);

  return (
    <div className="grid grid-cols-1 lg:grid-cols-[380px,1fr] gap-4">
      <div className="card">
        <h2 className="font-semibold mb-3">Restore jobs</h2>
        <div className="flex flex-col gap-1 max-h-[70vh] overflow-auto">
          {jobsQ.data?.length === 0 && <div className="text-sm text-muted">No jobs yet.</div>}
          {jobsQ.data?.map((j) => (
            <button
              key={j.id}
              className={`text-left px-3 py-2 rounded border hover:surface-2 ${
                selected === j.id ? "border-brand" : "border-default"
              }`}
              onClick={() => setSelected(j.id)}
            >
              <div className="flex items-center gap-2">
                <span className="font-mono text-xs">#{j.id}</span>
                <span className="pill">{j.kind}</span>
                <span className={`pill ${
                  j.status === "success" ? "pill-ok" :
                  j.status === "failed" ? "pill-err" :
                  j.status === "running" ? "pill-warn" :
                  ""
                }`}>{j.status}</span>
              </div>
              <div className="text-xs text-muted mt-1">
                vm {j.source_vmid} → {j.target_vmid ?? "?"} on {j.source_node}
              </div>
              <div className="text-[10px] text-subtle truncate">{j.snapshot_ref}</div>
            </button>
          ))}
        </div>
      </div>

      <div className="card">
        {!selected && <div className="text-muted text-sm">Select a job.</div>}
        {detailQ.data && (
          <>
            <div className="flex items-center gap-2 mb-3">
              <h2 className="font-semibold">Job #{detailQ.data.id}</h2>
              <span className="pill">{detailQ.data.kind}</span>
              <span className="pill">{detailQ.data.status}</span>
            </div>
            <div className="text-xs text-muted mb-2">
              snapshot: <span className="font-mono">{detailQ.data.snapshot_ref}</span>
            </div>
            {detailQ.data.error && (
              <div className="text-err text-sm mb-2 whitespace-pre-wrap">{detailQ.data.error}</div>
            )}
            <pre
              ref={logRef}
              className="text-xs font-mono log-pane rounded p-3 h-[60vh] overflow-auto whitespace-pre-wrap"
            >
{detailQ.data.log || "(no log output yet)"}
            </pre>
          </>
        )}
      </div>
    </div>
  );
}
