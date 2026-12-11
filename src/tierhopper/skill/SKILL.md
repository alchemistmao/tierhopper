---
name: tierhopper
description: Run heavy GPU work (training, evals, batch inference, benchmarks) on free cloud GPU tiers through the TierHopper MCP server instead of the local machine. Use when a task needs a GPU, more than ~8 GB RAM, or more than a few minutes of heavy compute.
---

# TierHopper

TierHopper runs a job on free cloud GPU credit and moves it by itself when a place runs out. Use its MCP tools; do not run heavy jobs on the local machine.

## When to use
- Anything that needs CUDA, or a model that does not fit in ~6 GB of RAM.
- Experiments that take more than a few minutes of heavy compute.
- Not for quick CPU scripts, unit tests or anything touching local-only files that cannot be shipped.

## First time / test job
If the user wants to try TierHopper, run `tierhopper init <folder>` in the shell (it creates a tiny example
that reports which GPU it got), then follow the flow below with that folder.

## How to package a job
1. Put the code in one directory and keep it small: code only. A packed folder under 900 KB can run on
   every GPU in any install; bigger folders are accepted up to 200 MB (20 MB in the simple install without
   storage) and take longer to send. The script
   downloads data and models itself (Hugging Face, URLs).
2. Add `tierhopper.yaml` next to the code:

```yaml
name: my-run            # lowercase, digits, . _ -
project: my-project
entrypoint: python run.py --split test
requirements: requirements.txt
gpu:
  min_vram_gb: 16       # per GPU
estimate_hours: 1       # size of the job in hours ON A T4; faster GPUs finish proportionally sooner
timeout_minutes: 120
disk_gb: 60             # free disk the job needs for what it downloads and writes; omit for small jobs
progress: {unit: prompts}   # REQUIRED: what the job counts (pages, prompts, steps...), or `progress: none`
outputs: [results/]     # folders/files brought back
```

3. The script must write everything it wants back under the `outputs` paths.
   Secrets (a Hugging Face token for gated models, ...): list the names, `secrets: [HF_TOKEN]`; the job
   reads them as environment variables. Never put a value in the folder or the yaml. If `submit_job`
   answers that a secret is not saved, tell the user to run `tierhopper secret set HF_TOKEN` in a terminal
   (hidden input); never ask for the value in the chat.
4. Long jobs: add `checkpoint: {dir: checkpoints/, every_minutes: 10}` and make the script resume from
   `$TH_CHECKPOINT_DIR` when `$TH_RESUMED` is `1`. Write checkpoint files atomically (write a temp file,
   then rename) — the job can be stopped at any moment. Write progress (0..1) to `$TH_PROGRESS_FILE`.
5. Progress is part of the job's contract; `submit_job` refuses a job that does not follow it.
   - In the yaml: `progress: {unit: prompts}` (the job reports; `unit` is the plural word for what it
     counts). `progress: none` only when there is truly nothing to count.
   - In the code, with the file TierHopper puts in every job (`tierhopper_job.py`, no dependencies):
     ```python
     from tierhopper_job import Progress
     bar = Progress(total=len(questions) + len(documents))  # the WHOLE job: every stage added up
     for chunk in bar.chunks(questions, 64):                 # stage 1, counted as each chunk finishes
         answers += llm.generate(chunk, sampling)
     for chunk in bar.chunks(documents, 64):                 # stage 2 goes on counting on the same bar
         summaries += llm.generate(chunk, sampling)
     ```
     or `bar.add()` after each unit (a training step, a page). One `Progress` per job, never one per stage.
   - vLLM and other batch libraries: never one `generate(all_prompts)` call, which is silent until it ends.
     Loop over `bar.chunks(prompts, n)` with a chunk that takes about a minute; vLLM still batches inside it.
   - Resumed job: `Progress(total=..., done=already_done)`. Job with `shard:`: each part reports its own
     share, TierHopper adds them up. Not Python: print `TIERHOPPER_PROGRESS <done> <total>` yourself.
   - Only that report is the job's progress. A library's own bar (tqdm, vLLM, downloads) is shown as the
     current step under its own name, never as the percentage of the job.
   - To run the script locally too: `tierhopper helper <folder>` copies `tierhopper_job.py` there.
