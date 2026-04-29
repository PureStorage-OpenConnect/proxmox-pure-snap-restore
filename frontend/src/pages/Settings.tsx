import { NavLink, Route, Routes, Navigate } from "react-router-dom";
import ProxmoxSettings from "../components/settings/ProxmoxSettings";
import PureSettings from "../components/settings/PureSettings";
import SshSettings from "../components/settings/SshSettings";
import SecuritySettings from "../components/settings/SecuritySettings";

function Tab({ to, label }: { to: string; label: string }) {
  return (
    <NavLink
      to={to}
      className={({ isActive }) =>
        `nav-link ${isActive ? "nav-link-active" : ""}`
      }
    >
      {label}
    </NavLink>
  );
}

export default function SettingsPage() {
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-2">
        <h1 className="text-lg font-semibold mr-3">Settings</h1>
        <Tab to="proxmox" label="Proxmox" />
        <Tab to="pure" label="Pure FlashArray" />
        <Tab to="ssh" label="SSH credentials" />
        <Tab to="security" label="Security" />
      </div>
      <Routes>
        <Route index element={<Navigate to="proxmox" replace />} />
        <Route path="proxmox" element={<ProxmoxSettings />} />
        <Route path="pure" element={<PureSettings />} />
        <Route path="ssh" element={<SshSettings />} />
        <Route path="security" element={<SecuritySettings />} />
      </Routes>
    </div>
  );
}
