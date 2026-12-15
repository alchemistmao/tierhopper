import "server-only";
import { dataClient } from "./supabase";
import { PROVIDER_COLOR, STATUS, WHY, duration, money } from "./labels";

type Row = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

export type ProjectRow = {
  id: string;
  name: string;
  project: string;
  status: string;
  statusKey: string;
  statusLabel: string;
  progress: number;
  silent: boolean;  // running, but the job has printed no progress: shown as active, with no percentage
  step: string | null;  // the stage a library bar shows right now; not the progress of the whole job
  count: string | null;
  line: string;
  eta: string;
  etaSeconds: number | null;
  when: string;
  startedAt: string;
  finishedAt: string | null;
  approval?: Approval;
  held?: Held;
  spend?: Spend;
};

/** A GPU type as people say it: A100-80GB → A100 80 GB, RTX-4090 → RTX 4090. */
function gpuName(gpu: string): string {
  return gpu.replace(/-(\d+)GB$/, " $1 GB").replace(/-/g, " ");
}

/** Money a job has spent so far, and how fast it is spending now (paid machines that are running). */
export type Spend = { usd: number; perHour: number };

function spendOf(rows: Row[], providers: Map<string, Row>): Spend | undefined {
  const now = live(rows, providers);
  const usd = now.reduce((t, a) => t + Number(a.cost_usd || 0), 0);
  const rate = (a: Row) => Number(a.external_ref?.cost_per_hr ||
    ((providers.get(a.provider_id)?.gpu_catalog ?? []) as Row[]).find((g) => g.type === a.gpu_type)?.usd_per_hour || 0);
  const perHour = now
    .filter((a) => !a.ended_at && a.status === "running" && providers.get(a.provider_id)?.kind === "paid")
    .reduce((t, a) => t + rate(a), 0);
  return usd > 0 || perHour > 0 ? { usd, perHour } : undefined;
}

/** One paid machine the owner can choose: where, which GPU, and the estimated time and price. */
export type PaidOption = {
  provider: string; providerName: string; gpu: string; usdPerHour: number; hours: number; usd: number;
  upperBound: boolean;
};
export type Approval = { reason: string; paid: boolean; options: PaidOption[] };

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function approvalOf(a: any): Approval {
  const paid = a?.paid ?? null;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const raw: any[] = paid ? (paid.options ?? [paid]) : [];
  return {
    reason: a?.reason ?? "",
    paid: !!paid,
    options: raw.map((o) => ({
      provider: o.provider, providerName: o.provider_name ?? o.provider, gpu: o.gpu,
      usdPerHour: Number(o.usd_per_hour ?? 0), hours: Number(o.hours ?? 0), usd: Number(o.usd ?? 0),
      upperBound: !!o.upper_bound,
    })),
  };
}

/** A job whose program ended with an error: kept where it was, to be sent again to the same provider. */
export type Held = { provider: string; lastLine: string };

export type ProviderUse = {
  id: string; name: string; paid: boolean; color: string;
  hoursMonth: number; hoursTotal: number; spentMonth: number; savedMonth: number; runsMonth: number;
};

export type Overview = {
  progress: number | null;  // of the jobs running now that report progress; null when there is none
  measuredJobs: number;  // how many jobs that is
  timeLeft: string;
  spentMonth: number;
  savedMonth: number;
  savedTotal: number;
  gpuHoursTotal: number;
  savedSince: string;
  streakDays: number;
  counts: Record<string, number>;
  projects: ProjectRow[];
  credits: { id: string; name: string; left: string; pct: number; note: string; color: string; paid: boolean; down: boolean; estimated: boolean }[];
  milestones: { label: string; hit: boolean }[];
  gpuHoursMonth: number;
  /** GPU time and money per provider, this month and since the first job. */
  byProvider: ProviderUse[];
  /** Where each running project really is; `from` is set only for a few minutes after a real switch. */
  moves: { job: string; name: string; to: string; from: string | null }[];
};

const now = () => Date.now();
/** Savings = market value of GPU time that cost nothing. Paid time shows up under "spent" instead. */
/** An attempt still running has no time or cost written yet (they are set when it ends). Count it live:
 * time since it started, at the GPU's catalog price, and for a paid provider at the rate it was rented for. */
function live(rows: Row[], providers: Map<string, Row>): Row[] {
  return rows.map((a) => {
    if (a.ended_at || a.status !== "running" || !a.started_at) return a;
    const p = providers.get(a.provider_id);
    const price = Number(((p?.gpu_catalog ?? []) as Row[]).find((g) => g.type === a.gpu_type)?.usd_per_hour || 0);
    const hours = secondsSince(a.started_at) / 3600;
    const rate = Number(a.external_ref?.cost_per_hr || price);
    return { ...a, gpu_seconds: hours * 3600, market_cost_usd: hours * price, cost_usd: p?.kind === "paid" ? hours * rate : 0 };
  });
}
const savedOn = (a: Row) => (Number(a.cost_usd || 0) > 0 ? 0 : Number(a.market_cost_usd || 0));
const secondsSince = (iso?: string | null) => (iso ? (now() - new Date(iso).getTime()) / 1000 : 0);

