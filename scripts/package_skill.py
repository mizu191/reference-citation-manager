#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Create a clean Skill staging directory accepted by the challenge precheck.

Only documented source/resource suffixes are copied. Version-control metadata,
caches, generated test fixtures, and unknown file types are excluded rather
than renamed. The destination must be new or empty to prevent silent overwrites.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import List, Optional

ALLOWED_SUFFIXES = {".md", ".py", ".json", ".bib", ".txt"}
EXCLUDED_PARTS = {".git", "__pycache__", ".pytest_cache"}


def package_skill(source: Path, output: Path) -> List[Path]:
    source = source.resolve()
    output = output.resolve()
    if not (source / "SKILL.md").is_file():
        raise ValueError(f"source lacks top-level SKILL.md: {source}")
    if output == source or source in output.parents:
        raise ValueError("output must be outside the source repository")
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"output is not empty; choose a new directory: {output}")
    output.mkdir(parents=True, exist_ok=True)
    copied: List[Path] = []
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(source)
        if any(part in EXCLUDED_PARTS or part.startswith(".") for part in rel.parts):
            continue
        if any(part.startswith("_tmp") or part.startswith("tmp") for part in rel.parts[:-1]):
            continue
        if path.suffix.lower() not in ALLOWED_SUFFIXES:
            continue
        target = output / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied.append(rel)
    if not copied:
        raise RuntimeError("no supported Skill resources were copied")
    return copied


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        copied = package_skill(Path(args.source), Path(args.output))
    except Exception as exc:
        print(f"packaging failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"packaged {len(copied)} files to {Path(args.output).resolve()}")
    for rel in copied:
        print(rel.as_posix())
    return 0


if __name__ == "__main__":
    sys.exit(main())
