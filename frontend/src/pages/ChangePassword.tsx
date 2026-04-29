import { FormEvent, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth } from "../lib/auth";

export default function ChangePasswordPage() {
  const { user, refreshUser, logout } = useAuth();
  const nav = useNavigate();
  const forced = !!user?.must_change_password;
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    if (next.length < 8) {
      setErr("New password must be at least 8 characters.");
      return;
    }
    if (next !== confirm) {
      setErr("Password confirmation does not match.");
      return;
    }
    setBusy(true);
    try {
      await api.post("/auth/change-password", {
        current_password: current,
        new_password: next,
      });
      await refreshUser();
      nav("/inventory", { replace: true });
    } catch (ex: any) {
      const detail = ex?.response?.data?.detail;
      let msg: string;
      if (typeof detail === "string") msg = detail;
      else if (Array.isArray(detail)) msg = detail.map((d) => d?.msg || JSON.stringify(d)).join("; ");
      else if (detail) msg = JSON.stringify(detail);
      else msg = "Change password failed";
      setErr(msg);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center">
      <form onSubmit={submit} className="card w-96 flex flex-col gap-3">
        <h1 className="text-lg font-semibold">
          {forced ? "Set a new password" : "Change password"}
        </h1>
        {forced && (
          <p className="text-xs text-muted">
            This account was seeded with a blank password. Pick a new one to continue.
          </p>
        )}
        <div>
          <label className="label">Current password</label>
          <input
            type="password"
            className="input"
            value={current}
            onChange={(e) => setCurrent(e.target.value)}
            autoFocus={!forced}
          />
          {forced && (
            <div className="text-[11px] text-subtle mt-1">
              Leave blank if the initial password is blank.
            </div>
          )}
        </div>
        <div>
          <label className="label">New password</label>
          <input
            type="password"
            className="input"
            value={next}
            onChange={(e) => setNext(e.target.value)}
            autoFocus={forced}
          />
        </div>
        <div>
          <label className="label">Confirm new password</label>
          <input
            type="password"
            className="input"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />
        </div>
        {err && <div className="text-err text-sm">{err}</div>}
        <div className="flex items-center gap-2">
          <button type="submit" className="btn" disabled={busy}>
            {busy ? "Saving..." : "Save password"}
          </button>
          <button
            type="button"
            className="btn-outline"
            onClick={() => {
              logout();
              nav("/login", { replace: true });
            }}
          >
            Sign out
          </button>
        </div>
      </form>
    </div>
  );
}