// Time left comes only from a steady pace of printed progress (paceEta). Dividing the time so far by the
// percentage assumes every percent takes the same time, which was false by a factor of ten on a real job.
const eta = (job: Row): number | null => (job.status === "done" ? 0 : null);

/** "37 of 150 pages", summed over the job's parts when they count the same thing. */
function counter(job: Row): { done: number; total: number; unit: string; label: string } | null {
  const parts = Object.values((job.estimate?.counters ?? {}) as Record<string, Row>);
  if (!parts.length) return null;
  const unit = parts.every((p) => p.unit === parts[0].unit) ? String(parts[0].unit) : "items";
  const done = parts.reduce((s, p) => s + Number(p.done || 0), 0);
  const total = parts.reduce((s, p) => s + Number(p.total || 0), 0);
  if (!total) return null;
  return { done, total, unit, label: `${done} of ${total} ${unit}` };
}

/**
 * The stage a library bar is showing ("Processed prompts 693 of 768"), for a running job. It is the current
 * step under its own name, never the progress of the whole job: a job goes through several such bars.
 */
function step(job: Row): string | null {
  if (job.status !== "running") return null;
  const parts = Object.values((job.estimate?.steps ?? {}) as Record<string, Row>);
  if (!parts.length) return null;
  const latest = parts.reduce((a, b) => (String(a.at ?? "") >= String(b.at ?? "") ? a : b));
  const text = `${latest.label} ${latest.done} of ${latest.total}`;
  return Number(latest.done) < Number(latest.total) ? `Current step: ${text}` : `Last step finished: ${text}`;
}

/**
 * Seconds left, from the pace of the progress the job printed. Null unless that pace is steady: a job whose
 * progress comes in a few big jumps of very different lengths (one print per stage) says nothing about what
 * is left, and neither does one that has gone much longer than usual without a new print.
 */
export function paceEta(samples: Row[], progress: number, nowMs: number = now()): number | null {
  const pts = samples
    .filter((m) => m.progress != null)
    .map((m) => ({ t: new Date(m.ts).getTime() / 1000, p: Number(m.progress) }))
    .sort((a, b) => a.t - b.t);
  // Each time the printed progress moved forward: when, and how many seconds each 1% took since the last time.
  if (!pts.length) return null;
  const steps: { t: number; rate: number }[] = [];
  let prev = pts[0];
  for (const x of pts) {
    if (x.p > prev.p) {
      steps.push({ t: x.t, rate: (x.t - prev.t) / ((x.p - prev.p) * 100) });
      prev = x;
    }
  }
  const recent = steps.slice(-8);
  if (recent.length < 4) return null;                       // too few prints to know a pace
  const rates = recent.map((s) => s.rate).sort((a, b) => a - b);
  const typical = rates[Math.floor(rates.length / 2)];
  if (rates[rates.length - 1] > 3 * Math.max(rates[0], 0.001)) return null;  // uneven: stages, not a pace
  const p = Math.max(progress, prev.p);
  const silence = nowMs / 1000 - prev.t;
  const gaps = recent.slice(1).map((s, i) => s.t - recent[i].t).sort((a, b) => a - b);
  if (silence > 3 * Math.max(gaps[Math.floor(gaps.length / 2)], 60)) return null;  // went quiet: unknown
  return Math.max(0, typical * (1 - p) * 100 - silence);
}

async function paceByJob(jobs: Row[], attempts: Map<string, Row[]>) {
  const active = new Map<string, string>(); // attempt id -> job id
  for (const j of jobs) {
    if (j.status !== "running") continue;
    for (const a of attempts.get(j.id) ?? []) if (!a.ended_at) active.set(a.id, j.id);
  }
  const out = new Map<string, number>();
  if (!active.size) return out;
  const since = new Date(Date.now() - 3 * 3600 * 1000).toISOString();
  const rows = ((await dataClient().from("metrics").select("attempt_id,ts,progress").in("attempt_id", [...active.keys()])
    .not("progress", "is", null).gte("ts", since).order("ts", { ascending: false }).limit(1500)).data ?? []) as Row[];
  const byJob = new Map<string, Row[]>();
  for (const r of rows) {
    const j = active.get(r.attempt_id);
    if (j) byJob.set(j, [...(byJob.get(j) ?? []), r]);
  }
  for (const j of jobs) {
    const eta = paceEta(byJob.get(j.id) ?? [], Number(j.progress) || 0);
    if (eta != null) out.set(j.id, eta);
  }
  return out;
}

