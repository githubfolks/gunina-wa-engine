import { useState, type FormEvent } from "react";
import { useSession } from "../App.tsx";
import { api, type Role, type UserRead } from "../api.ts";
import {
  Badge,
  Card,
  Empty,
  ErrorAlert,
  Loading,
  Modal,
  PageHead,
  useAction,
  useLoad,
} from "../components/ui.tsx";
import { ROLE_LABELS } from "../lib.ts";

const ROLES: Role[] = ["admin", "manager", "sales_rep", "dealer"];

export function UsersPage() {
  const { user: me } = useSession();
  const { data, error, loading, reload } = useLoad(() => api.users());
  const [adding, setAdding] = useState(false);
  const [resetting, setResetting] = useState<UserRead | null>(null);
  const { busy, run } = useAction();

  const update = (u: UserRead, body: Parameters<typeof api.updateUser>[1], msg: string) =>
    run(() => api.updateUser(u.id, body), msg).then((ok) => ok && reload());

  return (
    <>
      <PageHead
        title="Users"
        subtitle="Staff who use the app and this console. Deactivating someone signs them out and hands their customers back to the team."
        actions={
          <button className="btn primary" onClick={() => setAdding(true)}>
            Add user
          </button>
        }
      />
      <ErrorAlert error={error} />
      <Card flush>
        {loading && !data ? (
          <Loading />
        ) : !data?.length ? (
          <Empty title="No users" />
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Phone</th>
                  <th>Role</th>
                  <th>Status</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {data.map((u) => {
                  const self = u.id === me.id;
                  return (
                    <tr key={u.id}>
                      <td>
                        <div className="cell-main">
                          {u.full_name} {self && <span className="cell-sub">(you)</span>}
                        </div>
                        <div className="cell-sub">{u.email}</div>
                      </td>
                      <td className="mono">{u.phone}</td>
                      <td>
                        <select
                          aria-label={`Role for ${u.full_name}`}
                          value={u.role}
                          disabled={busy || self}
                          onChange={(e) =>
                            update(u, { role: e.target.value as Role }, "Role updated")
                          }
                        >
                          {ROLES.concat(ROLES.includes(u.role) ? [] : [u.role]).map((r) => (
                            <option key={r} value={r}>
                              {ROLE_LABELS[r] ?? r}
                            </option>
                          ))}
                        </select>
                      </td>
                      <td>
                        <Badge tone={u.is_active ? "success" : "neutral"}>
                          {u.is_active ? "Active" : "Deactivated"}
                        </Badge>
                      </td>
                      <td className="num">
                        <div className="row" style={{ justifyContent: "flex-end" }}>
                          <button className="btn sm" onClick={() => setResetting(u)}>
                            Reset password
                          </button>
                          {!self && (
                            <button
                              className={`btn sm ${u.is_active ? "danger" : ""}`}
                              disabled={busy}
                              onClick={() =>
                                update(
                                  u,
                                  { is_active: !u.is_active },
                                  u.is_active ? "User deactivated" : "User reactivated",
                                )
                              }
                            >
                              {u.is_active ? "Deactivate" : "Reactivate"}
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {adding && (
        <AddUserDialog
          onClose={() => setAdding(false)}
          onDone={() => {
            setAdding(false);
            reload();
          }}
        />
      )}
      {resetting && <ResetDialog user={resetting} onClose={() => setResetting(null)} />}
    </>
  );
}

function AddUserDialog({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [form, setForm] = useState({
    full_name: "",
    email: "",
    phone: "+91",
    password: "",
    role: "sales_rep" as Role,
  });
  const { busy, run } = useAction();
  const set = (k: keyof typeof form) => (e: { target: { value: string } }) =>
    setForm((f) => ({ ...f, [k]: e.target.value }));

  function submit(e: FormEvent) {
    e.preventDefault();
    void run(() => api.createUser(form), "User added").then((ok) => ok && onDone());
  }

  return (
    <Modal
      title="Add user"
      subtitle="They sign in with this email and password. Share the password privately."
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary" form="add-user" disabled={busy} type="submit">
            Add user
          </button>
        </>
      }
    >
      <form id="add-user" className="form-grid" onSubmit={submit}>
        <label className="field full">
          Full name
          <input value={form.full_name} onChange={set("full_name")} required minLength={2} autoFocus />
        </label>
        <label className="field">
          Email
          <input type="email" value={form.email} onChange={set("email")} required />
        </label>
        <label className="field">
          Mobile
          <input value={form.phone} onChange={set("phone")} required minLength={8} />
        </label>
        <label className="field">
          Role
          <select value={form.role} onChange={set("role")}>
            {ROLES.map((r) => (
              <option key={r} value={r}>
                {ROLE_LABELS[r]}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          Password
          <input type="password" value={form.password} onChange={set("password")} required minLength={8} autoComplete="new-password" />
          <span className="field-hint">At least 8 characters</span>
        </label>
        {form.role === "dealer" && (
          <div className="alert info full">
            A dealer sees orders and invoices for the customer whose WhatsApp number matches their
            mobile number.
          </div>
        )}
      </form>
    </Modal>
  );
}

function ResetDialog({ user, onClose }: { user: UserRead; onClose: () => void }) {
  const [password, setPassword] = useState("");
  const { busy, run } = useAction();
  return (
    <Modal
      title={`Reset password for ${user.full_name}`}
      subtitle="They are signed out on every device and must use the new password."
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn primary"
            disabled={busy || password.length < 8}
            onClick={() =>
              run(() => api.resetPassword(user.id, password), "Password reset").then(
                (ok) => ok && onClose(),
              )
            }
          >
            Reset password
          </button>
        </>
      }
    >
      <label className="field">
        New password
        <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoFocus autoComplete="new-password" />
        <span className="field-hint">At least 8 characters</span>
      </label>
    </Modal>
  );
}
