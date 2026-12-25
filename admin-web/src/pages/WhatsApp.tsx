import { useEffect, useState, type FormEvent } from "react";
import { api, type WhatsAppConfig } from "../api.ts";
import { Badge, Card, CopyButton, ErrorAlert, Loading, PageHead, useAction, useLoad } from "../components/ui.tsx";
import { isValidTemplateName, webhookUrl } from "../lib.ts";

export function WhatsAppPage() {
  const { data, error, loading, reload } = useLoad(() => api.whatsappConfig());
  return (
    <>
      <PageHead
        title="WhatsApp"
        subtitle="Connect your WhatsApp Business number from Meta and set the template used for order updates."
      />
      <ErrorAlert error={error} />
      {loading && !data ? (
        <Loading />
      ) : data ? (
        <div className="stack">
          <ConnectionCard config={data} onSaved={reload} />
          <TemplateCard config={data} onSaved={reload} />
        </div>
      ) : null}
    </>
  );
}

function ConnectionCard({ config, onSaved }: { config: WhatsAppConfig; onSaved: () => void }) {
  const connected = config.has_access_token && config.has_app_secret && config.has_verify_token;
  const [form, setForm] = useState({
    wa_phone_number_id: config.wa_phone_number_id ?? "",
    wa_access_token: "",
    wa_app_secret: "",
    wa_verify_token: "",
  });
  const { busy, run } = useAction();
  const set = (k: keyof typeof form) => (e: { target: { value: string } }) =>
    setForm((f) => ({ ...f, [k]: e.target.value }));
  const url = webhookUrl(window.location.origin, config.tenant_slug);

  function submit(e: FormEvent) {
    e.preventDefault();
    void run(() => api.saveWhatsappConfig(form), "WhatsApp connection saved").then((ok) => {
      if (ok) {
        setForm((f) => ({ ...f, wa_access_token: "", wa_app_secret: "", wa_verify_token: "" }));
        onSaved();
      }
    });
  }

  return (
    <Card
      title="Connection"
      subtitle="From Meta Business Manager → WhatsApp Manager and your Meta app's settings."
      actions={<Badge tone={connected ? "success" : "warning"}>{connected ? "Connected" : "Not connected"}</Badge>}
    >
      <form className="stack" onSubmit={submit}>
        <dl className="kv">
          <dt>Webhook callback URL</dt>
          <dd className="row">
            <span className="mono">{url}</span>
            <CopyButton text={url} />
          </dd>
          <dt>Subscribe to</dt>
          <dd>
            the <span className="mono">messages</span> field
          </dd>
        </dl>
        <div className="form-grid">
          <label className="field">
            Phone number ID
            <input value={form.wa_phone_number_id} onChange={set("wa_phone_number_id")} required minLength={5} />
          </label>
          <label className="field">
            Webhook verify token
            <input
              type="password"
              value={form.wa_verify_token}
              onChange={set("wa_verify_token")}
              placeholder={config.has_verify_token ? "•••••••• saved — enter to replace" : "Any secret, 8+ characters"}
              required
              minLength={8}
              autoComplete="off"
            />
            <span className="field-hint">Enter the same value in Meta's webhook settings.</span>
          </label>
          <label className="field">
            Permanent access token
            <input
              type="password"
              value={form.wa_access_token}
              onChange={set("wa_access_token")}
              placeholder={config.has_access_token ? "•••••••• saved — enter to replace" : "System user token"}
              required
              minLength={10}
              autoComplete="off"
            />
            <span className="field-hint">Use a System User token: temporary tokens stop working after 24 hours.</span>
          </label>
          <label className="field">
            App secret
            <input
              type="password"
              value={form.wa_app_secret}
              onChange={set("wa_app_secret")}
              placeholder={config.has_app_secret ? "•••••••• saved — enter to replace" : "Meta app → Settings → Basic"}
              required
              minLength={10}
              autoComplete="off"
            />
          </label>
        </div>
        <div className="alert info">
          Saved secrets are encrypted and never shown again. To change any value, enter all four.
        </div>
        <div className="form-actions">
          <button className="btn primary" disabled={busy} type="submit">
            Save connection
          </button>
        </div>
      </form>
    </Card>
  );
}

function TemplateCard({ config, onSaved }: { config: WhatsAppConfig; onSaved: () => void }) {
  const [name, setName] = useState(config.order_update_template ?? "");
  const [language, setLanguage] = useState(config.template_language);
  const [hiName, setHiName] = useState(config.hinglish_template ?? "");
  const [hiLanguage, setHiLanguage] = useState(config.hinglish_template_language);
  const { busy, run } = useAction();
  useEffect(() => {
    setName(config.order_update_template ?? "");
    setLanguage(config.template_language);
    setHiName(config.hinglish_template ?? "");
    setHiLanguage(config.hinglish_template_language);
  }, [config]);
  const valid = name === "" || isValidTemplateName(name);
  const hiValid = hiName === "" || isValidTemplateName(hiName);

  return (
    <Card
      title="Order update template"
      subtitle="WhatsApp only allows free text within 24 hours of the customer's last message. After that, approvals, cancellations and delivery updates use this Meta-approved template."
      actions={
        <Badge tone={config.order_update_template ? "success" : "warning"}>
          {config.order_update_template ? "Set" : "Not set"}
        </Badge>
      }
    >
      <div className="stack">
        {!config.order_update_template && (
          <div className="alert warning">
            Without a template, updates to customers who last wrote over 24 hours ago are skipped.
            See docs/WHATSAPP_ORDER_UPDATE_TEMPLATE.md for the wording to submit to Meta.
          </div>
        )}
        <div className="form-grid">
          <label className="field">
            Template name
            <input
              value={name}
              onChange={(e) => setName(e.target.value.trim())}
              placeholder="order_update"
              aria-invalid={!valid}
            />
            <span className="field-hint">
              {valid
                ? "Exactly as approved in Meta. Body: {{1}} order reference, {{2}} status."
                : "Lowercase letters, digits and underscores only."}
            </span>
          </label>
          <label className="field">
            Language code
            <input value={language} onChange={(e) => setLanguage(e.target.value.trim())} placeholder="en" />
            <span className="field-hint">As approved, e.g. en, en_US, hi</span>
          </label>
        </div>
        <div className="form-grid">
          <label className="field">
            Hinglish template (optional)
            <input
              value={hiName}
              onChange={(e) => setHiName(e.target.value.trim())}
              placeholder="order_update_hinglish"
              aria-invalid={!hiValid}
            />
            <span className="field-hint">
              {hiValid
                ? "Sent to customers who reply in Hinglish; the status is sent in Hinglish too. Empty: they get the template above."
                : "Lowercase letters, digits and underscores only."}
            </span>
          </label>
          <label className="field">
            Hinglish language code
            <input value={hiLanguage} onChange={(e) => setHiLanguage(e.target.value.trim())} placeholder="hi" />
            <span className="field-hint">As approved, usually hi</span>
          </label>
        </div>
        <div className="form-actions">
          <button
            className="btn primary"
            disabled={busy || !valid || !hiValid || language.length < 2 || hiLanguage.length < 2}
            onClick={() =>
              run(
                () =>
                  api.saveTemplates({
                    order_update_template: name || null,
                    template_language: language,
                    hinglish_template: hiName || null,
                    hinglish_template_language: hiLanguage,
                  }),
                "Template saved",
              ).then((ok) => ok && onSaved())
            }
          >
            Save template
          </button>
        </div>
      </div>
    </Card>
  );
}