function providerName(id: string, providers: Map<string, Row>) {
  return providers.get(id)?.name ?? id;
}

// A run the provider accepted but has not given a machine yet: it is in the provider's queue, not working.
// With heartbeats ("beats") the machine reports in ("heard"); without them, the provider's own state says so.
const stillWaiting = (a: Row) => !a.ended_at &&
  (a.external_ref?.beats ? !a.external_ref?.heard : ["submitted", "queued"].includes(a.status));

/** If every live run of a running job is still waiting for a machine: where, and for how many seconds. */
function waitingFor(job: Row, attempts: Row[], providers: Map<string, Row>): { where: string; seconds: number } | null {
  if (job.status !== "running") return null;
  const live = attempts.filter((a) => !a.ended_at);
  if (!live.length || !live.every(stillWaiting)) return null;
  const since = Math.min(...live.map((a) => new Date(a.started_at).getTime()));
  return {
    where: [...new Set(live.map((a) => providerName(a.provider_id, providers)))].join(" + "),
    seconds: Math.max(0, (Date.now() - since) / 1000),
  };
}

function explain(job: Row, attempts: Row[], providers: Map<string, Row>): string {
  const ordered = [...attempts].sort((a, b) => a.started_at.localeCompare(b.started_at));
  const current = ordered.filter((a) => ["submitted", "queued", "running"].includes(a.status));
  const used = [...new Set(ordered.map((a) => a.provider_id))];
  const waiting = waitingFor(job, attempts, providers);
  if (waiting) return `Waiting for a machine on ${waiting.where} · ${duration(waiting.seconds)} in its queue · not started yet`;
  switch (job.status) {
    case "running": {
      const where = [...new Set(current.map((a) =>
        `${providerName(a.provider_id, providers)}${a.gpu_type ? ` · ${gpuName(a.gpu_type)}` : ""}`))].join(" + ");
      const moved = ordered.filter((a) => a.end_reason && a.end_reason !== "completed");
      const last = moved[moved.length - 1];
      const parts = current.length > 1 ? ` · ${current.length} parts in parallel` : "";
      if (last) return `Running on ${where || "…"} · moved from ${providerName(last.provider_id, providers)} when ${WHY[whyKey(last)] ?? "it stopped"}${parts}`;
      return `Running on ${where || "…"}${parts}`;
    }
    case "awaiting_approval":
    {
      const why = job.estimate?.approval?.reason ?? "Waiting for your OK";
      const on = job.estimate?.provider ? providerName(job.estimate.provider, providers) : "";
      const paid = job.estimate?.approval?.paid;
      if (paid?.options?.length) {
        const from = Math.min(...paid.options.map((o: { usd: number }) => Number(o.usd)));
        return `No free GPU can run it now · choose a paid machine, from ~${money(from)}`;
      }
      if (!on || paid) return why;
      return `${why} · will run on ${on}${job.estimate?.gpu ? ` ${job.estimate.gpu}` : ""}, free`;
    }
    case "queued":
      if (job.estimate?.waiting_why) return `Waiting · no free GPU takes it now (${job.estimate.waiting_why})`;
      return "Waiting for a free GPU — starts as soon as one frees up";
    case "done": {
      const spent = ordered.reduce((s, a) => s + Number(a.cost_usd || 0), 0);
      return `Results ready · ${used.length} provider${used.length === 1 ? "" : "s"}, ${money(spent)} spent`;
    }
    case "paused":
      return "Paused — resumes from the last save";
    case "needs_attention": {
      const h = job.estimate?.held;
      if (!h) return "Stopped with an error";
      return `Its program ended with an error on ${providerName(h.provider, providers)}${h.last_line ? `: ${h.last_line}` : ""}. Not moved to another provider${h.saved ? "; what it saved is kept" : ""}.`;
    }
    case "failed":
      return "Stopped after repeated errors — see why";
    default:
      return "";
  }
}

async function load() {
  const db = dataClient();
  const monthStart = new Date();
  monthStart.setUTCDate(1);
  monthStart.setUTCHours(0, 0, 0, 0);
  // Every attempt ever, for the all-time savings card. Read in pages: the API returns 1000 rows at most.
  const allAttempts: Row[] = [];
  for (let from = 0; from < 20000; from += 1000) {
    const page = await db.from("attempts").select("provider_id,gpu_type,status,ended_at,external_ref,gpu_seconds,cost_usd,market_cost_usd,started_at")
      .order("started_at").range(from, from + 999);
    allAttempts.push(...((page.data ?? []) as Row[]));
    if ((page.data ?? []).length < 1000) break;
  }
  const [jobs, providers, projects, credits, monthAttempts] = await Promise.all([
    db.from("jobs").select("*").order("created_at", { ascending: false }).limit(40),
    db.from("providers").select("*").order("id"),
    db.from("projects").select("id,slug,name"),
    db.from("credit_snapshots").select("*").order("measured_at", { ascending: false }).limit(200),
    db.from("attempts").select("provider_id,gpu_type,status,ended_at,external_ref,gpu_seconds,cost_usd,market_cost_usd,started_at").gte("started_at", monthStart.toISOString()),
  ]);
  const providerMap = new Map(((providers.data ?? []) as Row[]).map((p) => [p.id, p]));
  return {
    jobs: (jobs.data ?? []) as Row[],
    providers: providerMap,
    projects: new Map(((projects.data ?? []) as Row[]).map((p) => [p.id, p])),
    credits: (credits.data ?? []) as Row[],
    monthAttempts: live((monthAttempts.data ?? []) as Row[], providerMap),
    allAttempts: live(allAttempts, providerMap),
  };
}

