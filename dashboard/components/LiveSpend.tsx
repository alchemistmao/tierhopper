"use client";
import { useEffect, useState } from "react";
import type { Spend } from "@/lib/data";

/** What a job has spent, counting up every second while a paid machine runs. */
export function LiveSpend({ spend }: { spend: Spend }) {
  const [since, setSince] = useState(() => Date.now());
  const [, tick] = useState(0);
  useEffect(() => setSince(Date.now()), [spend.usd, spend.perHour]);
  useEffect(() => {
    if (!spend.perHour) return;
    const id = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(id);
  }, [spend.perHour]);
  const usd = spend.usd + (spend.perHour * (Date.now() - since)) / 3_600_000;
  return (
    <span className="spend mono" title={spend.perHour ? `Spent so far · $${spend.perHour.toFixed(2)}/h now` : "Spent on this job"}>
      ${usd.toFixed(usd < 1 ? 3 : 2)}
    </span>
  );
}
