"""Progress reporting for a job that runs on TierHopper. Shipped inside every job as `tierhopper_job.py`.

Standard library only; works the same when the script runs on your own computer.

    from tierhopper_job import Progress

    bar = Progress(total=len(questions) + len(documents))   # the WHOLE job, every stage added up
    for chunk in bar.chunks(questions, 32):                  # stage 1, 32 at a time
        answers += llm.generate(chunk, params)
    for chunk in bar.chunks(documents, 32):                  # stage 2 keeps counting on the same bar
        summaries += llm.generate(chunk, params)

or, for a plain loop:

    from tierhopper_job import progress
    for i, page in enumerate(pages, 1):
        handle(page)
        progress(i, len(pages))

Each call prints one line, `TIERHOPPER_PROGRESS <done> <total>`. TierHopper reads exactly that line and shows
"<done> of <total> <unit>" with the unit declared in tierhopper.yaml (`progress: {unit: pages}`).
"""

MARK = "TIERHOPPER_PROGRESS"


def progress(done, total):
    """Report that `done` of `total` units of the whole job are finished."""
    done, total = int(done), int(total)
    if total < 1 or done < 0:
        raise ValueError("progress(done, total): total must be at least 1 and done cannot be negative")
    print(f"{MARK} {min(done, total)} {total}", flush=True)


class Progress:
    """One counter for the whole job. `done` is where a resumed job starts from."""

    def __init__(self, total, done=0):
        self.total, self.done = int(total), int(done)
        progress(self.done, self.total)

    def add(self, n=1):
        """`n` more units are finished."""
        self.done += int(n)
        progress(self.done, self.total)

    def chunks(self, items, size):
        """Yield `items` in lists of `size`; each list is counted as finished when the loop comes back for
        the next one (so a chunk that fails is not counted)."""
        items = list(items)
        for start in range(0, len(items), int(size)):
            chunk = items[start:start + int(size)]
            yield chunk
            self.add(len(chunk))
