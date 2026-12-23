import { useState, type FormEvent } from "react";
import { api } from "../api.ts";
import { ErrorAlert } from "../components/ui.tsx";

const SLUG_KEY = "gunina.admin.tenant";

export function LoginPage({ onSignedIn }: { onSignedIn: () => Promise<void> }) {
  const [slug, setSlug] = useState(() => localStorage.getItem(SLUG_KEY) ?? "");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.login(slug.trim().toLowerCase(), email.trim(), password);
      localStorage.setItem(SLUG_KEY, slug.trim().toLowerCase());
      await onSignedIn();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-page">
      <form className="card login-card stack" onSubmit={submit}>
        <div className="brand">
          <div className="brand-mark">G</div>
          <div>
            <div className="brand-name">Gunina</div>
            <div className="brand-sub">Admin console</div>
          </div>
        </div>
        <div>
          <h1>Sign in</h1>
          <p className="cell-sub">Use the account your Gunina admin created for you.</p>
        </div>
        <ErrorAlert error={error} />
        <label className="field">
          Business ID
          <input
            value={slug}
            onChange={(e) => setSlug(e.target.value)}
            placeholder="e.g. sharma-traders"
            autoComplete="organization"
            required
          />
        </label>
        <label className="field">
          Email
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoComplete="username"
            required
          />
        </label>
        <label className="field">
          Password
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            required
          />
        </label>
        <button className="btn primary" disabled={busy} type="submit">
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
