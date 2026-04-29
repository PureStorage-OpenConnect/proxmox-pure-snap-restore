import {
  createContext,
  ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";

export type ThemePreference = "auto" | "light" | "dark";
export type ResolvedTheme = "light" | "dark";

type Ctx = {
  preference: ThemePreference;
  resolved: ResolvedTheme;
  setPreference: (p: ThemePreference) => void;
  cycle: () => void;
};

const STORAGE_KEY = "pps.theme";
const ThemeCtx = createContext<Ctx | null>(null);

function readInitial(): ThemePreference {
  try {
    const s = localStorage.getItem(STORAGE_KEY);
    if (s === "light" || s === "dark" || s === "auto") return s;
  } catch { /* ignore */ }
  return "auto";
}

function resolve(p: ThemePreference): ResolvedTheme {
  if (p === "light" || p === "dark") return p;
  if (typeof window === "undefined") return "dark";
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function apply(r: ResolvedTheme): void {
  const root = document.documentElement;
  if (r === "dark") root.classList.add("dark");
  else root.classList.remove("dark");
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [preference, setPreferenceState] = useState<ThemePreference>(() => readInitial());
  const [resolved, setResolved] = useState<ResolvedTheme>(() => resolve(readInitial()));

  useEffect(() => {
    const recompute = () => {
      const r = resolve(preference);
      setResolved(r);
      apply(r);
    };
    recompute();
    if (preference !== "auto") return;
    const mql = window.matchMedia("(prefers-color-scheme: dark)");
    const listener = () => recompute();
    mql.addEventListener("change", listener);
    return () => mql.removeEventListener("change", listener);
  }, [preference]);

  const setPreference = useCallback((p: ThemePreference) => {
    try { localStorage.setItem(STORAGE_KEY, p); } catch { /* ignore */ }
    setPreferenceState(p);
  }, []);

  const cycle = useCallback(() => {
    setPreference(
      preference === "auto" ? "light" : preference === "light" ? "dark" : "auto",
    );
  }, [preference, setPreference]);

  const value = useMemo<Ctx>(
    () => ({ preference, resolved, setPreference, cycle }),
    [preference, resolved, setPreference, cycle],
  );

  return <ThemeCtx.Provider value={value}>{children}</ThemeCtx.Provider>;
}

export function useTheme(): Ctx {
  const v = useContext(ThemeCtx);
  if (!v) throw new Error("useTheme must be used within ThemeProvider");
  return v;
}
