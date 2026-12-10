"use client";
import { useEffect, useState } from "react";
import type { PaidOption } from "@/lib/data";
import { PROVIDER_COLOR, money } from "@/lib/labels";

function took(hours: number): string {
  return hours < 1 ? `${Math.max(1, Math.round(hours * 60))} min` : `${hours.toFixed(1)} h`;
}

/** The cheapest paid machines that can run the job, one per line: the owner picks one and it runs only there. */
export function PaidChoices({ options, busy, onChoose }: {
  options: PaidOption[]; busy: boolean; onChoose: (index: number) => void;
}) {
  const fastest = Math.min(...options.map((o) => o.hours));
  return (
    <div className="paid-choices">
      <div className="paid-choice head muted">
        <span /><span>Machine</span><span>Price per hour</span><span>Time</span><span>Total</span><span />
      </div>
      {options.map((o, i) => (
        <div key={`${o.provider}-${o.gpu}`} className={`paid-choice${i === 0 ? " best" : ""}`}>
          <span className="dot" style={{ background: PROVIDER_COLOR[o.provider] ?? "var(--line-2)" }} />
          <span><b>{o.providerName}</b> · {o.gpu}
            {i === 0 && <span className="tag">cheapest</span>}
            {o.hours === fastest && <span className="tag">fastest</span>}</span>
          <span className="mono">{money(o.usdPerHour)}/h</span>
          <span className="mono">{o.upperBound ? "up to " : "~"}{took(o.hours)}</span>
          <b className="mono">{o.upperBound ? "up to " : "~"}{money(o.usd)}</b>
          <button className={`btn ${i === 0 ? "primary" : ""}`} disabled={busy}
            onClick={(e) => { e.stopPropagation(); onChoose(i); }}>Run here</button>
        </div>
      ))}
      {options.some((o) => o.upperBound) && (
        <small className="muted">No size estimate for this job: “up to” is its whole time limit, the most it can cost.</small>
      )}
    </div>
  );
}

/** A button in a job's row that opens the paid choices in a window, where they have room. */
export function ChooseMachine({ name, reason, options, busy, onChoose, onWait }: {
  name: string; reason: string; options: PaidOption[]; busy: boolean;
  onChoose: (index: number) => void; onWait: () => void;
}) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [open]);
  const from = Math.min(...options.map((o) => o.usd));
  return (
    <>
      <button className="btn primary" disabled={busy} onClick={(e) => { e.stopPropagation(); setOpen(true); }}>
        Choose a machine · from ~{money(from)}
      </button>
      {open && (
        <div className="scrim" onClick={(e) => { e.stopPropagation(); setOpen(false); }}>
          <div className="card choose" role="dialog" aria-label={`Choose a machine for ${name}`}
            onClick={(e) => e.stopPropagation()}>
            <div className="choose-head">
              <b>Choose a machine · {name}</b>
              <button className="btn" onClick={() => setOpen(false)} aria-label="Close">✕</button>
            </div>
            <p className="muted">{reason}</p>
            <PaidChoices options={options} busy={busy} onChoose={(i) => { setOpen(false); onChoose(i); }} />
            <div className="need-actions">
              <button className="btn" disabled={busy} onClick={() => { setOpen(false); onWait(); }}>Wait for free credit</button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