async function attemptsFor(jobIds: string[]) {
  if (!jobIds.length) return new Map<string, Row[]>();
  const db = dataClient();
  const shards = ((await db.from("shards").select("id,job_id").in("job_id", jobIds)).data ?? []) as Row[];
  const shardJob = new Map(shards.map((s) => [s.id, s.job_id]));
  const attempts = shards.length
    ? ((((await db.from("attempts").select("*").in("shard_id", shards.map((s) => s.id))).data ?? []) as Row[])
        .filter((a) => a.message !== "not started: withdrawn"))
    : [];
  const byJob = new Map<string, Row[]>();
  for (const a of attempts) {
    const j = shardJob.get(a.shard_id);
    if (!j) continue;
    byJob.set(j, [...(byJob.get(j) ?? []), a]);
  }
  return byJob;
}

export async function overview(): Promise<Overview> {
  const { jobs, providers, projects, credits, monthAttempts, allAttempts } = await load();
  const visible = jobs.filter(
    (j) => projects.get(j.project_id)?.slug !== "tierhopper-smoke" &&
      !(j.status === "cancelled" && secondsSince(j.finished_at) > 86400) &&
      !(["done", "failed"].includes(j.status) && secondsSince(j.finished_at) > 7 * 86400),
  );
  const attempts = await attemptsFor(visible.map((j) => j.id));
  const pace = await paceByJob(visible, attempts);
  const rows: ProjectRow[] = visible.map((j) => {
    const waiting = waitingFor(j, attempts.get(j.id) ?? [], providers);
    const st = waiting ? { key: "wait" as const, label: "Waiting" } : STATUS[j.status] ?? { key: "wait", label: j.status };
    const secs = waiting ? null : pace.get(j.id) ?? eta(j);
    return {
      id: j.id,
      name: j.name,
      project: projects.get(j.project_id)?.slug ?? "",
      status: j.status,
      statusKey: st.key,
      statusLabel: st.label,
      progress: Number(j.progress) || 0,
      silent: j.status === "running" && !waiting && !(Number(j.progress) > 0) && !counter(j),
      count: counter(j)?.label ?? null,
      step: step(j),
      line: explain(j, attempts.get(j.id) ?? [], providers),
      when: j.finished_at ?? j.started_at ?? j.created_at,
      startedAt: j.started_at ?? j.created_at,
      finishedAt: j.finished_at ?? null,
      etaSeconds: secs,
      eta: j.status === "done" ? "" : j.status === "queued" ? "in line" : waiting ? "in the provider's queue" : secs == null ? (j.status === "running" ? "active" : "—") : `${duration(secs)} left`,
      approval: j.status === "awaiting_approval"
        ? approvalOf(j.estimate?.approval) : undefined,
      held: held(j, providers),
      spend: spendOf(attempts.get(j.id) ?? [], providers),
    };
  });
  // Order of execution: the most recently started project first.
  rows.sort((a, b) => b.startedAt.localeCompare(a.startedAt));

  const active = rows.filter((r) => ["running", "need", "wait", "paused"].includes(r.statusKey));
  // The top bar is about what is running now and reports its progress. A job that is waiting, paused or held
  // is not running: counting it as 0% would drag the bar down and contradict the job's own bar.
  const measured = rows.filter((r) => r.statusKey === "running" && !r.silent);
  const progress = measured.length ? measured.reduce((s, r) => s + r.progress, 0) / measured.length : null;
  const timeLeft = Math.max(0, ...active.map((r) => r.etaSeconds ?? 0));
  const spentMonth = monthAttempts.reduce((s, a) => s + Number(a.cost_usd || 0), 0);
  const savedMonth = monthAttempts.reduce((s, a) => s + savedOn(a), 0);
  const gpuHoursMonth = monthAttempts.reduce((s, a) => s + Number(a.gpu_seconds || 0), 0) / 3600;
  const savedTotal = allAttempts.reduce((s, a) => s + savedOn(a), 0);
  const gpuHoursTotal = allAttempts.reduce((s, a) => s + Number(a.gpu_seconds || 0), 0) / 3600;
  const use = new Map<string, ProviderUse>();
  const entry = (id: string): ProviderUse => {
    const p = providers.get(id);
    if (!use.has(id)) {
      use.set(id, { id, name: p?.name ?? id, paid: p?.kind === "paid", color: PROVIDER_COLOR[id] ?? "var(--line-2)",
        hoursMonth: 0, hoursTotal: 0, spentMonth: 0, savedMonth: 0, runsMonth: 0 });
    }
    return use.get(id)!;
  };
  for (const a of allAttempts) entry(a.provider_id).hoursTotal += Number(a.gpu_seconds || 0) / 3600;
  for (const a of monthAttempts) {
    const u = entry(a.provider_id);
    u.hoursMonth += Number(a.gpu_seconds || 0) / 3600;
    u.spentMonth += Number(a.cost_usd || 0);
    u.savedMonth += savedOn(a);
    if (Number(a.gpu_seconds || 0) > 0) u.runsMonth += 1;
  }
  const byProvider = [...use.values()].filter((u) => u.hoursTotal > 0)
    .sort((x, y) => y.hoursMonth - x.hoursMonth || y.hoursTotal - x.hoursTotal);
  const savedSince = allAttempts.length
    ? new Date(allAttempts[0].started_at).toLocaleDateString("en-US", { month: "short", year: "numeric", timeZone: "UTC" })
    : "";
  const paidDays = monthAttempts.filter((a) => Number(a.cost_usd) > 0).map((a) => new Date(a.started_at).getTime());
  const firstUse = Math.min(...monthAttempts.map((a) => new Date(a.started_at).getTime()), now());
  const streakFrom = paidDays.length ? Math.max(...paidDays) : firstUse;
  const streakDays = Math.max(0, Math.floor((now() - streakFrom) / 86400000));

  const latest = new Map<string, Row>();
  for (const c of credits) if (!latest.has(c.provider_id)) latest.set(c.provider_id, c);
  const creditRows = [...providers.values()]
    .filter((p) => p.status === "active" || p.status === "unavailable")
    .map((p) => {
      const c = latest.get(p.id);
      const total = Number(p.credit_model?.amount) || 0;
      const remaining = c ? Number(c.remaining) : total;
      const hours = c?.unit === "gpu_hours";
      const resets = c?.expires_at ? new Date(c.expires_at) : null;
      // Where the login does not work: this computer, the cloud scheduler, or both.
      const broken = Object.entries((p.health ?? {}) as Record<string, { ok?: boolean }>)
        .filter(([, h]) => !h?.ok).map(([where]) => where);
      const over = !hours && remaining < 0;
      const note = p.status === "unavailable"
        ? `Not working${broken.length ? ` on ${broken.join(" and ")}` : ""} · fix: tierhopper connect ${p.id}`
        : over ? `Free credit is over · ${money(-remaining)} billed on your card this month`
        : p.kind === "paid" ? "Only with your OK"
        : resets ? `Resets ${resets.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" })}` : c?.source === "estimate" ? "Estimated" : "";
      return {
        id: p.id,
        name: p.name,
        left: hours ? `${remaining.toFixed(1)}h / ${total}h` : `${money(Math.max(remaining, 0))} / ${money(total)}`,
        pct: total ? Math.max(0, Math.min(100, (remaining / total) * 100)) : 0,
        note,
        down: p.status === "unavailable" || over,
        estimated: !!c && c.source === "estimate" && p.status !== "unavailable",
        color: PROVIDER_COLOR[p.id] ?? "var(--brand)",
        paid: p.kind === "paid",
      };
    });
  const moves: Overview["moves"] = [];
  for (const j of visible) {
    if (j.status !== "running") continue;
    const list = [...(attempts.get(j.id) ?? [])].sort((a, b) => a.started_at.localeCompare(b.started_at));
    for (const a of list.filter((x) => !x.ended_at)) {
      const prev = list.filter((x) => x.shard_id === a.shard_id && x.ended_at && x.started_at < a.started_at).pop();
      const justMoved = prev && prev.provider_id !== a.provider_id && secondsSince(a.started_at) < 600;
      moves.push({ job: j.id, name: j.name, to: a.provider_id, from: justMoved ? prev.provider_id : null });
    }
  }
  const counts: Record<string, number> = {};
  for (const r of rows) counts[r.statusKey] = (counts[r.statusKey] ?? 0) + 1;
  const milestones = [10, 25, 50, 100].map((m) => ({ label: `$${m}`, hit: savedMonth >= m }));
  return {
    progress,
    measuredJobs: measured.length, timeLeft: timeLeft > 0 ? duration(timeLeft) : "—", spentMonth, savedMonth, streakDays, counts, projects: rows,
    credits: creditRows, milestones, gpuHoursMonth, byProvider, moves, savedTotal, gpuHoursTotal, savedSince,
  };
}

