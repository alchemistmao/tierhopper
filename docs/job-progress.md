# Progress: the calling standard

Every job sent to TierHopper says how it reports progress. It is part of the job's contract and it is
checked when the job is sent, before any machine starts. A job that does not follow it is refused with a
message that says what to add; nothing is lost, fix it and send again.

## 1. Declare it in `tierhopper.yaml` (required)

```yaml
progress: {unit: prompts}   # the job reports; `unit` is the word for what it counts
```

or, only when the job truly has nothing to count (a few seconds of work, a single indivisible call):

```yaml
progress: none              # shown as running, with no percentage and no time left
```

`unit` is lowercase letters, in the plural: `prompts`, `pages`, `documents`, `images`, `steps`, `epochs`.

## 2. Report it from the code

TierHopper puts a small file, `tierhopper_job.py`, at the top of every job. It has no dependencies.

```python
from tierhopper_job import Progress

bar = Progress(total=1050)      # how many units the WHOLE job has
...
bar.add()                       # one more unit finished (bar.add(n) for n at once)
```

What the owner sees, everywhere the job appears: `282 of 1050 prompts`, a bar at 27%, and the time left once
the pace is steady.

### The rule that matters: `total` is the whole job

A job usually has several stages. Add them all up **before starting** and keep one `Progress` for the job:

```python
bar = Progress(total=len(questions) + len(documents))   # stage 1 + stage 2

for chunk in bar.chunks(questions, 64):                 # stage 1
    answers += llm.generate(chunk, sampling)
for chunk in bar.chunks(documents, 64):                 # stage 2 keeps counting on the same bar
    summaries += llm.generate(chunk, sampling)
```

`bar.chunks(items, n)` hands out the items `n` at a time and counts each group when it is finished.

Do **not** create one `Progress` per stage: the bar would reach the end and start again, and the time left
would be wrong. If a later stage's size is only known after an earlier one, count what the whole job is
made of from the start (input files, rows, documents) rather than the calls each stage happens to make.

### vLLM and other batch libraries

`llm.generate(all_prompts)` is one call that says nothing until it ends. Split it:

```python
for chunk in bar.chunks(prompts, 64):
    outputs += llm.generate(chunk, sampling)
```

vLLM still batches inside each chunk. Choose a chunk that takes around a minute on a small GPU, so the bar
moves steadily. With a model server (`serve:` in the yaml) and concurrent requests, call `bar.add()` as each
answer arrives.

### Training

```python
bar = Progress(total=epochs * steps_per_epoch)
for epoch in range(epochs):
    for batch in loader:
        train_step(batch)
        bar.add()
```

Reporting every step is fine: only the latest count is sent, a few times a minute.

### Jobs that resume from a checkpoint

Start the count where the last run stopped:

```python
bar = Progress(total=len(pages), done=already_done)
```

### Jobs split in parts (`shard:`)

Each part reports its own share: `Progress(total=len(my_items))`. TierHopper adds the parts up.

### Not Python

Print this line yourself, flushed, counting the whole job: `TIERHOPPER_PROGRESS <done> <total>`

```bash
echo "TIERHOPPER_PROGRESS 37 150"
```

## 3. What TierHopper checks and shows

- Sent without `progress:` → refused, with the two options above.
- `progress: {unit: ...}` but no file of the job uses `tierhopper_job` (or prints the line) → refused.
- Only `TIERHOPPER_PROGRESS` lines count as the job's progress. A library's own bar (tqdm, vLLM, downloads)
  is one stage among several, so it is shown under its own name as the current step
  ("Current step: Processed prompts 693 of 768") and never as the percentage of the job.
- The bar reaches 100% only when the job has ended.
- `job_status` returns `count` ("282 of 1050 prompts") and `current_step`.

## 4. Running the script on your own computer

`tierhopper helper <job folder>` copies `tierhopper_job.py` into the folder so the import works locally. On
TierHopper the current version of the file is always used, whatever is in the folder.

## Checklist for an existing job

1. Add `progress: {unit: <what you count>}` to `tierhopper.yaml`.
2. In the script: `from tierhopper_job import Progress`, one `bar = Progress(total=<whole job>)`.
3. Replace each single big call by a loop over `bar.chunks(items, n)`, or call `bar.add()` per unit.
4. `submit_job(spec_path=..., dry_run=true)` confirms the job is accepted.
