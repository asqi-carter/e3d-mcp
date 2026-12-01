"""The one resolver for files the service reads from its data folder (``Config.data_dir``).

A file argument is a bare name or a relative path inside one fixed subfolder (``views``, ``parts``, ``replay``, ``textures``, ``pid``).
:func:`resolve` refuses an absolute path, ``..`` and anything that resolves outside the subfolder with
``invalid_value``, and it does so before it reads anything.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Tuple

from service.config import Config
from service.errors import E3DError

#: The subfolders of the data folder that file arguments may name.
SUBFOLDERS: Tuple[str, ...] = ("views", "parts", "replay", "textures", "pid", "trends")

_DRIVE = re.compile(r"^[A-Za-z]:")


def _refuse(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", message, hint=hint or "Pass a bare file name or a relative path inside the folder.",
                    docs_anchor="invalid_value")


def resolve(config: Config, subfolder: str, name: str, must_exist: bool = True) -> Path:
    """Return the absolute path of ``name`` inside ``<config.data_dir>/<subfolder>``.

    ``name`` must be a non-empty relative path made of plain components. An absolute path (POSIX, drive or UNC),
    any ``..`` component, a control character, or a path whose resolved location (symlinks followed) is outside
    the subfolder raises ``invalid_value``; the checks run before anything is read. With ``must_exist`` (default)
    the file must also exist, else ``invalid_value``. Raises ``ValueError`` for a subfolder not in :data:`SUBFOLDERS`.
    """
    if subfolder not in SUBFOLDERS:
        raise ValueError(f"datafiles: unknown subfolder {subfolder!r}")
    if not isinstance(name, str) or not name.strip():
        raise _refuse(f"a file name inside {subfolder}/ is required.")
    if any(ord(c) < 32 for c in name):
        raise _refuse("file name contains a control character.")
    parts = re.split(r"[\\/]", name)
    if name[0] in "/\\" or _DRIVE.match(name) or Path(name).is_absolute():
        raise _refuse(f"{name!r} is an absolute path; files are read only from the {subfolder} folder.",
                      f"Pass a name relative to {subfolder}/, e.g. 'inspection.json'.")
    if any(p == ".." for p in parts) or ".." in name:
        raise _refuse(f"{name!r} contains '..'; files are read only from the {subfolder} folder.")
    if any(not p.strip() for p in parts):
        raise _refuse(f"{name!r} has an empty path component.")
    root = (Path(config.data_dir) / subfolder).resolve()
    target = root.joinpath(*parts).resolve()
    if target == root or root not in target.parents:
        raise _refuse(f"{name!r} resolves outside the {subfolder} folder.")
    if must_exist and not target.is_file():
        raise _refuse(f"{name!r} was not found in the {subfolder} folder.",
                      f"Put the file at {root / Path(*parts)} (data folder: E3D_DATA_DIR).")
    return target
