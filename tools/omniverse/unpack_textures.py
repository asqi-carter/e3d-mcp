#!/usr/bin/env python3
"""Unpack the tN.* texture entries of a raw3d recording into a Materials folder.

A raw3d is a zip (Model.xml, vN.dat, iN.dat, tN.jpg/png). The USD that the Omniverse connector writes refers to the
textures as ``Materials/tN.<ext>`` beside the ``.usd``, so they must be unzipped there. Only entries named exactly
``t<digits>.<extension>`` at the top of the archive are written; everything else (the model, the vertex and index data)
is left alone, and no entry can write outside the output folder.

    unpack_textures.py recording.raw3d [--out DIR]     (default DIR: Materials next to the raw3d)

An existing file of the same size is left alone; a different file of the same name is an error unless ``--force``.
Standard library only.
"""
from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path
from typing import List, Optional, Sequence

TEXTURE_ENTRY = re.compile(r"^t\d+\.[A-Za-z0-9]+$")


def texture_entries(names: Sequence[str]) -> List[str]:
    """Return the archive entry names that are textures: exactly ``t<digits>.<ext>``, no folder part."""
    return [n for n in names if TEXTURE_ENTRY.fullmatch(n)]


def unpack_textures(raw: Path, out: Path, force: bool = False) -> List[str]:
    """Unzip the tN.* textures of ``raw`` into ``out`` and return the names, sorted.

    Raises ``FileExistsError`` for an existing file of another size (unless ``force``) and ``zipfile.BadZipFile`` if
    ``raw`` is not a zip. ``out`` is created only when there is at least one texture.
    """
    done: List[str] = []
    with zipfile.ZipFile(raw) as zf:
        for info in zf.infolist():
            if not TEXTURE_ENTRY.fullmatch(info.filename):
                continue
            target = out / info.filename
            if target.exists() and target.stat().st_size == info.file_size:
                done.append(info.filename)
                continue
            if target.exists() and not force:
                raise FileExistsError(f"{target} exists with another size; use --force to replace it")
            out.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))
            done.append(info.filename)
    return sorted(done)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry; prints one line per texture and the count. Returns the exit code."""
    ap = argparse.ArgumentParser(description="Unpack the tN.* textures of a raw3d into Materials/.")
    ap.add_argument("raw", type=Path, help="the .raw3d recording")
    ap.add_argument("--out", type=Path, default=None, help="output folder (default: Materials next to the raw3d)")
    ap.add_argument("--force", action="store_true", help="replace an existing texture of another size")
    args = ap.parse_args(argv)
    if not args.raw.is_file():
        ap.error(f"{args.raw} is not a file")
    out = args.out or args.raw.parent / "Materials"
    try:
        names = unpack_textures(args.raw, out, args.force)
    except (zipfile.BadZipFile, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for n in names:
        print(out / n)
    print(f"{len(names)} texture(s) in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
