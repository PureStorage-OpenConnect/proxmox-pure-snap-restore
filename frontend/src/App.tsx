import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { useAuth } from "./lib/auth";
import { useTheme } from "./lib/theme";
import LoginPage from "./pages/Login";
import SettingsPage from "./pages/Settings";
import InventoryPage from "./pages/Inventory";
import JobsPage from "./pages/Jobs";
import ChangePasswordPage from "./pages/ChangePassword";

function NavLink({ to, label }: { to: string; label: string }) {
  const loc = useLocation();
  const active = loc.pathname.startsWith(to);
  return (
    <Link to={to} className={`nav-link ${active ? "nav-link-active" : ""}`}>
      {label}
    </Link>
  );
}

function ThemeToggle() {
  const { preference, resolved, cycle } = useTheme();
  const icon =
    preference === "auto" ? (resolved === "dark" ? "🌓" : "🌗") :
    preference === "dark" ? "🌙" : "☀";
  const title =
    preference === "auto" ? `Theme: auto (${resolved})` :
    preference === "dark" ? "Theme: dark" : "Theme: light";
  const next =
    preference === "auto" ? "light" : preference === "light" ? "dark" : "auto";
  return (
    <button
      type="button"
      className="btn-outline"
      onClick={cycle}
      title={`${title} — click for ${next}`}
      aria-label={title}
    >
      <span className="mr-1">{icon}</span>
      <span className="hidden sm:inline capitalize">{preference}</span>
    </button>
  );
}

function Protected({ children }: { children: JSX.Element }) {
  const { user, loading } = useAuth();
  const loc = useLocation();
  if (loading) return <div className="p-6 text-muted">Loading...</div>;
  if (!user) return <Navigate to="/login" replace />;
  if (user.must_change_password && loc.pathname !== "/change-password") {
    return <Navigate to="/change-password" replace />;
  }
  return children;
}

function Layout({ children }: { children: JSX.Element }) {
  const { user, logout } = useAuth();
  return (
    <div className="min-h-screen flex flex-col">
      <header className="border-b border-default surface px-4 py-3 flex items-center gap-4">
        <div className="font-semibold">
          Proxmox <span className="text-brand">×</span> <span className="text-brand">Pure</span> Snap Restore
        </div>
        <nav className="flex gap-1">
          <NavLink to="/inventory" label="Inventory" />
          <NavLink to="/jobs" label="Restore Jobs" />
          <NavLink to="/settings" label="Settings" />
        </nav>
        <div className="ml-auto flex items-center gap-3 text-sm text-muted">
          <ThemeToggle />
          <span>{user?.username} ({user?.role})</span>
          <button onClick={logout} className="btn-outline">Logout</button>
        </div>
      </header>
      <main className="flex-1 p-4">{children}</main>
    </div>
  );
}

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        path="/change-password"
        element={
          <Protected>
            <ChangePasswordPage />
          </Protected>
        }
      />
      <Route
        path="/*"
        element={
          <Protected>
            <Layout>
              <Routes>
                <Route path="/" element={<Navigate to="/inventory" replace />} />
                <Route path="/inventory" element={<InventoryPage />} />
                <Route path="/jobs" element={<JobsPage />} />
                <Route path="/settings/*" element={<SettingsPage />} />
              </Routes>
            </Layout>
          </Protected>
        }
      />
    </Routes>
  );
}