6. Environment. A job can land on any provider and move between them, so it may count only on this:
   - System tools on every machine: `git`, `curl`, `wget`, `gcc`, `g++` (TierHopper checks them when the
     run starts and installs the missing ones). Anything else goes under `apt:`.
   - Python packages: NOTHING is promised. The Python version and the preinstalled packages differ per
     provider, so every package the job imports goes in `requirements.txt`, with versions pinned. Write code
     that runs on Python 3.11 and 3.12.
   - Disk: NOTHING is promised unless the job declares `disk_gb`, the free space it needs for everything it
     downloads and writes (model weights, a merged model, datasets, results). A job that downloads a model
     and saves another copy of it needs room for both. With `disk_gb` the job only goes where that much is
     free; without it a machine may have as little as 26 GB free and the job fails with "No space left on
     device".
   - `tierhopper env` shows the machine each provider really gave on its latest runs (OS, Python, tools,
     preinstalled packages, RAM, disk), measured there.
   There is no CUDA compiler (`nvcc`) by default, so vLLM runs with its built-in sampler
   (`VLLM_USE_FLASHINFER_SAMPLER=0` is set for you). Only if the job itself compiles GPU kernels at run
   time (custom CUDA extensions, JIT kernels) add `cuda_compiler: true`; it makes the machine start slower.
7. Secrets never go in the package; `.env*`, key files and `.git` are excluded automatically.

## Flow
1. `submit_job(spec_path=<absolute path>)` → returns `job_id`. Just submit: there is nothing to confirm with
   the user first (`dry_run=true` only checks that the yaml is valid).
2. Right after submitting, run the command given in `when_it_ends` (`tierhopper watch <job_id>`) as a
   background shell command. It exits when the job ends, with the results already downloaded, and that
   brings you back to tell the user — do not wait for them to ask whether it finished. Keep working on
   other things meanwhile; do not poll in a loop.
   `job_status(job_id)` shows where it is at any moment (`count`: "282 of 1050 prompts", `current_step`); when `status` is `done`, `fetch_results(job_id, dest_dir=...)` brings the results back.
   `job_logs(job_id, contains="error")` shows what the job printed — use it to see why a job failed or is slow.
   `list_jobs()` finds a job_id (e.g. after a new session). Never query the TierHopper database directly.
   `pause_job`, `resume_job` and `cancel_job` control a job. Submit once: if a reply was cut off, call
   `list_jobs` before submitting again, so the same job is not launched twice.

## Which GPU runs it
TierHopper picks the GPU and the place. Give a realistic `estimate_hours` and the `min_vram_gb` the job
really needs; do not pin `gpu.types` unless the user asks for a specific GPU.

## Rules
- Always submit a job that is ready. Never check free credit, provider availability or cost, and never hold
  a job back, postpone it or ask the user whether to wait because of them. TierHopper queues the job and
  settles where and when it runs with its owner. Your part is: submit, wait, report the result.
- Where a job runs is TierHopper's decision, never yours. Do not ask the user which provider or GPU to use,
  do not suggest one, and do not ask whether to pay for a paid one. When a paid provider would be needed,
  TierHopper itself asks its owner in the TierHopper app, with an approve button. Never relay that question
  and never run `tierhopper approve`. If a job is `awaiting_approval`, say once, in one line, that it is
  waiting for their OK in the TierHopper app, and keep waiting.
- If a job is `needs_attention`, its program ended with an error on a machine that worked. TierHopper kept
  it where it was (it does not move a failing program to another provider) and kept what it saved. Read
  `job_logs`. Cause in the job's code or requirements: fix it and submit the fixed job. Job is right and the
  machine lacked something TierHopper promises (item 6): tell the user; once that is fixed, `retry_job` sends
  the same job again to the same provider, from its last save.
- If `submit_job` answers that TierHopper is not set up yet, give the user the command it names. Nothing else
  about providers is yours to handle.
- Local mode (no cloud scheduler): a job only moves forward when you call `job_status`, so check on it.
