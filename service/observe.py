"""The ``e3d_observe`` tool: look at the scene without changing it.

Actions (PRD 0003 task 2):

* ``screenshot`` - the bridge (``e3db_view_shot``) saves a PNG under the documents folder
  ``e3d-mcp\\shots\\<ts>.png`` and returns ``{path, width, height, bytes}``. The service answers with that path plus
  a 320-px-wide thumbnail (an MCP image block), never the full image, to keep the agent's context small.
* ``view`` - ``e3db_view`` moves the camera (focus a visual, or position/target) and returns the camera afterwards.
* ``log`` - ``e3db_log_tail`` returns the capped tail of the Emulate3D log with a ``truncated`` flag.
* ``series`` - one shot per named view (``e3db_view`` then ``e3db_view_shot``) into ``e3d-mcp\\shots\\<series>``, with a
  memory stop, camera restore and one contact sheet (PRD 0006 task 2).
* ``view_save`` - store the current camera as a named view in ``views/<set>.json`` in the data folder.

The read-only half of recording lives here too: :func:`record_status` (``e3db_record_status``) says whether a recording
is running. Starting and stopping a recording and the camera ``path`` advance or write, so they are in
:mod:`service.film` (``e3d_record``), never in ``e3d_observe``.

Everything takes an :class:`Upstream` explicitly (only ``call`` is used). The thumbnail is produced with a small
pure-Python PNG codec (stdlib ``zlib``/``struct``) so the service needs no imaging dependency.
"""
from __future__ import annotations

import json
import os
import re
import struct
import time
import zlib
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Dict, List, Optional, Tuple

from service import core, datafiles
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream

ACTIONS: Tuple[str, ...] = ("screenshot", "view", "log", "series", "view_save")

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
MIN_SIZE = 64
MAX_WIDTH = 3840
MAX_HEIGHT = 2160
THUMB_WIDTH = 320
#: Contact sheet: thumbnails tiled this many to a row, on a dark background.
SHEET_COLUMNS = 3
SHEET_NAME = "sheet.png"
SHEET_BACKGROUND = 32
MAX_SERIES_VIEWS = 100
#: Relative to the bridge machine's Documents folder; the bridge refuses anything outside it.
SHOT_DIR = "e3d-mcp\\shots"

DEFAULT_LOG_LINES = 100
MAX_LOG_LINES = 500
#: Total characters of log text returned; oldest lines are dropped first.
MAX_LOG_CHARS = 20000

VIEW_TOOL = "e3db_view"
VIEW_SHOT_TOOL = "e3db_view_shot"
VIEW_RESTORE_TOOL = "e3db_view_restore"
STATUS_TOOL = "e3db_status"
LOG_TOOL = "e3db_log_tail"
RECORD_STATUS_TOOL = "e3db_record_status"

_OUTDATED_HINT = "Rebuild and reload bridge/E3dBridge.cs in Emulate3D, then restart its MCP server."


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", message, hint=hint, docs_anchor="invalid_value")


def _bridge(up: Upstream, tool: str, args: Dict[str, Any], timeout_s: Optional[float] = None) -> Dict[str, Any]:
    """Call a bridge tool once and return its decoded JSON object (typed error on failure or a non-object reply).

    ``timeout_s`` replaces the default upstream timeout for slow calls (an export).
    """
    res = up.call(tool, args) if timeout_s is None else up.call(tool, args, timeout_s=timeout_s)
    if not res.ok:
        raise core.bridge_error(res.error_message or f"empty result from {tool}", upstream=up)
    data = res.value
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    if not isinstance(data, dict):
        raise E3DError("bridge_outdated", f"{tool} returned an unexpected reply: {res.raw_text[:200]}",
                       hint=_OUTDATED_HINT, docs_anchor="bridge_outdated")
    return data


def _int_in(name: str, value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _invalid(f"{name} must be an integer in {lo}..{hi}.", f"Example: {name}={min(max(lo, 720), hi)}.")
    return value


# ---- PNG thumbnail (pure Python) ----

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}


def _chunks(data: bytes) -> List[Tuple[bytes, bytes]]:
    if not data.startswith(_PNG_SIG):
        raise ValueError("not a PNG file")
    out, pos = [], len(_PNG_SIG)
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        out.append((kind, data[pos + 8:pos + 8 + length]))
        pos += 12 + length
        if kind == b"IEND":
            break
    return out


