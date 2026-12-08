"use client";

import { useState } from "react";

/** Stops a job for good. Asks once before doing it, because it cannot be undone. */
export function StopButton({ disabled, onStop }: { disabled?: boolean; onStop: () => void }) {
  const [asking, setAsking] = useState(false);
  if (!asking) return <button className="btn danger" disabled={disabled} onClick={() => setAsking(true)}>Stop job</button>;
  return (
    <span className="stop-ask">
      <span>Stop it for good? What it already saved is kept.</span>
      <button className="btn danger solid" disabled={disabled} onClick={() => { setAsking(false); onStop(); }}>Yes, stop it</button>
      <button className="btn" onClick={() => setAsking(false)}>No, keep it</button>
    </span>
  );
}
