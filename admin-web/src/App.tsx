import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { api, hasStoredSession, setSignedOutHandler, type UserRead } from "./api.ts";
import { Loading } from "./components/ui.tsx";
import { ROLE_LABELS } from "./lib.ts";
import { ApprovalsPage } from "./pages/Approvals.tsx";
import { CustomersPage } from "./pages/Customers.tsx";
import { LoginPage } from "./pages/Login.tsx";
import { OrdersPage } from "./pages/Orders.tsx";
import { OverviewPage } from "./pages/Overview.tsx";
import { BotRepliesPage } from "./pages/BotReplies.tsx";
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
  icon: ReactNode;
  adminOnly?: boolean;
  render: () => ReactNode;
};

function NavIcon({ d }: { d: string }) {
  return (
    <svg
      className="nav-icon"
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={d} />
    </svg>
  );
}

const ROUTES: Route[] = [
  {
    path: "overview",
    label: "Overview",
    section: "Operations",
    icon: <NavIcon d="M3 3h7v7H3zM14 3h7v7h-7zM14 14h7v7h-7zM3 14h7v7H3z" />,
    render: () => <OverviewPage />,
  },
  {
    path: "approvals",
    label: "Approvals",
    section: "Operations",
    icon: <NavIcon d="M9 11l3 3L22 4M21 12v7a2 2 0 01-2 2H5a2 2 0 01-2-2V5a2 2 0 012-2h11" />,
    render: () => <ApprovalsPage />,
  },
  {
    path: "orders",
    label: "Orders",
    section: "Operations",
    icon: <NavIcon d="M6 2L3 6v14a2 2 0 002 2h14a2 2 0 002-2V6l-3-4zM3 6h18M16 10a4 4 0 01-8 0" />,
    render: () => <OrdersPage />,
  },
  {
    path: "customers",
    label: "Customers",
    section: "Operations",
    icon: <NavIcon d="M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2M9 11a4 4 0 100-8 4 4 0 000 8zM23 21v-2a4 4 0 00-3-3.87M16 3.13a4 4 0 010 7.75" />,
    render: () => <CustomersPage />,
  },
  {
    path: "users",
    label: "Users",
    section: "Setup",
    adminOnly: true,
    icon: <NavIcon d="M12 12a4 4 0 100-8 4 4 0 000 8zM20 21a8 8 0 10-16 0" />,
    render: () => <UsersPage />,
  },
  {
    path: "whatsapp",
    label: "WhatsApp",
    section: "Setup",
    adminOnly: true,
    icon: <NavIcon d="M21 11.5a8.38 8.38 0 01-.9 3.8 8.5 8.5 0 01-7.6 4.7 8.38 8.38 0 01-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 01-.9-3.8 8.5 8.5 0 014.7-7.6 8.38 8.38 0 013.8-.9h.5a8.48 8.48 0 018 8v.5z" />,
    render: () => <WhatsAppPage />,
  },
  {
    path: "bot-replies",
    label: "Bot replies",
    section: "Setup",
    adminOnly: true,
    icon: <NavIcon d="M4 5h16v11H8l-4 4V5zM8 9h8M8 12h5" />,
    render: () => <BotRepliesPage />,
  },
  {
    path: "tally",
    label: "Tally sync",
    section: "Setup",
    adminOnly: true,
    icon: <NavIcon d="M23 4v6h-6M1 20v-6h6M3.51 9a9 9 0 0114.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0020.49 15" />,
    render: () => <TallyPage />,
  },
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
          </div>
        </div>
        {(["Operations", "Setup"] as const).map((section) => {
          const items = routes.filter((r) => r.section === section);
          if (!items.length) return null;
          return (
            <div key={section} className="nav-group">
              <div className="nav-section">{section}</div>
              {items.map((r) => (
                <a
                  key={r.path}
                  href={`#/${r.path}`}
                  className={`nav-link${r.path === current.path ? " active" : ""}`}
                >
                  {r.icon}
                  <span>{r.label}</span>
                </a>
              ))}
            </div>
          );
        })}
        <div className="sidebar-foot">
          <div className="user-chip">
            <div className="avatar">{initials}</div>
            <div className="user-meta">
              <div className="cell-main">{user.full_name}</div>
              <div className="cell-sub">{ROLE_LABELS[user.role] ?? user.role}</div>
            </div>
          </div>
          <button className="btn ghost sm signout-btn" onClick={() => void signOut()}>
            Sign out
          </button>
        </div>
      </aside>
      <div className="content-area">
        <header className="topbar">
          <div className="breadcrumbs">
            <span className="crumb-muted">Gunina</span>
            <span className="crumb-sep">&rsaquo;</span>
            <span className="crumb-muted">{current.section}</span>
            <span className="crumb-sep">&rsaquo;</span>
            <span className="crumb-current">{current.label}</span>
          </div>
          <div className="topbar-actions">
            <span className="topbar-role">{ROLE_LABELS[user.role] ?? user.role}</span>
          </div>
        </header>
        <main className="main">{current.render()}</main>
      </div>
    </div>
  );
}
