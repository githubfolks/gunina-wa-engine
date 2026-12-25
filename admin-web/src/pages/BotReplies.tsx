import { useMemo, useState } from "react";
import { api, type BotReply } from "../api.ts";
import { Badge, Card, Empty, ErrorAlert, Loading, Modal, PageHead, useAction, useLoad } from "../components/ui.tsx";

const LABELS = { en: "English", hi: "Hinglish" } as const;

export function BotRepliesPage() {
  const { data, error, loading, reload } = useLoad(() => api.botReplies());
  const [query, setQuery] = useState("");
  const [onlyChanged, setOnlyChanged] = useState(false);
  const [editing, setEditing] = useState<BotReply | null>(null);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (data ?? []).filter(
      (r) =>
        (!onlyChanged || Object.keys(r.custom).length > 0) &&
        (!q ||
          r.key.includes(q) ||
          [...Object.values(r.default), ...Object.values(r.custom)].some((s) => s.toLowerCase().includes(q))),
    );
  }, [data, query, onlyChanged]);

  return (
    <>
      <PageHead
        title="Bot replies"
        subtitle="Every message the WhatsApp bot sends, in English and Hinglish. Change the wording for your customers; anything you don't change uses the default."
        actions={
          <>
            <label className="row" style={{ gap: 6 }}>
              <input type="checkbox" checked={onlyChanged} onChange={(e) => setOnlyChanged(e.target.checked)} />
              Changed only
            </label>
            <input placeholder="Search text" value={query} onChange={(e) => setQuery(e.target.value)} style={{ width: 240 }} />
          </>
        }
      />
      <ErrorAlert error={error} />
      <Card flush>
        {loading && !data ? (
          <Loading />
        ) : !shown.length ? (
          <Empty title="No matches">Try another search.</Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Message</th>
                  <th>English</th>
                  <th>Hinglish</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {shown.map((r) => (
                  <tr key={r.key}>
                    <td>
                      <div className="cell-main mono">{r.key}</div>
                      {Object.keys(r.custom).length > 0 && <Badge tone="success">Changed</Badge>}
                    </td>
                    {(["en", "hi"] as const).map((lang) => (
                      <td key={lang} style={{ whiteSpace: "pre-wrap", maxWidth: 360 }}>
                        {r.custom[lang] ?? <span className="cell-sub">{r.default[lang]}</span>}
                      </td>
                    ))}
                    <td>
                      <button className="btn" onClick={() => setEditing(r)}>
                        Edit
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {editing && (
        <EditModal
          reply={editing}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            reload();
          }}
        />
      )}
    </>
  );
}

function EditModal({ reply, onClose, onSaved }: { reply: BotReply; onClose: () => void; onSaved: () => void }) {
  const [text, setText] = useState({
    en: reply.custom.en ?? reply.default.en,
    hi: reply.custom.hi ?? reply.default.hi,
  });
  const { busy, run } = useAction();
  const save = (body: { en?: string; hi?: string }, msg: string) =>
    run(() => api.saveBotReply(reply.key, body), msg).then((ok) => ok && onSaved());
  const tooLong = (["en", "hi"] as const).some((l) => text[l].length > reply.max_length);

  return (
    <Modal
      title={`Edit "${reply.key}"`}
      subtitle={
        <>
          {reply.placeholders.length
            ? `Keep these placeholders in both languages: ${reply.placeholders.map((p) => `{${p}}`).join(", ")}.`
            : "This text has no placeholders; curly braces aren't allowed."}{" "}
          {reply.max_length < 4096 && `WhatsApp allows at most ${reply.max_length} characters here.`}
        </>
      }
      onClose={onClose}
      footer={
        <>
          {Object.keys(reply.custom).length > 0 && (
            <button className="btn" disabled={busy} onClick={() => save({}, "Back to the default")}>
              Reset to default
            </button>
          )}
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary" disabled={busy || tooLong} onClick={() => save(text, "Bot reply saved")}>
            Save
          </button>
        </>
      }
    >
      {(["en", "hi"] as const).map((lang) => (
        <label key={lang} className="field">
          {LABELS[lang]}
          <textarea rows={reply.max_length <= 72 ? 2 : 5} value={text[lang]} onChange={(e) => setText({ ...text, [lang]: e.target.value })} />
          <span className="field-hint">
            {text[lang].length}/{reply.max_length} · Default: {reply.default[lang]}
          </span>
        </label>
      ))}
    </Modal>
  );
}