export type JobDetail = {
  id: string;
  name: string;
  status: string;
  statusKey: string;
  statusLabel: string;
  line: string;
  runningFor: string;
  progress: number;
  silent: boolean;
  step: string | null;
  count: string | null;
  pace: string | null;
  timeLeft: string;
  providersUsed: number;
  saved: number;
  startedAt: string | null;
  finishAt: string | null;
  journey: { provider: string; name: string; color: string; seconds: number; current: boolean; waiting: boolean }[];
  remainingSeconds: number;
  stops: { provider: string; name: string; color: string; share: number; seconds: number; why: string }[];
  events: { ts: string; type: string; text: string }[];
  technical: { provider: string; gpu: string; status: string; reason: string | null; message: string | null; link: string | null }[];
  gpu: { util: number | null; vramUsed: number | null; vramTotal: number | null; ts: string } | null;
  gpuHistory: number[];
  logTail: string[];
  approval?: Approval;
  held?: Held;
};

const EVENT_TEXT: Record<string, (p: Row) => string> = {
  submitted: () => "Sent to TierHopper",
  attempt_started: (p) => `Started on ${p.provider}${p.resume ? " (resuming from the last save)" : ""}`,
  attempt_running: (p) => (p.resumed ? "Running — picked up from the last save" : "Running"),
  checkpoint: (p) => `Progress saved (${Math.round((p.progress ?? 0) * 100)}%)`,
  runner_exit: (p) => `Stopped here: ${WHY[p.reason] ?? p.reason}`,
  hop: (p) => `Moving on from ${p.from_provider}: ${WHY[p.reason] ?? p.reason}`,
  waiting: () => "Waiting for a free GPU",
  approval_requested: (p) => `Asked for your OK: ${p.reason}`,
  approved: (p) => `Approved (${p.channel})`,
  denied: () => "You declined",
  paused: (p) => `Paused${by(p.channel)}`,
  resumed: (p) => `Resumed${by(p.channel)}`,
  cancelled: (p) => `Stopped for good${by(p.channel)}`,
  held: (p) => `Its program ended with an error on ${p.provider}; kept here, not moved to another provider`,
  retried: (p) => `Sent again to ${p.provider}${by(p.channel)}`,
  done: () => "Done — results ready",
  failed: (p) => `Stopped: ${p.reason}`,
  submit_failed: (p) => `Could not start on ${p.provider}`,
  spend_cap: () => "Paid option skipped: monthly cap reached",
};

