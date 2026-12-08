"""Progress of a job, read from what the job prints. Three readers, each for one exact thing:

- `parse_report`: the contract. A job that declares `progress: {unit: ...}` reports through `tierhopper_job`,
  which prints `TIERHOPPER_PROGRESS <done> <total>` counting the whole job. Read exactly, nothing inferred.
- `parse_step`: the stage a library is showing right now (a tqdm bar such as "Processed prompts: 90%|...|
  693/768"). It is shown as the current step under its own name, never as the progress of the whole job:
  a job prints many such bars, one per stage.
- `parse_counter`: jobs sent before the contract existed, which print "page 37 of 150" in free text.
"""

from __future__ import annotations

import re

UNITS = {
    "página": "pages", "pagina": "pages", "páginas": "pages", "paginas": "pages", "page": "pages", "pages": "pages",
    "doc": "documents", "docs": "documents", "document": "documents", "documento": "documents",
    "documentos": "documents", "documents": "documents",
    "imagem": "images", "imagens": "images", "image": "images", "images": "images", "img": "images",
    "arquivo": "files", "arquivos": "files", "file": "files", "files": "files",
    "step": "steps", "steps": "steps", "passo": "steps", "passos": "steps",
    "epoch": "epochs", "epochs": "epochs", "época": "epochs", "epoca": "epochs",
    "batch": "batches", "batches": "batches", "lote": "batches", "lotes": "batches",
    "item": "items", "items": "items", "itens": "items", "sample": "samples", "samples": "samples",
    "amostra": "samples", "amostras": "samples",
    "progress": "steps", "progresso": "steps",
}
# "<word> 37 de 150" / "37 of 150 <word>" / "37/150"; the unit word is optional.
COUNTER = re.compile(
    r"(?:(?P<before>[^\W\d_]+)\s+)?(?P<done>\d{1,7})\s*(?:/|de|of|out of)\s*(?P<total>\d{1,7})"
    r"(?:\s+(?P<after>[^\W\d_]+))?",
    re.IGNORECASE)
# Bars printed while a job gets ready (model weights, packages, GPU warm-up): not the job's work.
SETUP = re.compile(r"^\W*(?:\([^)]*\)\s*)?(loading|downloading|fetching|capturing|installing|collecting|compiling)\b",
                   re.IGNORECASE)


REPORT = re.compile(r"^\s*TIERHOPPER_PROGRESS (\d{1,12}) (\d{1,12})\s*$")
# tqdm's own format: "<label>:  90%|█████████ | 693/768 [38:16<05:05, ...]". The label is what the stage is.
STEP = re.compile(r"(?P<label>[^:|\r\n]{2,60}):\s+\d{1,3}%\|[^|]*\|\s*(?P<done>\d{1,12})/(?P<total>\d{1,12})\b")
PROCESS_TAG = re.compile(r"^\s*\([^)]*\)\s*")  # "(EngineCore pid=756) " in front of a line: who printed it


def parse_report(lines: list[str]) -> dict | None:
    """The latest `TIERHOPPER_PROGRESS <done> <total>` line, as {done, total}; None when there is none."""
    for line in reversed(lines):
        match = REPORT.match(line)
        if match and int(match[2]) >= 1 and int(match[1]) <= int(match[2]):
            return {"done": int(match[1]), "total": int(match[2])}
    return None


def parse_step(lines: list[str]) -> dict | None:
    """The stage a library bar is showing in the latest lines, as {label, done, total}; None when none is."""
    for line in reversed(lines):
        found = list(STEP.finditer(PROCESS_TAG.sub("", line)))
        if found:
            last = found[-1]
            done, total = int(last["done"]), int(last["total"])
            if total >= 1 and done <= total:
                return {"label": last["label"].strip(), "done": done, "total": total}
    return None


def parse_counter(lines: list[str]) -> dict | None:
    """The latest counter the job printed with its unit word ("page 3 of 9"); None when it printed none."""
    for line in reversed(lines):
        if SETUP.search(line):
            continue
        for match in COUNTER.finditer(line):
            done, total = int(match["done"]), int(match["total"])
            if total < 2 or done > total:  # dates, versions, ratios like 16/9
                continue
            words = [(match["before"] or "").lower(), (match["after"] or "").lower()]
            unit = next((UNITS[w] for w in words if w in UNITS), None)
            if unit:
                return {"done": done, "total": total, "unit": unit}
    return None
