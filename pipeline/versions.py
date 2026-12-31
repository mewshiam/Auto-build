"""Version comparison — the single implementation for the pipeline."""
from __future__ import annotations

import re


def normalize(version: str) -> list[int]:
    parts = []
    for part in str(version).split("."):
        m = re.match(r"(\d+)", part)
        parts.append(int(m.group(1)) if m else 0)
    m = re.search(r"build\s+(\d+)", str(version), re.IGNORECASE)
    if m:
        parts.append(int(m.group(1)))
    m = re.search(r"\((\d+)\)$", str(version))
    if m:
        parts.append(int(m.group(1)))
    return parts


def compare(a: str, b: str) -> int:
    """-1 if a < b, 0 if equal, 1 if a > b (zero-padded)."""
    na, nb = normalize(a), normalize(b)
    width = max(len(na), len(nb))
    na += [0] * (width - len(na))
    nb += [0] * (width - len(nb))
    return (na > nb) - (na < nb)


def is_newer(candidate: str, reference: str) -> bool:
    if not candidate:
        return False
    if not reference:
        return True
    return compare(candidate, reference) > 0


def highest(versions) -> str:
    best = ""
    for v in versions:
        if v and (not best or compare(v, best) > 0):
            best = v
    return best