/** Why a run ended. One withdrawn from a provider's queue never had a machine: it was not "taken back". */
function whyKey(a: Row): string {
  return String(a.message ?? "").startsWith("no GPU from ") ? "no_gpu_in_time" : a.end_reason;
}

function held(job: Row, providers: Map<string, Row>): Held | undefined {
  const h = job.status === "needs_attention" ? job.estimate?.held : null;
  return h ? { provider: providerName(h.provider, providers), lastLine: h.last_line ?? "" } : undefined;
}

/** Who asked for a pause, resume or stop. Empty for older records, which did not keep it. */
function by(channel?: string): string {
  const who: Record<string, string> = {
    dashboard: "you, in this app",
    whatsapp: "you, on WhatsApp",
    cli: "the terminal",
    mcp: "the program that sent the job",
  };
  return channel && who[channel] ? ` by ${who[channel]}` : "";
}

export async function jobDetail(id: string): Promise<JobDetail | null> {
  const db = dataClient();
  const job = (await db.from("jobs").select("*").eq("id", id).maybeSingle()).data as Row | null;
  if (!job) return null;
  const providers = new Map((((await db.from("providers").select("id,name")).data ?? []) as Row[]).map((p) => [p.id, p]));
  const attempts = ((await attemptsFor([id])).get(id) ?? []).sort((a, b) => a.started_at.localeCompare(b.started_at));
  const events = ((await db.from("events").select("ts,type,payload").eq("job_id", id).order("ts").limit(300)).data ?? []) as Row[];
  const waiting = waitingFor(job, attempts, providers);
  const st = waiting ? { key: "wait" as const, label: "Waiting" } : STATUS[job.status] ?? { key: "wait", label: job.status };
  const latestAttempt = attempts[attempts.length - 1];
  const metrics = latestAttempt
    ? (((await db.from("metrics").select("ts,gpu_util,vram_used_mb,vram_total_mb,progress").eq("attempt_id", latestAttempt.id)
        .order("ts", { ascending: false }).limit(600)).data ?? []) as Row[])
    : [];
  const paced = job.status === "running" ? paceEta(metrics, Number(job.progress) || 0) : null;
  const secs = waiting ? null : paced ?? eta(job);  // nothing has run yet: there is no time left to state
  const cnt = counter(job);
  // Pace in the job's own unit, e.g. "about 2.4 pages per minute".
  let paceText: string | null = null;
  if (cnt && paced != null && paced > 0 && cnt.total > cnt.done) {
    const perMinute = (cnt.total - cnt.done) / (paced / 60);
    paceText = perMinute >= 1 ? `about ${perMinute.toFixed(1)} ${cnt.unit} per minute`
      : `about ${(1 / perMinute).toFixed(1)} minutes per ${cnt.unit.replace(/s$/, "")}`;
  }
  const logs = latestAttempt
    ? (((await db.from("log_tail").select("line").eq("attempt_id", latestAttempt.id).order("id", { ascending: false })
        .limit(80)).data ?? []) as Row[]).reverse().map((r) => r.line as string)
    : [];
  const attemptSeconds = (a: Row) => {
    const end = a.ended_at ? new Date(a.ended_at).getTime() : now();
    return Math.max(0, (end - new Date(a.started_at).getTime()) / 1000);
  };
  const journey = attempts.map((a) => ({
    provider: a.provider_id,
    name: providerName(a.provider_id, providers),
    color: PROVIDER_COLOR[a.provider_id] ?? "var(--brand)",
    seconds: attemptSeconds(a),
    current: !a.ended_at,
    waiting: stillWaiting(a) || (!!a.ended_at && !Number(a.gpu_seconds) && a.end_reason !== "completed" && !a.external_ref?.heard && !!a.external_ref?.beats),
  }));
  const byProvider = new Map<string, { seconds: number; share: number; whys: string[] }>();
  for (const a of attempts) {
    const cur = byProvider.get(a.provider_id) ?? { seconds: 0, share: 0, whys: [] };
    cur.seconds += attemptSeconds(a);
    cur.share += Math.max(0, Number(a.progress_end ?? (a.ended_at ? a.progress_start : job.progress)) - Number(a.progress_start || 0));
    cur.whys.push(!a.ended_at ? "here now" : a.end_reason === "completed" ? "finished here" : `stopped because ${WHY[whyKey(a)] ?? "of an error"}`);
    byProvider.set(a.provider_id, cur);
  }
  const story = (whys: string[]) => {
    const text = whys.join(", then ");
    return text.charAt(0).toUpperCase() + text.slice(1);
  };
  const started = job.started_at ?? attempts[0]?.started_at ?? null;
  return {
    id: job.id,
    name: job.name,
    status: job.status,
    statusKey: st.key,
    statusLabel: st.label,
    line: waiting ? `Waiting for a machine on ${waiting.where} · ${duration(waiting.seconds)} in its queue · not started yet` : "",
    runningFor: duration(started ? ((job.finished_at ? new Date(job.finished_at).getTime() : now()) - new Date(started).getTime()) / 1000 : null),
    progress: Number(job.progress) || 0,
    silent: job.status === "running" && !waiting && !(Number(job.progress) > 0) && !cnt,
    count: cnt?.label ?? null,
    step: step(job),
    pace: paceText,
    timeLeft: job.status === "done" ? "0m" : waiting ? "not started" : duration(secs),
    providersUsed: new Set(attempts.map((a) => a.provider_id)).size,
    saved: attempts.reduce((s, a) => s + savedOn(a), 0),
    startedAt: started,
    finishAt: job.status === "done" ? job.finished_at : secs != null ? new Date(now() + secs * 1000).toISOString() : null,
    journey,
    remainingSeconds: job.status === "done" ? 0 : secs ?? 0,
    stops: [...byProvider.entries()].map(([p, v]) => ({
      provider: p, name: providerName(p, providers), color: PROVIDER_COLOR[p] ?? "var(--brand)",
      share: Math.min(1, v.share), seconds: v.seconds, why: story(v.whys),
    })),
    events: events.map((e) => ({ ts: e.ts, type: e.type, text: (EVENT_TEXT[e.type] ?? (() => e.type))(e.payload ?? {}) })),
    technical: attempts.map((a) => ({
      provider: a.provider_id, gpu: a.gpu_type, status: a.status, reason: a.end_reason, message: a.message,
      link: a.external_ref?.url ?? null,
    })),
    approval: job.status === "awaiting_approval"
      ? approvalOf(job.estimate?.approval) : undefined,
    held: held(job, providers),
    gpu: metrics[0]
      ? { util: metrics[0].gpu_util, vramUsed: metrics[0].vram_used_mb, vramTotal: metrics[0].vram_total_mb, ts: metrics[0].ts }
      : null,
    gpuHistory: metrics.map((m) => Number(m.gpu_util ?? 0)).reverse(),
    logTail: logs,
  };
}

