"""Progress the job itself prints: "N of M" lines with a word saying what is counted.

A job that wants a progress bar prints lines like "progress 37 of 150", "página 37 de 150" or "Epoch 3 of 10".
We turn the latest one into {done, total, unit}. Nothing else is read as progress: a bare "3/90" or a library's
tqdm bar says nothing about the whole job (a job prints many of them), so it is never guessed from.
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
