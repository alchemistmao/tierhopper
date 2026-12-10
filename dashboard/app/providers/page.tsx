import { redirect } from "next/navigation";
import { Shell } from "@/components/Shell";
import { providerCards, usable } from "@/lib/data";
import { currentUser } from "@/lib/supabase";

export const dynamic = "force-dynamic";

function gift(cm: Record<string, unknown>) {
  const amount = Number(cm.amount ?? 0);
  switch (cm.type) {
    case "monthly_usd": return `$${amount}/month free`;
    case "weekly_hours": return `~${amount} GPU-hours/week free`;
    case "one_time_usd": return `$${amount} free credit`;
    default: return "Pay as you go — only with your OK";
  }
}

export default async function Providers() {
  if (!(await currentUser())) redirect("/login");
  const [cards, found] = await Promise.all([providerCards(), usable()]);
  return (
    <Shell>
      <div className="h" style={{ marginBottom: 14 }}>GPU sources</div>
      <div className="cards">
        {cards.map((p) => {
          const active = p.status === "active";
          const steps = [
            { label: "Account created (by you)", ok: active },
            ...(p.requirements.phone ? [{ label: "Phone verified (by you)", ok: active }] : []),
            { label: "Key saved in your Keychain", ok: active },
            { label: "30-second GPU test passed", ok: active },
          ];
          return (
            <section key={p.id} className={`card pcard ${active ? "" : "locked"}`} style={{ borderColor: active ? p.color : undefined }}>
              <div className="dtitle" style={{ margin: 0 }}>
                <b style={{ fontSize: 16 }}>{p.name}</b>
                <span className={`pill ${active ? "s-done" : "s-wait"}`}>{active ? "Connected" : p.status === "pending_adapter" ? "Coming soon" : "Locked"}</span>
              </div>
              <div className="muted">{gift(p.creditModel)} · {p.gpus.join(", ")}</div>
              {steps.map((s) => (
                <div key={s.label} className={`check ${s.ok ? "ok" : ""}`}>{s.ok ? "✓" : "○"} {s.label}</div>
              ))}
              {!active && (
                <>
                  {p.signupUrl && <a className="btn" href={p.signupUrl} target="_blank" rel="noopener noreferrer">Open sign-up page ↗</a>}
                  <code className="cmd">tierhopper connect {p.id}</code>
                </>
              )}
            </section>
          );
        })}
      </div>

      <div className="h" style={{ margin: "28px 0 6px" }}>More free GPUs you can use</div>
      <p className="muted" style={{ marginTop: 0 }}>
        Checked every Monday: free credit confirmed today on the provider&apos;s own page, with the amount published, open to anyone, NVIDIA GPUs,
        jobs start through an official API, the terms allow it, and people report using it. Only those that pass are listed.
      </p>
      {!found.length && <p className="muted">None right now.</p>}
      <div className="cards">
        {found.map((f) => (
          <section key={f.id} className="card pcard locked">
            <b style={{ fontSize: 16 }}>{f.name}</b>
            <div className="muted">{f.text}</div>
            {(f.phone || f.card) && <div className="check">Sign-up asks for {[f.phone && "a phone", f.card && "a card"].filter(Boolean).join(" and ")}</div>}
            <a className="btn" href={f.url} target="_blank" rel="noopener noreferrer">Open page ↗</a>
          </section>
        ))}
      </div>
    </Shell>
  );
}