export async function providerCards() {
  const db = dataClient();
  const rows = ((await db.from("providers").select("*").order("id")).data ?? []) as Row[];
  // Discovered providers are listed apart (usable()); a disabled one is not shown anywhere.
  return rows.filter((p) => p.source !== "discovery" && p.status !== "disabled").map((p) => ({
    id: p.id,
    name: p.name,
    kind: p.kind,
    status: p.status,
    signupUrl: p.signup_url,
    requirements: p.requirements ?? {},
    creditModel: p.credit_model ?? {},
    gpus: ((p.gpu_catalog ?? []) as Row[]).map((g) => g.type),
    color: PROVIDER_COLOR[p.id] ?? "var(--brand)",
  }));
}

export type Report = {
  days: number;
  totals: { gpuHours: number; saved: number; spent: number; done: number; stopped: number; switches: number };
  providers: { id: string; name: string; color: string; gpuHours: number; saved: number; spent: number; runs: number; errors: number; switches: number }[];
  daily: { day: string; label: string; total: number; parts: { id: string; color: string; hours: number }[] }[];
};

export async function report(days = 30): Promise<Report> {
  const db = dataClient();
  const since = new Date(Date.now() - days * 86400000);
  const [attemptsRes, providersRes, jobsRes] = await Promise.all([
    db.from("attempts").select("provider_id,gpu_seconds,cost_usd,market_cost_usd,started_at,end_reason").gte("started_at", since.toISOString()).limit(5000),
    db.from("providers").select("id,name"),
    db.from("jobs").select("status,created_at,name").gte("created_at", since.toISOString()).limit(2000),
  ]);
  const attempts = (attemptsRes.data ?? []) as Row[];
  const names = new Map(((providersRes.data ?? []) as Row[]).map((p) => [p.id, p.name as string]));
  const jobs = ((jobsRes.data ?? []) as Row[]).filter((j) => !String(j.name).startsWith("smoke-"));
  const moved = new Set(["session_limit", "preempted", "credit_exhausted", "error"]);
  const per = new Map<string, Report["providers"][number]>();
  const byDay = new Map<string, Map<string, number>>();
  for (const a of attempts) {
    const id = a.provider_id as string;
    const row = per.get(id) ?? { id, name: names.get(id) ?? id, color: PROVIDER_COLOR[id] ?? "var(--brand)", gpuHours: 0, saved: 0, spent: 0, runs: 0, errors: 0, switches: 0 };
    const hours = Number(a.gpu_seconds || 0) / 3600;
    row.gpuHours += hours;
    row.spent += Number(a.cost_usd || 0);
    row.saved += savedOn(a);
    row.runs += 1;
    row.errors += a.end_reason === "error" ? 1 : 0;
    row.switches += moved.has(a.end_reason) ? 1 : 0;
    per.set(id, row);
    const day = String(a.started_at).slice(0, 10);
    const d = byDay.get(day) ?? new Map<string, number>();
    d.set(id, (d.get(id) ?? 0) + hours);
    byDay.set(day, d);
  }
  const shown = Math.min(days, 14);
  const daily = Array.from({ length: shown }, (_, i) => {
    const date = new Date(Date.now() - (shown - 1 - i) * 86400000);
    const day = date.toISOString().slice(0, 10);
    const parts = [...(byDay.get(day) ?? new Map<string, number>()).entries()].map(([id, hours]) => ({ id, color: PROVIDER_COLOR[id] ?? "var(--brand)", hours }));
    return { day, label: date.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }), total: parts.reduce((s, p) => s + p.hours, 0), parts };
  });
  const providers = [...per.values()].sort((a, b) => b.gpuHours - a.gpuHours);
  return {
    days,
    totals: {
      gpuHours: providers.reduce((s, p) => s + p.gpuHours, 0),
      saved: providers.reduce((s, p) => s + p.saved, 0),
      spent: providers.reduce((s, p) => s + p.spent, 0),
      done: jobs.filter((j) => j.status === "done").length,
      stopped: jobs.filter((j) => j.status === "failed").length,
      switches: providers.reduce((s, p) => s + p.switches, 0),
    },
    providers,
    daily,
  };
}

/** Free GPU sources found by the weekly discovery that passed every check (see discovery.py): free credit
 * confirmed today, open to anyone, NVIDIA, runs batch jobs, official API, terms allow it, and people report
 * using it. Anything else is never shown. */
export async function usable() {
  const db = dataClient();
  const rows = ((await db.from("providers").select("id,name,signup_url,requirements,credit_model,status,source")
    .eq("source", "discovery").eq("status", "pending_adapter").order("name")).data ?? []) as Row[];
  return rows.map((p) => ({
    id: p.id as string,
    name: p.name as string,
    url: p.signup_url as string,
    text: (p.requirements?.notes ?? "") as string,
    phone: !!p.requirements?.phone,
    card: !!p.requirements?.card,
  }));
}