def _unfilter(raw: bytes, height: int, stride: int, bpp: int) -> List[bytearray]:
    """Undo PNG scanline filtering; returns one bytearray (without the filter byte) per row."""
    rows: List[bytearray] = []
    prev = bytearray(stride)
    pos = 0
    for _ in range(height):
        ft = raw[pos]
        cur = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if len(cur) != stride:
            raise ValueError("truncated PNG data")
        if ft == 1:
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 255
        elif ft == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                cur[i] = (cur[i] + pred) & 255
        elif ft != 0:
            raise ValueError(f"bad PNG filter type {ft}")
        rows.append(cur)
        prev = cur
    return rows


def _encode_png(width: int, height: int, color_type: int, rows: List[bytes]) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return _PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def _downscale(png: bytes, target_width: int) -> Tuple[int, int, int, List[bytes]]:
    """Decode ``png`` and box-filter it to ``target_width`` wide; returns ``(width, height, color_type, rows)``.

    Raises ``ValueError`` for anything the minimal codec does not handle (palette, 16-bit, interlaced, corrupt data).
    """
    chunks = _chunks(png)
    ihdr = next((b for k, b in chunks if k == b"IHDR"), None)
    if ihdr is None or len(ihdr) != 13:
        raise ValueError("PNG has no IHDR")
    w, h, depth, ctype, _comp, _filt, interlace = struct.unpack(">IIBBBBB", ihdr)
    if depth != 8 or ctype not in _CHANNELS or interlace != 0 or w < 1 or h < 1:
        raise ValueError(f"unsupported PNG (depth={depth}, color_type={ctype}, interlace={interlace})")
    ch = _CHANNELS[ctype]
    raw = zlib.decompress(b"".join(b for k, b in chunks if k == b"IDAT"))
    rows = _unfilter(raw, h, w * ch, ch)
    tw = min(target_width, w)
    th = max(1, round(h * tw / w))
    out_rows: List[bytes] = []
    for ty in range(th):
        y0, y1 = ty * h // th, max(ty * h // th + 1, (ty + 1) * h // th)
        sums = [0] * (tw * ch)
        counts = [0] * tw
        for y in range(y0, y1):
            row = rows[y]
            for tx in range(tw):
                x0, x1 = tx * w // tw, max(tx * w // tw + 1, (tx + 1) * w // tw)
                counts[tx] += x1 - x0
                base = tx * ch
                for x in range(x0, x1):
                    o = x * ch
                    for c in range(ch):
                        sums[base + c] += row[o + c]
        out_rows.append(bytes(sums[i] // counts[i // ch] for i in range(tw * ch)))
    return tw, th, ctype, out_rows


def make_thumbnail(png: bytes, target_width: int = THUMB_WIDTH) -> Tuple[bytes, int, int]:
    """Downscale an 8-bit, non-interlaced grey/RGB/RGBA PNG to ``target_width`` pixels wide (box filter).

    Returns ``(png_bytes, width, height)``; the aspect ratio is kept. An image already no wider than
    ``target_width`` is re-encoded at its own size (never upscaled). Raises ``ValueError`` for anything this
    minimal codec does not handle (palette, 16-bit, interlaced, corrupt data).
    """
    tw, th, ctype, rows = _downscale(png, target_width)
    return _encode_png(tw, th, ctype, rows), tw, th


def _to_rgb(ctype: int, width: int, rows: List[bytes]) -> List[bytes]:
    """Convert decoded rows of any supported colour type to packed RGB (alpha is dropped)."""
    out: List[bytes] = []
    for row in rows:
        if ctype == 2:
            out.append(bytes(row))
        elif ctype == 6:
            buf = bytearray(width * 3)
            buf[0::3], buf[1::3], buf[2::3] = row[0::4], row[1::4], row[2::4]
            out.append(bytes(buf))
        else:  # 0 grey, 4 grey+alpha
            grey = row[0::2] if ctype == 4 else row
            buf = bytearray(width * 3)
            buf[0::3] = buf[1::3] = buf[2::3] = grey
            out.append(bytes(buf))
    return out


def make_contact_sheet(pngs: List[bytes], columns: int = SHEET_COLUMNS,
                       thumb_width: int = THUMB_WIDTH) -> Tuple[bytes, int, int]:
    """Tile the ``thumb_width``-px thumbnails of ``pngs`` ``columns`` to a row; returns ``(png_bytes, width, height)``.

    Cells are as large as the biggest thumbnail, packed edge to edge on a dark background, in input order. Raises
    ``ValueError`` when ``pngs`` is empty or one of them is not a PNG this codec handles.
    """
    if not pngs:
        raise ValueError("no frames to tile")
    thumbs = []
    for png in pngs:
        tw, th, ctype, rows = _downscale(png, thumb_width)
        thumbs.append((tw, th, _to_rgb(ctype, tw, rows)))
    cols = max(1, min(columns, len(thumbs)))
    n_rows = (len(thumbs) + cols - 1) // cols
    cell_w = max(t[0] for t in thumbs)
    cell_h = max(t[1] for t in thumbs)
    width, height = cell_w * cols, cell_h * n_rows
    canvas = [bytearray([SHEET_BACKGROUND]) * (width * 3) for _ in range(height)]
    for i, (tw, th, rows) in enumerate(thumbs):
        x0, y0 = (i % cols) * cell_w, (i // cols) * cell_h
        for y, row in enumerate(rows):
            canvas[y0 + y][x0 * 3:(x0 + tw) * 3] = row
    return _encode_png(width, height, 2, [bytes(r) for r in canvas]), width, height


# ---- actions ----

def _shot_path() -> str:
    """The ``savePath`` handed to the bridge: ``e3d-mcp\\shots\\<ts>.png`` (relative to its Documents folder)."""
    return f"{SHOT_DIR}\\{datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:-3]}.png"


def _visible_path(path: str) -> Optional[Path]:
    """The path the bridge reported, as this process can see it (also a Windows path on a Windows host), or None."""
    candidates = [Path(path)]
    if "\\" in path:
        candidates.append(Path(*PureWindowsPath(path).parts))
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _read_shot(path: str) -> Optional[bytes]:
    """Read the PNG the bridge saved, or None when this process cannot see that path."""
    p = _visible_path(path)
    if p is None:
        return None
    try:
        return p.read_bytes()
    except OSError:
        return None


def _private_mb(data: Dict[str, Any]) -> Optional[float]:
    """``private_mb`` from a bridge shot reply when it reports a number, else None."""
    mb = data.get("private_mb")
    if isinstance(mb, bool) or not isinstance(mb, (int, float)) or mb != mb:
        return None
    return float(mb)


def _view_restore(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``view_restore`` from a bridge shot reply when it is an object, else None (an older bridge)."""
    vr = data.get("view_restore")
    return vr if isinstance(vr, dict) else None


def _restore_failed(vr: Optional[Dict[str, Any]]) -> bool:
    """True when the bridge did not confirm the view was put back: ``view_restore.ok`` is anything but true (an unmeasured viewport is ok false)."""
    return vr is not None and vr.get("ok") is not True


def restore_warning(failed: List[str]) -> str:
    """The one warning a series, path or replay gives when any frame had ``view_restore.ok`` false."""
    shown = ", ".join(failed[:5]) + (f" and {len(failed) - 5} more" if len(failed) > 5 else "")
    return (f"view not restored after {len(failed)} frame(s) ({shown}): the 3D view may be the wrong size or stale. "
            "See view_restore.error, viewport, viewport_source and method on the frame; a screenshot or a nudge of the main window usually fixes it.")


def batch_restore_warning(vr: Optional[Dict[str, Any]]) -> str:
    """The warning for a final ``e3db_view_restore`` that was not ``ok`` (``vr`` is the top-level ``view_restore``)."""
    vr = vr or {}
    return (f"view not restored after the batch (pre_size {vr.get('pre_size')}, size {vr.get('size')}): the 3D view may be the "
            f"wrong size or stale. {vr.get('error') or 'see view_restore'}")


class ViewBatch:
    """Keeps frame 1's ``pre_size`` for a batch of shots and runs the one final ``e3db_view_restore``.

    Series, camera path and replay take every frame with ``restore=size`` (the size is put back after each shot, no window
    toggle) and ``preSize`` = the first frame's ``pre_size``; after the batch (in a ``finally``) :meth:`finish` calls
    ``e3db_view_restore(preSize)`` once, which restores the size and measures (the window is toggled only as a fallback).
    """

    def __init__(self) -> None:
        self.pre_size: Optional[str] = None

    def shot_args(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """``args`` plus ``restore='size'`` and, once frame 1 has reported it, ``preSize``."""
        out = dict(args, restore="size")
        if self.pre_size is not None:
            out["preSize"] = self.pre_size
        return out

    def note(self, vr: Optional[Dict[str, Any]]) -> None:
        """Remember ``pre_size`` from a shot's ``view_restore`` (only the first one counts)."""
        if self.pre_size is None and isinstance(vr, dict) and isinstance(vr.get("pre_size"), str) and vr["pre_size"]:
            self.pre_size = vr["pre_size"]

    def finish(self, up: Upstream, call: Optional[Callable[[str, Dict[str, Any]], Any]] = None) -> Optional[Dict[str, Any]]:
        """Call ``e3db_view_restore(preSize)`` once and return its ``view_restore`` (None when no shot reported a ``pre_size``).

        A bridge failure is returned as ``{ok: False, pre_size, error}`` instead of raised, so a stop or error in the batch is not hidden by it.
        ``call`` replaces the default bridge call (replay uses its own timeout).
        """
        if self.pre_size is None:
            return None
        try:
            data = call(VIEW_RESTORE_TOOL, {"preSize": self.pre_size}) if call else _bridge(up, VIEW_RESTORE_TOOL, {"preSize": self.pre_size})
        except E3DError as exc:
            return {"ok": False, "size": None, "pre_size": self.pre_size, "error": f"{VIEW_RESTORE_TOOL} failed: {exc.message}"}
        vr = _view_restore(data) if isinstance(data, dict) else None
        if vr is None:
            return {"ok": False, "size": None, "pre_size": self.pre_size,
                    "error": f"{VIEW_RESTORE_TOOL} returned no view_restore: {json.dumps(data)[:200]}"}
        return vr


def screenshot(up: Upstream, width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
               camera: Optional[str] = None) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """Take a screenshot via ``e3db_view_shot``; return ``(result, thumbnail_png_or_None)``.

    ``result`` is ``{status, action, path, width, height, bytes, thumbnail}`` plus ``private_mb``, ``renderer`` and
    ``view_restore {ok, size, pre_size, shot_size, auto, window_client, toggles, toggle_ms, attempts, error}`` when the bridge reports
    them. A single screenshot uses the bridge's default ``restore=full`` (size put back to ``pre_size`` and measured; the main window is toggled only as
    a fallback when the size did not come back). A restore that is not ``ok`` adds a warning. The full image stays on disk at
    ``path``; ``thumbnail`` describes the 320-px-wide preview returned as the image block. If the service cannot read
    the file (bridge on another machine) or it is not a supported PNG, ``thumbnail`` is None and ``warnings`` says why.
    """
    width = _int_in("width", width, MIN_SIZE, MAX_WIDTH)
    height = _int_in("height", height, MIN_SIZE, MAX_HEIGHT)
    if camera is not None and (not isinstance(camera, str) or not camera.strip()):
        raise _invalid("camera must be a non-empty view name.", "Use a view name from the Views menu, or omit it.")
    args: Dict[str, Any] = {"width": width, "height": height, "savePath": _shot_path()}
    if camera is not None:
        args["camera"] = camera.strip()
    data = _bridge(up, VIEW_SHOT_TOOL, args)
    try:
        path = str(data["path"])
        out: Dict[str, Any] = {
            "status": "ok", "action": "screenshot", "path": path, "width": int(data["width"]),
            "height": int(data["height"]), "bytes": int(data["bytes"]), "thumbnail": None,
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise E3DError("bridge_outdated", f"{VIEW_SHOT_TOOL} reply lacks path/width/height/bytes: {json.dumps(data)[:200]}",
                       hint=_OUTDATED_HINT, docs_anchor="bridge_outdated") from exc
    mb = _private_mb(data)
    if mb is not None:
        out["private_mb"] = mb
    if isinstance(data.get("renderer"), str):
        out["renderer"] = data["renderer"]
    vr = _view_restore(data)
    if vr is not None:
        out["view_restore"] = vr
    notes: List[str] = [restore_warning([path.replace("\\", "/").rsplit("/", 1)[-1]])] if _restore_failed(vr) else []
    if notes:
        out["warnings"] = notes
    png = _read_shot(path)
    if png is None:
        out.setdefault("warnings", []).append(f"thumbnail unavailable: {path} is not readable from the service host. "
                                              "The full image is on the Emulate3D machine at that path.")
        return out, None
    try:
        thumb, tw, th = make_thumbnail(png)
    except (ValueError, zlib.error, struct.error, IndexError) as exc:
        out.setdefault("warnings", []).append(f"thumbnail unavailable: {exc}")
        return out, None
    out["thumbnail"] = {"width": tw, "height": th, "bytes": len(thumb)}
    return out, thumb


def _vec(name: str, value: Any) -> str:
    """Normalise ``value`` ('(x,y,z)' string or three numbers) to the bridge's '(x,y,z)' string."""
    if isinstance(value, (list, tuple)):
        if len(value) == 3 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
            return "(" + ",".join(f"{float(v):g}" for v in value) + ")"
    elif isinstance(value, str) and value.strip():
        return value.strip()
    raise _invalid(f"{name} must be '(x,y,z)' in metres or a list of three numbers.", f"Example: {name}='(0,5,10)'.")


def view(up: Upstream, focus: Optional[str] = None, position: Any = None, target: Any = None) -> Dict[str, Any]:
    """Move the 3D camera via ``e3db_view``; return ``{status, action, camera}`` as read after the move.

    The bridge's ``redraw`` (``requested`` or ``failed: <why>``) is passed through when present.

    Give ``focus`` (a visual name) or ``position`` (optionally with ``target``); ``target`` alone re-aims the camera.
    """
    args: Dict[str, Any] = {}
    if focus is not None:
        if not isinstance(focus, str) or not focus.strip():
            raise _invalid("focus must be a non-empty visual name.", "Example: focus='Line3'.")
        args["focus"] = focus.strip()
    if position is not None:
        args["position"] = _vec("position", position)
    if target is not None:
        args["target"] = _vec("target", target)
    if not args:
        raise _invalid("view needs focus, or position (with target).",
                       "Example: focus='Line3' or position='(0,5,10)', target='(0,0,0)'.")
    data = _bridge(up, VIEW_TOOL, args)
    cam = data.get("camera")
    if not isinstance(cam, dict):
        raise E3DError("bridge_outdated", f"{VIEW_TOOL} returned no camera: {json.dumps(data)[:200]}",
                       hint=_OUTDATED_HINT, docs_anchor="bridge_outdated")
    out: Dict[str, Any] = {"status": "ok", "action": "view", "camera": cam}
    if data.get("redraw") is not None:
        out["redraw"] = data["redraw"]
    return out


# ---- named views and frame series ----

_SERIES_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}")
_FILE_UNSAFE = re.compile(r"[^A-Za-z0-9._ -]+")
MAX_VIEW_NAME = 64


def _check_series_name(series: Any) -> str:
    """A bare folder name (letters, digits, ``. _ - space``; no separator, drive colon or ``..``), else ``invalid_value``."""
    if (not isinstance(series, str) or not _SERIES_NAME.fullmatch(series) or ".." in series
            or series != series.rstrip(" .")):
        raise _invalid("series must be a bare name of letters, digits, '.', '_', '-' or space (max 64), no '..'.",
                       "Example: series='inspection-1'.")
    return series


def _check_view_name(name: Any) -> str:
    if (not isinstance(name, str) or not name.strip() or len(name) > MAX_VIEW_NAME or name != name.strip()
            or any(ord(c) < 32 for c in name)):
        raise _invalid(f"a view name must be 1..{MAX_VIEW_NAME} characters without control characters or "
                       "leading/trailing space.", "Example: name='overview'.")
    return name


def _check_views(views: Any) -> List[Dict[str, str]]:
    """Validate and normalise a list of ``{name, position, target}`` / ``{name, focus}``; positions become '(x,y,z)'."""
    if not isinstance(views, list) or not views:
        raise _invalid("views must be a non-empty list of {name, position, target} or {name, focus}.",
                       "Example: views=[{'name': 'overview', 'position': '(0,8,12)', 'target': '(0,0,0)'}].")
    if len(views) > MAX_SERIES_VIEWS:
        raise _invalid(f"a series takes at most {MAX_SERIES_VIEWS} views; got {len(views)}.")
    out: List[Dict[str, str]] = []
    seen = set()
    for i, v in enumerate(views):
        if not isinstance(v, dict):
            raise _invalid(f"views[{i}] must be an object.")
        unknown = sorted(set(v) - {"name", "position", "target", "focus"})
        if unknown:
            raise _invalid(f"views[{i}] has unknown field(s): {', '.join(map(str, unknown))}.",
                           "A view is {name, position, target} or {name, focus}.")
        name = _check_view_name(v.get("name"))
        if name.lower() in seen:
            raise _invalid(f"view name {name!r} appears twice.", "View names must be unique within a series.")
        seen.add(name.lower())
        if v.get("focus") is not None:
            if v.get("position") is not None or v.get("target") is not None:
                raise _invalid(f"view {name!r} gives focus and position/target; use one or the other.")
            if not isinstance(v["focus"], str) or not v["focus"].strip():
                raise _invalid(f"view {name!r}: focus must be a non-empty visual name.")
            out.append({"name": name, "focus": v["focus"].strip()})
        elif v.get("position") is not None and v.get("target") is not None:
            out.append({"name": name, "position": _vec("position", v["position"]), "target": _vec("target", v["target"])})
        else:
            raise _invalid(f"view {name!r} needs position and target, or focus.")
    return out


def _view_set_file(config: Config, view_set: Any, must_exist: bool) -> Path:
    if not isinstance(view_set, str) or not view_set.strip():
        raise _invalid("view_set must be the name of a file in the views folder.", "Example: view_set='inspection'.")
    name = view_set if view_set.lower().endswith(".json") else view_set + ".json"
    return datafiles.resolve(config, "views", name, must_exist=must_exist)


def _load_view_set(path: Path) -> List[Dict[str, Any]]:
    """Read ``{"views": [...]}`` from ``path`` (already resolved inside the data folder)."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _invalid(f"view set {path.name} cannot be read as JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("views"), list):
        raise _invalid(f"view set {path.name} must be an object {{\"views\": [...]}}.")
    return doc["views"]


def _camera_of(data: Dict[str, Any], tool: str) -> Dict[str, str]:
    cam = data.get("camera")
    if (not isinstance(cam, dict) or not isinstance(cam.get("position"), str) or not isinstance(cam.get("target"), str)
            or not cam["position"].strip() or not cam["target"].strip()):
        raise E3DError("bridge_outdated", f"{tool} returned no camera position/target: {json.dumps(data)[:200]}",
                       hint=_OUTDATED_HINT, docs_anchor="bridge_outdated")
    return {"position": cam["position"].strip(), "target": cam["target"].strip()}


def view_save(up: Upstream, config: Config, view_set: Any, name: Any) -> Dict[str, Any]:
    """Store the current camera as ``name`` in ``views/<view_set>.json`` (added, or replaced when it exists).

    Reads the camera from ``e3db_status``; it never moves the camera and never touches the model. The file is
    created when missing. Returns ``{status, action, view_set, name, replaced, count, camera, path}``.
    """
    name = _check_view_name(name)
    path = _view_set_file(config, view_set, must_exist=False)
    views = _load_view_set(path) if path.is_file() else []
    cam = _camera_of(_bridge(up, STATUS_TOOL, {}), STATUS_TOOL)
    entry = {"name": name, "position": cam["position"], "target": cam["target"]}
    idx = next((i for i, v in enumerate(views) if isinstance(v, dict) and v.get("name") == name), None)
    if idx is None:
        views.append(entry)
    else:
        views[idx] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"views": views}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return {"status": "ok", "action": "view_save", "view_set": path.stem, "name": name, "replaced": idx is not None,
            "count": len(views), "camera": cam, "path": str(path)}


def _restore_camera(up: Upstream, cam: Optional[Dict[str, str]], warnings: List[str]) -> bool:
    if cam is None:
        return False
    try:
        _bridge(up, VIEW_TOOL, {"position": cam["position"], "target": cam["target"]})
        return True
    except E3DError as exc:
        warnings.append(f"camera not restored: {exc.message}")
        return False


def _write_sheet(frames: List[Dict[str, Any]], warnings: List[str]) -> Tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    """Tile the frames' thumbnails into ``sheet.png`` beside them; ``(info, png)`` or ``(None, None)`` plus a warning."""
    pngs: List[bytes] = []
    first_dir: Optional[Path] = None
    unreadable: List[str] = []
    for f in frames:
        vis = _visible_path(f["path"])
        try:
            data = vis.read_bytes() if vis is not None else None
        except OSError:
            data = None
        if data is None:
            unreadable.append(f["name"])
            continue
        try:
            _downscale(data, THUMB_WIDTH)  # validates the frame before it is kept
        except (ValueError, zlib.error, struct.error, IndexError) as exc:
            warnings.append(f"frame {f['name']!r} skipped in the contact sheet: {exc}")
            continue
        pngs.append(data)
        first_dir = first_dir or vis.parent
    if unreadable:
        warnings.append("contact sheet: " + ", ".join(unreadable) + " not readable from the service host "
                        "(the bridge is on another machine); the frames are on the Emulate3D machine at the listed paths.")
    if not pngs or first_dir is None:
        warnings.append("no contact sheet: no frame could be read.")
        return None, None
    try:
        sheet, w, h = make_contact_sheet(pngs)
        (first_dir / SHEET_NAME).write_bytes(sheet)
    except (ValueError, zlib.error, struct.error, IndexError, OSError) as exc:
        warnings.append(f"no contact sheet: {exc}")
        return None, None
    return {"path": str(first_dir / SHEET_NAME), "width": w, "height": h, "bytes": len(sheet), "frames": len(pngs),
            "columns": min(SHEET_COLUMNS, len(pngs))}, sheet


def run_series(up: Upstream, config: Config, series_name: Any, views: Any = None, view_set: Any = None,
           width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
           max_mb: Any = None, max_s: Any = None) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """One shot per view, in order; returns ``(result, contact_sheet_png_or_None)``.

    Give exactly one of ``views`` (inline ``{name, position, target}`` / ``{name, focus}``) or ``view_set`` (a file in
    ``views/``). Each view moves the camera (``e3db_view``) and takes a shot (``e3db_view_shot``) saved as
    ``e3d-mcp\\shots\\<series>\\<NN>-<view name>.png`` (NN counts from 01). When a frame's ``private_mb`` is above
    ``max_mb`` the series stops before the next frame (``stopped: "memory"``); a bridge error after the first frame stops
    it with ``stopped: "error"``. When ``max_s`` (positive wall seconds) is exceeded after a frame the series stops before the
    next frame with ``stopped: "time"``. The camera is put back where ``e3db_status`` said it was. The result is
    ``{status, action, series, frames: [{name, path, private_mb, view_restore?}], planned, elapsed_s, memory: {first, last, peak}, stopped, sheet,
    camera_restored, view_restore}`` plus ``warnings``. Every frame is taken with ``restore=size`` and ``preSize`` = frame 1's ``pre_size``; after the
    batch (also on stop or error) one ``e3db_view_restore(preSize)`` runs and its reply is the top-level ``view_restore`` (not ok is a warning). Everything is validated before the first bridge call.
    """
    name = _check_series_name(series_name)
    width = _int_in("width", width, MIN_SIZE, MAX_WIDTH)
    height = _int_in("height", height, MIN_SIZE, MAX_HEIGHT)
    if max_mb is not None and (isinstance(max_mb, bool) or not isinstance(max_mb, (int, float)) or not max_mb > 0):
        raise _invalid("max_mb must be a positive number of megabytes.", "Example: max_mb=6000.")
    if max_s is not None and (isinstance(max_s, bool) or not isinstance(max_s, (int, float)) or not max_s > 0
                              or max_s == float("inf")):
        raise _invalid("max_s must be a positive number of wall seconds.", "Example: max_s=600.")
    if (views is None) == (view_set is None):
        raise _invalid("series needs exactly one of views or view_set.",
                       "Example: view_set='inspection' or views=[{'name': 'overview', 'focus': 'Line3'}].")
    if view_set is not None:
        views = _load_view_set(_view_set_file(config, view_set, must_exist=True))
    plan = _check_views(views)

    warnings: List[str] = []
    t0 = time.monotonic()
    start = _camera_of(_bridge(up, STATUS_TOOL, {}), STATUS_TOOL)
    frames: List[Dict[str, Any]] = []
    stopped: Optional[str] = None
    error: Optional[Dict[str, Any]] = None
    batch = ViewBatch()
    try:
        for i, v in enumerate(plan, start=1):
            try:
                move = {"focus": v["focus"]} if "focus" in v else {"position": v["position"], "target": v["target"]}
                _bridge(up, VIEW_TOOL, move)
                safe = _FILE_UNSAFE.sub("_", v["name"]).strip(" .") or "view"
                data = _bridge(up, VIEW_SHOT_TOOL, batch.shot_args({
                    "width": width, "height": height, "savePath": f"{SHOT_DIR}\\{name}\\{i:02d}-{safe}.png"}))
                if not isinstance(data.get("path"), str):
                    raise E3DError("bridge_outdated", f"{VIEW_SHOT_TOOL} reply lacks path: {json.dumps(data)[:200]}",
                                   hint=_OUTDATED_HINT, docs_anchor="bridge_outdated")
            except E3DError as exc:
                if not frames:
                    raise
                stopped, error = "error", exc.to_dict()
                break
            frames.append({"name": v["name"], "path": data["path"], "private_mb": _private_mb(data)})
            vr = _view_restore(data)
            if vr is not None:
                frames[-1]["view_restore"] = vr
            batch.note(vr)
            mb = frames[-1]["private_mb"]
            if max_mb is not None and mb is not None and mb > max_mb and i < len(plan):
                stopped = "memory"
                break
            if max_s is not None and i < len(plan) and time.monotonic() - t0 > max_s:
                stopped = "time"
                break
    finally:
        final = batch.finish(up)
        restored = _restore_camera(up, start, warnings)
    seen = [f["private_mb"] for f in frames if f["private_mb"] is not None]
    out: Dict[str, Any] = {
        "status": "ok", "action": "series", "series": name, "frames": frames, "planned": len(plan),
        "elapsed_s": round(time.monotonic() - t0, 3),
        "memory": {"first": seen[0] if seen else None, "last": seen[-1] if seen else None,
                   "peak": max(seen) if seen else None},
        "stopped": stopped, "sheet": None, "camera_restored": restored,
    }
    if error is not None:
        out["error"] = error
    if final is not None:
        out["view_restore"] = final
        if _restore_failed(final):
            warnings.append(batch_restore_warning(final))
    if max_mb is not None and not seen:
        warnings.append("max_mb was not enforced: the bridge reported no private_mb.")
    bad = [f["name"] for f in frames if _restore_failed(f.get("view_restore"))]
    if bad:
        warnings.append(restore_warning(bad))
    sheet_info, sheet = _write_sheet(frames, warnings)
    out["sheet"] = sheet_info
    if warnings:
        out["warnings"] = warnings
    return out, sheet


def record_status(up: Upstream) -> Dict[str, Any]:
    """Read whether a recording is running via ``e3db_record_status``; it changes nothing.

    Returns ``{status, action, recording, name, path, model_t_start, model_t, bytes}``; ``name``, ``path`` and
    ``model_t_start`` are None when nothing is recording, ``bytes`` is the current file length. A reply without a
    boolean ``recording`` raises ``bridge_outdated``.
    """
    data = _bridge(up, RECORD_STATUS_TOOL, {})
    if not isinstance(data.get("recording"), bool):
        raise E3DError("bridge_outdated", f"{RECORD_STATUS_TOOL} reply lacks 'recording': {json.dumps(data)[:200]}",
                       hint=_OUTDATED_HINT, docs_anchor="bridge_outdated")
    return {"status": "ok", "action": "status", **{k: data.get(k) for k in (
        "recording", "name", "path", "model_t_start", "model_t", "bytes")}}


def log(up: Upstream, lines: int = DEFAULT_LOG_LINES, filter: Optional[str] = None) -> Dict[str, Any]:  # noqa: A002
    """Tail the Emulate3D log via ``e3db_log_tail``: ``{status, action, lines, count, truncated}``.

    ``lines`` is capped at :data:`MAX_LOG_LINES` and the text at :data:`MAX_LOG_CHARS` (oldest lines dropped first);
    ``truncated`` is true whenever matching lines were left out for any reason. ``filter`` is a regex applied by the bridge.
    """
    lines = _int_in("lines", lines, 1, 1_000_000)
    if filter is not None and (not isinstance(filter, str) or not filter):
        raise _invalid("filter must be a non-empty regex string.", "Omit filter for no filtering.")
    asked = min(lines, MAX_LOG_LINES)
    args: Dict[str, Any] = {"lines": asked}
    if filter is not None:
        args["filter"] = filter
    data = _bridge(up, LOG_TOOL, args)
    raw = data.get("lines")
    if not isinstance(raw, list):
        raise E3DError("bridge_outdated", f"{LOG_TOOL} returned no lines list: {json.dumps(data)[:200]}",
                       hint=_OUTDATED_HINT, docs_anchor="bridge_outdated")
    kept = [str(x) for x in raw][-asked:]
    truncated = bool(data.get("truncated")) or len(raw) > len(kept)
    total = sum(len(x) + 1 for x in kept)
    while kept and total > MAX_LOG_CHARS:
        total -= len(kept[0]) + 1
        kept.pop(0)
        truncated = True
    return {"status": "ok", "action": "log", "lines": kept, "count": len(kept), "truncated": truncated}


def run_observe(
    up: Upstream,
    action: str,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    camera: Optional[str] = None,
    focus: Optional[str] = None,
    position: Any = None,
    target: Any = None,
    lines: int = DEFAULT_LOG_LINES,
    filter: Optional[str] = None,  # noqa: A002 - public tool argument name
    views: Any = None,
    view_set: Optional[str] = None,
    series: Optional[str] = None,
    max_mb: Any = None,
    name: Optional[str] = None,
    config: Optional[Config] = None,
    max_s: Any = None,
) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """Dispatch one ``e3d_observe`` call; returns ``(result, image_png_or_None)``. Raises :class:`E3DError`.

    The image is the screenshot thumbnail, or the contact sheet for ``series``. ``config`` (default: from the
    environment) locates the data folder for ``series`` and ``view_save``.
    """
    if action == "screenshot":
        return screenshot(up, width, height, camera)
    if action == "view":
        return view(up, focus, position, target), None
    if action == "log":
        return log(up, lines, filter), None
    if action == "series":
        return run_series(up, config or Config.from_env(), series, views, view_set, width, height, max_mb, max_s)
    if action == "view_save":
        return view_save(up, config or Config.from_env(), view_set, name), None
    raise _invalid(f"action {action!r} is not one of {', '.join(ACTIONS)}.", "Use one of the listed actions.")
