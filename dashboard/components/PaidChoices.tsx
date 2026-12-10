"use client";
import type { PaidOption } from "@/lib/data";
import { PROVIDER_COLOR, money } from "@/lib/labels";

function took(hours: number): string {
  return hours < 1 ? `${Math.max(1, Math.round(hours * 60))} min` : `${hours.toFixed(1)} h`;
}

/** The cheapest paid machines that can run the job: the owner picks one, and the job runs only there. */
export function PaidChoices({ options, busy, onChoose }: {
  options: PaidOption[]; busy: boolean; onChoose: (index: number) => void;
}) {
  return (
    <div className="paid-choices">
      {options.map((o, i) => (
        <div key={`${o.provider}-${o.gpu}`} className="paid-choice">
          <span className="dot" style={{ background: PROVIDER_COLOR[o.provider] ?? "var(--line-2)" }} />
          <div className="what">
            <b>{o.providerName} · {o.gpu}</b>
            <small className="muted">{money(o.usdPerHour)}/h{i === 0 ? " · cheapest" : ""}</small>
          </div>
          <div className="est">
            <b>{o.upperBound ? "up to " : "~"}{money(o.usd)}</b>
            <small className="muted">{o.upperBound ? "up to " : "~"}{took(o.hours)}</small>
          </div>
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
