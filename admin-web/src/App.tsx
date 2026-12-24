import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { api, hasStoredSession, setSignedOutHandler, type UserRead } from "./api.ts";
import { Loading } from "./components/ui.tsx";
import { ROLE_LABELS } from "./lib.ts";
import { ApprovalsPage } from "./pages/Approvals.tsx";
import { CustomersPage } from "./pages/Customers.tsx";
import { LoginPage } from "./pages/Login.tsx";
import { OrdersPage } from "./pages/Orders.tsx";
import { OverviewPage } from "./pages/Overview.tsx";
import { TallyPage } from "./pages/Tally.tsx";
import { UsersPage } from "./pages/Users.tsx";
import { WhatsAppPage } from "./pages/WhatsApp.tsx";

type Session = { user: UserRead; signOut: () => Promise<void> };
const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const s = useContext(SessionContext);
  if (!s) throw new Error("useSession outside a signed-in page");
  return s;
}

type Route = {
  path: string;
  label: string;
  section: "Operations" | "Setup";
  adminOnly?: boolean;
  render: () => ReactNode;
};

const ROUTES: Route[] = [
  { path: "overview", label: "Overview", section: "Operations", render: () => <OverviewPage /> },
  { path: "approvals", label: "Approvals", section: "Operations", render: () => <ApprovalsPage /> },
  { path: "orders", label: "Orders", section: "Operations", render: () => <OrdersPage /> },
  { path: "customers", label: "Customers", section: "Operations", render: () => <CustomersPage /> },
  { path: "users", label: "Users", section: "Setup", adminOnly: true, render: () => <UsersPage /> },
  { path: "whatsapp", label: "WhatsApp", section: "Setup", adminOnly: true, render: () => <WhatsAppPage /> },
  { path: "tally", label: "Tally sync", section: "Setup", adminOnly: true, render: () => <TallyPage /> },
];

function useHashRoute(): string {
  const read = () => window.location.hash.replace(/^#\/?/, "").split("?")[0] || "overview";
  const [path, setPath] = useState(read);
  useEffect(() => {
    const on = () => setPath(read());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return path;
}

const STAFF_ROLES = new Set(["admin", "manager"]);

export function App() {
  const [user, setUser] = useState<UserRead | null>(null);
  const [booting, setBooting] = useState(hasStoredSession());

  const loadMe = useCallback(async () => {
    try {
      setUser(await api.me());
    } catch {
      setUser(null);
    } finally {
      setBooting(false);
    }
  }, []);

  useEffect(() => {
    setSignedOutHandler(() => setUser(null));
    if (hasStoredSession()) void loadMe();
  }, [loadMe]);

  const signOut = useCallback(async () => {
    await api.logout();
    setUser(null);
  }, []);

  if (booting) return <Loading />;
  if (!user) return <LoginPage onSignedIn={loadMe} />;
  if (!STAFF_ROLES.has(user.role)) {
    return (
      <div className="login-page">
        <div className="card login-card stack">
          <h1>Use the mobile app</h1>
          <p>
            The admin console is for admins and managers. You are signed in as{" "}
            {ROLE_LABELS[user.role] ?? user.role}.
          </p>
          <button className="btn" onClick={() => void signOut()}>
            Sign out
          </button>
        </div>
      </div>
    );
  }
  return (
    <SessionContext.Provider value={{ user, signOut }}>
      <Shell />
    </SessionContext.Provider>
  );
}

function Shell() {
  const { user, signOut } = useSession();
  const path = useHashRoute();
  const isAdmin = user.role === "admin";
  const routes = ROUTES.filter((r) => isAdmin || !r.adminOnly);
  const current = routes.find((r) => r.path === path) ?? routes[0];
  const initials = user.full_name
    .split(/\s+/)
    .map((p) => p[0])
    .join("")
    .slice(0, 2)
    .toUpperCase();

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">G</div>
          <div>
            <div className="brand-name">Gunina</div>
            <div className="brand-sub">Admin console</div>
          </div>
        </div>
        {(["Operations", "Setup"] as const).map((section) => {
          const items = routes.filter((r) => r.section === section);
          if (!items.length) return null;
          return (
            <div key={section}>
              <div className="nav-section">{section}</div>
              {items.map((r) => (
                <a
                  key={r.path}
                  href={`#/${r.path}`}
                  className={`nav-link${r.path === current.path ? " active" : ""}`}
                >
                  {r.label}
                </a>
              ))}
            </div>
          );
        })}
        <div className="sidebar-foot">
          <div className="user-chip">
            <div className="avatar">{initials}</div>
            <div>
              <div className="cell-main">{user.full_name}</div>
              <div className="cell-sub">{ROLE_LABELS[user.role] ?? user.role}</div>
            </div>
          </div>
          <button className="btn ghost sm" onClick={() => void signOut()}>
            Sign out
          </button>
        </div>
      </aside>
      <main className="main">{current.render()}</main>
    </div>
  );
}
