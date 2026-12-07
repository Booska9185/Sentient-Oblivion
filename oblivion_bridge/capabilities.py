"""Expose the extracted xOBSE capability surface to bridge tooling."""
from __future__ import annotations

import csv
from collections import Counter
from pathlib import Path


def module_snapshot(root: Path) -> dict[str, object]:
    path = root / "data" / "obse_capability_modules.csv"
    counts: Counter[str] = Counter()
    names: dict[str, list[str]] = {}
    if not path.is_file():
        return {"source": str(path), "unique_commands": 0, "modules": {}}
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            module = row.get("module", "other") or "other"
            name = row.get("name", "")
            counts[module] += 1
            names.setdefault(module, [])
            if name and len(names[module]) < 24:
                names[module].append(name)
    return {
        "source": str(path),
        "unique_commands": sum(counts.values()),
        "modules": {module: {"count": counts[module], "examples": names.get(module, [])} for module in sorted(counts)},
    }
