"""``e3d_record``: record the run to a raw3d file, and film a camera path through the model.

Actions:

* ``start(name)`` - ``e3db_record_start`` calls ``App.StartVideoRecording`` on the UI thread into
  ``Documents\\e3d-mcp\\recordings\\<name>.raw3d``. ``name`` is a bare name (letters, digits, ``. _ -``, at most 64); the
  bridge never overwrites an existing file and refuses a second start while one recording runs.
* ``stop`` - ``e3db_record_stop`` calls ``App.StopVideoRecording`` and reads the file back. The result carries the
  path, bytes, the model times and the zip entry count. An empty file, or one that is not a zip archive (a raw3d is
  one), is ``unverified`` with ``problems``.
* ``status`` - read-only: is a recording running (:func:`service.observe.record_status`).
* ``path(keyframes, fps, series, width, height, interpolation)`` - films a camera path. ``keyframes`` is a list of
  ``{t, position, target}`` (``t`` in model seconds from the path start, strictly increasing). The camera is
  interpolated (``linear`` or ``catmull_rom``) and the model advances ``1/fps`` s before every frame: per frame
  ``e3db_run_for``, ``e3db_view``, ``e3db_view_shot``. Frame ``k`` (1 to N, N = ``floor((t_last - t_first) * fps)``)
  shows the model ``k/fps`` s after the start with the camera at ``t_first + k/fps``. ``1/fps`` must be a multiple of
  1/32 s (the model stalls on any other step) and at most 600 frames are taken. A contact sheet of at most
  :data:`SHEET_MAX_FRAMES` evenly spaced frames is returned and the camera is put back where it started.

* ``connector`` - read-only: is the Omniverse connector (``Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse``)
  installed, and which version (``e3db_connector``).
* ``connector_install(confirm=false)`` - idempotent. An installed connector answers ``already_installed`` and makes no
  install call. Without ``confirm=true`` it only returns the plan. With it the bridge checks ``CanInstall`` and installs the
  newest feed version; a feed that needs the store sign-in is ``capability_missing`` (nothing is typed or installed).
* ``usd_export(raw, usd?, timeout_s=300, duration_s?)`` - ``e3db_export_usd`` turns a raw3d recording into USD with the connector (the GUI
  is busy while it runs). Both paths must be inside ``Documents\\e3d-mcp\\recordings``; ``raw`` may also be the bare name ``start`` returned
  (``line-run-40s``, optional ``.raw3d``). ``usd`` defaults to ``<stem>\\<stem>.usd`` (own ``Materials\\`` folder) and is never
  overwritten. Read-back: the ``.usd`` byte size, the count of ``tN.*`` textures unzipped into ``Materials\\`` beside it and,
  if ``pxr`` (extra ``omniverse``) imports, the prim count and ``time_codes`` ``[start, end]`` (else ``null`` and a warning).
  The range is derived from xform samples only (``time_codes_source`` ``xform``; visibility is ignored) and authored and
  saved (``time_codes_authored``) when ``start == end`` or the end lies beyond the last xform sample; ``duration_s`` clamps
  the end to ``start + duration_s * tcps`` and the reply's ``duration_s`` is the range in seconds.

``path`` runs the model, which is why it lives here and not in the read-only ``e3d_observe``. Every argument is
validated before the first bridge call, so a refusal writes nothing, and each call writes one audit line.
"""
from __future__ import annotations

import importlib
import math
import ntpath
import re
import time
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from service import core, guard, observe, replay
from service.audit import AuditLog
from service.errors import E3DError
from service.upstream import Upstream

RECORD_ACTIONS: Tuple[str, ...] = ("start", "stop", "status", "path", "connector", "connector_install", "usd_export")
START_TOOL = "e3db_record_start"
STOP_TOOL = "e3db_record_stop"
CONNECTOR_TOOL = "e3db_connector"
INSTALL_TOOL = "e3db_connector_install"
EXPORT_TOOL = "e3db_export_usd"
CONNECTOR_PACKAGE = "Emulate3D.NvidiaOmniverse"
#: Default and largest ``timeout_s`` of ``usd_export`` (the export blocks the GUI; 17 MB raw3d took under a minute).
EXPORT_TIMEOUT_S = 300.0
MAX_EXPORT_TIMEOUT_S = 3600.0
#: After an install the connector is polled this long (every ``INSTALL_POLL_S``) before the result is ``unverified``.
INSTALL_WAIT_S = 60.0
INSTALL_POLL_S = 2.0
RAW_SUFFIX = ".raw3d"
USD_SUFFIX = ".usd"
RECORDINGS_PARTS: Tuple[str, str] = ("e3d-mcp", "recordings")
INTERPOLATIONS: Tuple[str, ...] = ("linear", "catmull_rom")
TICK_S = 1.0 / 32.0
MAX_FRAMES = 600
MIN_KEYFRAMES = 2
MAX_KEYFRAMES = 1000
#: A contact sheet tiles at most this many frames (evenly spaced); more would be a huge image.
SHEET_MAX_FRAMES = 12
#: Wall-clock budget of one ``path`` call; the path stops cleanly (``stopped: "timeout"``) when it is used up.
PATH_WALL_S = 1800.0
RECORD_SUFFIX = ".raw3d"
_RECORD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_VEC_TEXT = re.compile(r"^\(?\s*([^,()]+),([^,()]+),([^,()]+?)\s*\)?$")
#: Argument names that belong to each action; any other given argument is refused.
ACTION_ARGS: Dict[str, frozenset] = {
    "start": frozenset({"name"}),
    "stop": frozenset(),
    "status": frozenset(),
    "path": frozenset({"keyframes", "fps", "series", "width", "height", "interpolation"}),
    "connector": frozenset(),
    "connector_install": frozenset({"confirm"}),
    "usd_export": frozenset({"raw", "usd", "timeout_s", "duration_s"}),
}
Vec = Tuple[float, float, float]


RECORD_INVALID_HINT = ("pass a bare name (letters, digits, '.', '_', '-'; no path, no '..') that is not an existing "
                       "recording, and do not start while another recording is running.")


def _invalid(message: str, hint: str = "") -> E3DError:
    return E3DError("invalid_value", f"{message} {guard.NOTHING_WRITTEN}", hint=hint, docs_anchor="invalid_value")


def _outdated(tool: str, what: str = "") -> E3DError:
    return E3DError("bridge_outdated", f"{tool} returned an unexpected reply. {what}".strip(),
                    hint=core._HINTS["bridge_outdated"], docs_anchor="bridge_outdated")


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# ---- names ----

def check_record_name(name: Any) -> str:
    """Return the bare recording name (an optional ``.raw3d`` suffix removed), or raise ``invalid_value``.

    A bare name is 1 to 64 characters of letters, digits, ``.``, ``_`` and ``-``, starting with a letter or digit,
    with no ``..`` and no trailing ``.``. Separators, drive colons, spaces and everything else are refused.
    """
    if isinstance(name, str) and name.lower().endswith(RECORD_SUFFIX):
        name = name[:-len(RECORD_SUFFIX)]
    if (not isinstance(name, str) or not _RECORD_NAME.fullmatch(name) or ".." in name or name.endswith(".")):
        raise _invalid("name must be a bare name of letters, digits, '.', '_' or '-' (max 64), no path separator or '..'.",
                       "Example: name='take-1'. The file is Documents\\e3d-mcp\\recordings\\take-1.raw3d.")
    return name


# ---- camera path ----

def _parse_vec(value: Any, what: str) -> Vec:
    """Three finite numbers from a list or an ``'(x,y,z)'`` string, else ``invalid_value``."""
    nums: Optional[List[Any]] = None
    if isinstance(value, (list, tuple)) and len(value) == 3:
        nums = list(value)
    elif isinstance(value, str):
        m = _VEC_TEXT.match(value.strip())
        if m:
            try:
                nums = [float(g) for g in m.groups()]
            except ValueError:
                nums = None
    if nums is None or not all(_is_num(n) for n in nums):
        raise _invalid(f"{what} must be three finite numbers in metres, a list or '(x,y,z)'.",
                       "Example: position=[0, 5, 10] or position='(0,5,10)'.")
    return (float(nums[0]), float(nums[1]), float(nums[2]))


def check_keyframes(keyframes: Any) -> List[Tuple[float, Vec, Vec]]:
    """Validate ``[{t, position, target}, ...]`` and return ``[(t, position, target), ...]``.

    At least two keyframes (at most :data:`MAX_KEYFRAMES`), only the keys ``t``, ``position`` and ``target``, ``t`` a finite
    number of model seconds, strictly increasing. Raises ``invalid_value`` naming the first problem.
    """
    if not isinstance(keyframes, list) or len(keyframes) < MIN_KEYFRAMES:
        raise _invalid(f"keyframes must be a list of at least {MIN_KEYFRAMES} {{t, position, target}} objects.",
                       "Example: keyframes=[{'t': 0, 'position': [0,5,10], 'target': [0,0,0]}, "
                       "{'t': 4, 'position': [10,5,0], 'target': [0,0,0]}].")
    if len(keyframes) > MAX_KEYFRAMES:
        raise _invalid(f"at most {MAX_KEYFRAMES} keyframes; got {len(keyframes)}.")
    out: List[Tuple[float, Vec, Vec]] = []
    for i, k in enumerate(keyframes):
        if not isinstance(k, dict):
            raise _invalid(f"keyframes[{i}] must be an object {{t, position, target}}.")
        extra = sorted(set(k) - {"t", "position", "target"})
        if extra:
            raise _invalid(f"keyframes[{i}] has unknown field(s): {', '.join(map(str, extra))}.",
                           "A keyframe is {t, position, target}.")
        if not _is_num(k.get("t")):
            raise _invalid(f"keyframes[{i}].t must be a finite number of model seconds.")
        t = float(k["t"])
        if out and not t > out[-1][0]:
            raise _invalid(f"keyframes[{i}].t = {t:g} is not after the previous keyframe ({out[-1][0]:g}); "
                           "t must be strictly increasing.")
        out.append((t, _parse_vec(k.get("position"), f"keyframes[{i}].position"),
                    _parse_vec(k.get("target"), f"keyframes[{i}].target")))
    return out


def check_fps(fps: Any) -> float:
    """Return the step ``1/fps`` in seconds, or raise ``invalid_value`` when it is not a multiple of 1/32 s.

    The model advances in 1/32 s ticks and ``e3db_run_for`` stalls on a step that is not a whole number of ticks, so
    ``32 / fps`` must be a whole number of at least 1 (fps 32, 16, 8, 4, 2 or 1; 6.4 is fine too).
    """
    if not _is_num(fps) or fps <= 0:
        raise _invalid("fps must be a positive number.", "Example: fps=8.")
    ticks = 32.0 / fps
    if round(ticks) < 1 or abs(ticks - round(ticks)) > 1e-6:
        raise _invalid(
            f"1/fps = {1.0 / fps:.6g} s is not a multiple of 1/32 s (0.03125 s).",
            "The model advances in 1/32 s ticks and e3db_run_for stalls on any other step. "
            "fps must divide 32 into a whole number: 32, 16, 8, 4, 2 or 1.")
    return round(ticks) * TICK_S


def frame_count(keys: Sequence[Tuple[float, Vec, Vec]], fps: float) -> int:
    """Frames taken: ``floor((t_last - t_first) * fps)``. Raises ``invalid_value`` for none, or more than 600."""
    n = int(math.floor((keys[-1][0] - keys[0][0]) * fps + 1e-9))
    if n < 1:
        raise _invalid(f"the path lasts {keys[-1][0] - keys[0][0]:g} s, shorter than one frame at fps {fps:g}.",
                       "Lengthen the path or raise fps.")
    if n > MAX_FRAMES:
        raise _invalid(f"the path needs {n} frames; at most {MAX_FRAMES} are allowed.",
                       "Shorten the path or lower fps (or film it in parts).")
    return n


def _lerp(a: Vec, b: Vec, s: float) -> Vec:
    return (a[0] + (b[0] - a[0]) * s, a[1] + (b[1] - a[1]) * s, a[2] + (b[2] - a[2]) * s)


def interpolate(ts: Sequence[float], points: Sequence[Vec], t: float, mode: str = "linear") -> Vec:
    """Position of the path through ``points`` (at times ``ts``, strictly increasing) at time ``t``.

    ``linear`` joins the points with straight lines. ``catmull_rom`` is a cubic Hermite spline through every point whose
    tangent at an inner point is the slope between its neighbours (``(p[i+1] - p[i-1]) / (t[i+1] - t[i-1])``) and at the
    ends the slope of the first or last segment, so it is smooth and passes through each keyframe. ``t`` outside the
    keyframes is clamped to the first or last point. Raises ``ValueError`` for an unknown ``mode``.
    """
    if mode not in INTERPOLATIONS:
        raise ValueError(f"unknown interpolation {mode!r}")
    if t <= ts[0]:
        return points[0]
    if t >= ts[-1]:
        return points[-1]
    i = max(j for j in range(len(ts) - 1) if ts[j] <= t)
    h = ts[i + 1] - ts[i]
    s = (t - ts[i]) / h
    if mode == "linear":
        return _lerp(points[i], points[i + 1], s)

    def tangent(j: int) -> Vec:
        lo, hi = max(j - 1, 0), min(j + 1, len(ts) - 1)
        dt = ts[hi] - ts[lo]
        return tuple((points[hi][c] - points[lo][c]) / dt for c in range(3))  # type: ignore[return-value]

    m0, m1 = tangent(i), tangent(i + 1)
    h00, h10 = 2 * s ** 3 - 3 * s ** 2 + 1, s ** 3 - 2 * s ** 2 + s
    h01, h11 = -2 * s ** 3 + 3 * s ** 2, s ** 3 - s ** 2
    return tuple(h00 * points[i][c] + h10 * h * m0[c] + h01 * points[i + 1][c] + h11 * h * m1[c]  # type: ignore[return-value]
                 for c in range(3))


def _vec_text(v: Vec) -> str:
    return "(" + ",".join(f"{c:.4f}".rstrip("0").rstrip(".") or "0" for c in v) + ")"


# ---- actions ----

def start(up: Upstream, name: Any) -> Dict[str, Any]:
    """Start a recording named ``name`` (``e3db_record_start``); returns ``{status, action, name, path, recording, model_t}``.

    ``invalid_value`` for a name that is not bare, an existing file (never overwritten) or a recording already running.
    """
    bare = check_record_name(name)
    data = observe._bridge(up, START_TOOL, {"name": bare})
    if data.get("recording") is not True or not isinstance(data.get("path"), str):
        raise _outdated(START_TOOL, f"No recording flag or path: {str(data)[:200]}")
    return {"status": "ok", "action": "start", "name": data.get("name", bare), "path": data["path"],
            "recording": True, "model_t": data.get("model_t")}


def stop(up: Upstream) -> Dict[str, Any]:
    """Stop the recording (``e3db_record_stop``) and read the file back.

    Returns ``{status, action, name, path, bytes, duration_s, entries, is_zip, model_t [start, end]}``. ``status`` is
    ``unverified`` (with ``problems``) when the file is empty, is not a zip archive or has no entries; ``ok`` otherwise.
    ``duration_s`` is the model time that passed while recording.
    """
    data = observe._bridge(up, STOP_TOOL, {})
    path, nbytes, entries, is_zip = data.get("path"), data.get("bytes"), data.get("entries"), data.get("is_zip")
    t0, t1 = core._num(data.get("model_t_start")), core._num(data.get("model_t_end"))
    if (not isinstance(path, str) or not _is_num(nbytes) or not isinstance(is_zip, bool) or not _is_num(entries)
            or t0 is None or t1 is None):
        raise _outdated(STOP_TOOL, f"It lacks path, bytes, is_zip, entries or the model times: {str(data)[:200]}")
    problems: List[str] = []
    if nbytes <= 0:
        problems.append("the recording file is empty (0 bytes)")
    elif not is_zip:
        problems.append("the recording file is not a zip archive (a raw3d is one)")
    elif entries <= 0:
        problems.append("the recording zip has no entries")
    out: Dict[str, Any] = {
        "status": "unverified" if problems else "ok", "action": "stop", "name": data.get("name"), "path": path,
        "bytes": int(nbytes), "duration_s": round(t1 - t0, 6), "entries": int(entries), "is_zip": is_zip,
        "model_t": [t0, t1],
    }
    if problems:
        out["problems"] = problems
    return out


def status(up: Upstream) -> Dict[str, Any]:
    """Read-only: ``{status, action, recording, name, path, model_t_start, model_t, bytes}`` (see :func:`observe.record_status`)."""
    return observe.record_status(up)


# ---- Omniverse connector and USD export ----

def check_recording_path(value: Any, suffix: str, what: str) -> str:
    """Return ``value`` with backslashes (forward slashes converted), or raise ``invalid_value``.

    The path must be a Windows path (drive or UNC) ending in ``suffix`` (``.raw3d`` or ``.usd``), with no ``..`` and
    sitting under a ``e3d-mcp\\recordings`` folder (the bridge confirms against the real Documents folder). Names only,
    so the service never touches the file system for this check.
    """
    hint = ("Use the path that e3d_record stop returned (Documents\\e3d-mcp\\recordings\\<name>.raw3d); "
            "the export writes only there.")
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{what} must be a path inside Documents\\e3d-mcp\\recordings.", hint)
    text = value.strip().replace("/", "\\")
    if any(p == ".." for p in text.split("\\")):
        raise _invalid(f"{what} must not contain '..'.", hint)
    norm = ntpath.normpath(text)
    drive, rest = ntpath.splitdrive(norm)
    parts = [p.lower() for p in rest.split("\\") if p]
    want = list(RECORDINGS_PARTS)
    inside = any(parts[i:i + 2] == want for i in range(len(parts) - 2)) and bool(drive) and rest.startswith("\\")
    if not inside:
        raise _invalid(f"{what} must be inside the e3d-mcp\\recordings folder of the Documents folder, got {value!r}.", hint)
    if not norm.lower().endswith(suffix):
        raise _invalid(f"{what} must end in {suffix}.", hint)
    return norm


def check_export_timeout(timeout_s: Any) -> float:
    """Return ``timeout_s`` as a float in ``(0, MAX_EXPORT_TIMEOUT_S]``, or raise ``invalid_value``."""
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 0 < timeout_s <= MAX_EXPORT_TIMEOUT_S:
        raise _invalid(f"timeout_s must be a number in (0, {MAX_EXPORT_TIMEOUT_S:g}].", "Default is 300.")
    return float(timeout_s)


def _open_stage(usd_path: str) -> Tuple[Any, Optional[str]]:
    """Return ``(stage, warning)``; the stage is None with a warning when ``pxr`` is missing or the file cannot be opened.

    The bare ``pxr`` package does not load its submodules, so ``pxr.Usd`` is imported by name. Never raises.
    """
    try:
        usd_mod = importlib.import_module("pxr.Usd")
    except ImportError:
        return None, ("prim_count is null: pxr (usd-core) is not installed in the service environment; "
                      "install it with the extra: pip install 'e3d-mcp[omniverse]'.")
    try:
        stage = usd_mod.Stage.Open(usd_path)
        if stage is None:
            raise ValueError("Usd.Stage.Open returned no stage")
        return stage, None
    except Exception as exc:  # noqa: BLE001 - any pxr failure is a null count, never a failed export
        return None, f"prim_count is null: pxr could not open {usd_path} ({type(exc).__name__}: {str(exc)[:120]})."


def count_prims(usd_path: str) -> Tuple[Optional[int], Optional[str]]:
    """Return ``(prim_count, warning)`` of a USD file; the count is None with a warning when it cannot be read.

    ``pxr`` (the ``usd-core`` wheel, extra ``omniverse``) is imported on use (``pxr.Usd`` by name); without it, or when
    the file is not readable from the service host, the count is None and the warning says why. Never raises.
    """
    stage, warn = _open_stage(usd_path)
    if stage is None:
        return None, warn
    try:
        return sum(1 for _ in stage.Traverse()), None
    except Exception as exc:  # noqa: BLE001
        return None, f"prim_count is null: pxr could not read {usd_path} ({type(exc).__name__}: {str(exc)[:120]})."


def check_duration(duration_s: Any) -> Optional[float]:
    """Return ``duration_s`` as a positive float (None stays None), or raise ``invalid_value``."""
    if duration_s is None:
        return None
    if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)) or not math.isfinite(duration_s) \
            or duration_s <= 0:
        raise _invalid("duration_s must be a number greater than 0 (model seconds).",
                       "It caps the authored end time code at start + duration_s * timeCodesPerSecond.")
    return float(duration_s)


def _is_xform_attr(name: str) -> bool:
    """True for ``xformOp:*`` and transform attributes (``transform``, ``*:transform``); visibility is not one."""
    return name.startswith("xformOp:") or name == "transform" or name.endswith(":transform")


def _xform_samples(stage: Any) -> List[float]:
    """Return the sorted time of every sample on an ``xformOp:*`` / transform attribute of the stage's prims."""
    times: set = set()
    for prim in stage.Traverse():
        for attr in prim.GetAttributes():
            if _is_xform_attr(str(attr.GetName())):
                times.update(float(t) for t in attr.GetTimeSamples())
    return sorted(times)


class TimeCodes(NamedTuple):
    """Result of :func:`author_time_codes`: ``time_codes`` ``[start, end]``, ``authored``, ``warning``, ``duration_s``,
    ``source`` (``xform`` when the range comes from xform samples, else None), ``frames_per_second`` (the stage's
    ``framesPerSecond`` after the call, None when the file could not be read)."""

    time_codes: Optional[List[float]]
    authored: bool
    warning: Optional[str]
    duration_s: Optional[float] = None
    source: Optional[str] = None
    frames_per_second: Optional[float] = None


def _duration(start: float, end: float, tcps: float) -> Optional[float]:
    """Seconds spanned by ``[start, end]`` at ``tcps`` time codes per second (None when ``tcps`` is not positive)."""
    return round((end - start) / tcps, 6) if tcps > 0 else None


def author_time_codes(usd_path: str, duration_s: Optional[float] = None) -> TimeCodes:
    """Give the stage a time range from its xform samples; returns ``TimeCodes(time_codes, authored, warning, duration_s, source)``.

    The range comes from the time samples of ``xformOp:*`` and transform attributes only (visibility and other samples are
    ignored): ``start`` is the smallest and ``end`` the largest such sample. With ``duration_s`` the end is clamped to
    ``start + duration_s * timeCodesPerSecond``. The range is authored and the layer saved (``authored`` True) when the
    file has ``startTimeCode == endTimeCode``, or its end lies beyond the xform maximum (or beyond the clamped end);
    otherwise it is left alone, as is a stage without xform samples (``source`` None). ``time_codes`` is ``[start, end]``
    as the file has it afterwards and ``duration_s`` that range in seconds; ``time_codes`` is None without ``pxr`` or when
    the file cannot be read, and the warning says why a read or the save failed. Never raises.
    """
    stage, _ = _open_stage(usd_path)
    if stage is None:
        return TimeCodes(None, False, None)
    try:
        start, end = float(stage.GetStartTimeCode()), float(stage.GetEndTimeCode())
        tcps = float(stage.GetTimeCodesPerSecond())
        fps = float(stage.GetFramesPerSecond())
        samples = _xform_samples(stage)
    except Exception as exc:  # noqa: BLE001
        return TimeCodes(None, False, f"time_codes is null: pxr could not read the time range ({type(exc).__name__}: {str(exc)[:120]}).")
    if not samples:
        return TimeCodes([start, end], False, None, _duration(start, end, tcps), None, fps)
    lo, hi = samples[0], samples[-1]
    if duration_s is not None:
        hi = min(hi, lo + duration_s * tcps)
    fix_fps = fps != tcps
    if not (start == end or end > samples[-1] or end > hi or fix_fps):
        return TimeCodes([start, end], False, None, _duration(start, end, tcps), "xform", fps)
    keep = (start, end)
    if start == end or end > samples[-1] or end > hi:
        keep = (lo, hi)
    lo, hi = keep
    try:
        stage.SetStartTimeCode(lo)
        stage.SetEndTimeCode(hi)
        if fix_fps:
            stage.SetFramesPerSecond(tcps)
        stage.GetRootLayer().Save()
    except Exception as exc:  # noqa: BLE001
        return TimeCodes([start, end], False, (
            f"time_codes_authored is false: the time range {lo:g}..{hi:g} could not be saved to "
            f"{usd_path} ({type(exc).__name__}: {str(exc)[:120]})."), _duration(start, end, tcps), "xform", fps)
    return TimeCodes([lo, hi], True, None, _duration(lo, hi, tcps), "xform", tcps if fix_fps else fps)


def connector(up: Upstream) -> Dict[str, Any]:
    """Read-only: ``{status, action, installed, version, type}`` from ``e3db_connector``.

    ``installed`` is whether ``Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse`` resolves; ``version`` is
    that assembly's version (None when it does not resolve). A reply without a boolean ``installed`` is ``bridge_outdated``.
    """
    data = observe._bridge(up, CONNECTOR_TOOL, {})
    if not isinstance(data.get("installed"), bool):
        raise _outdated(CONNECTOR_TOOL, f"It lacks 'installed': {str(data)[:200]}")
    return {"status": "ok", "action": "connector", "installed": data["installed"], "version": data.get("version"),
            "type": data.get("type")}


def connector_install(up: Upstream, confirm: Any = False) -> Dict[str, Any]:
    """Install the Omniverse connector package, idempotently and only on ``confirm=True``.

    The connector is read first (``e3db_connector``): an installed one returns ``already_installed`` and makes no install
    call. Otherwise, without ``confirm`` the result is ``status`` ``plan`` (what would run) and nothing is called. With
    ``confirm`` the bridge (``e3db_connector_install``) checks ``CanInstall`` and starts the install of the newest feed
    version; the connector is then polled for up to :data:`INSTALL_WAIT_S` s: ``ok`` once it resolves, ``unverified``
    (with ``problems``) if not yet. A feed that needs the store sign-in raises ``capability_missing``.
    """
    if confirm is None:
        confirm = False
    if not isinstance(confirm, bool):
        raise _invalid("confirm must be true or false.", "Call with confirm=true to install; without it you get the plan.")
    state = connector(up)
    if state["installed"]:
        return {"status": "already_installed", "action": "connector_install", "installed": True,
                "version": state["version"], "called_install": False}
    if not confirm:
        return {"status": "plan", "action": "connector_install", "installed": False, "called_install": False,
                "plan": [f"{CONNECTOR_TOOL}: the connector type does not resolve",
                         f"{INSTALL_TOOL}: IPackageManager.CanInstall, then Install(last of PackageFeed.AllVersionsFor('{CONNECTOR_PACKAGE}'))",
                         "a feed that needs the store sign-in stops with capability_missing (nothing is typed for you)"],
                "hint": "Call again with confirm=true to run it."}
    data = observe._bridge(up, INSTALL_TOOL, {})
    out: Dict[str, Any] = {"action": "connector_install", "installed": False, "called_install": True,
                           "version": data.get("version")}
    if data.get("status") == "already_installed":
        return {**out, "status": "already_installed", "installed": True}
    if data.get("status") != "install_started":
        raise _outdated(INSTALL_TOOL, f"Unexpected status: {str(data)[:200]}")
    deadline = time.monotonic() + INSTALL_WAIT_S
    while True:
        state = connector(up)
        if state["installed"]:
            return {**out, "status": "ok", "installed": True, "version": state["version"]}
        if time.monotonic() >= deadline:
            return {**out, "status": "unverified",
                    "problems": [f"the install was started but the connector does not resolve after {INSTALL_WAIT_S:g} s; "
                                 "check e3d_record connector again, restart Emulate3D if it stays missing"]}
        time.sleep(INSTALL_POLL_S)


def usd_export(up: Upstream, raw: Any, usd: Any = None, timeout_s: Any = None,
               duration_s: Any = None) -> Dict[str, Any]:
    """Export a raw3d recording to USD (``e3db_export_usd``) and read the result back.

    ``raw`` is the bare name ``start`` returned (``line-run-40s``, optional ``.raw3d``) or a ``.raw3d`` path, and ``usd``
    a ``.usd`` path, both inside ``Documents\\e3d-mcp\\recordings``, checked before any call. The default ``usd`` is
    ``<stem>\\<stem>.usd`` in the folder of ``raw`` (the recordings folder for a bare name), so each export gets its own
    ``Materials\\`` folder. The bridge refuses an existing ``usd``, so a retry
    needs a new name. ``timeout_s`` (default 300) is the upstream wait; the GUI is busy for the whole export, and a
    timeout does not mean the export stopped. A missing connector is ``capability_missing``.

    Returns ``{status, action, raw, usd, usd_bytes, textures, materials, prim_count, time_codes, time_codes_source,
    time_codes_authored, duration_s, wall_ms}`` (+ ``warnings``). After the export, when ``pxr`` is available, the range
    is derived from the xform samples only (``time_codes_source`` ``xform``; visibility is ignored) and authored and saved
    (``time_codes_authored`` True) when ``startTimeCode == endTimeCode`` or the end lies beyond the last xform sample;
    otherwise it is left alone. ``duration_s`` (optional argument) clamps the end to ``start + duration_s * tcps``; the
    reply's ``duration_s`` is the resulting range in seconds. ``time_codes`` is ``[start, end]``, or None without ``pxr``.
    ``textures`` is the count of ``tN.*`` files unzipped from the raw3d into ``Materials\\`` beside the usd.
    ``prim_count`` is None (with a warning) when ``pxr`` is missing. ``status`` is ``unverified`` with ``problems``
    when the ``.usd`` is empty or missing.
    """
    if isinstance(raw, str) and raw.strip() and not re.search(r"[\\/:]", raw):
        stem = check_record_name(raw.strip())  # a bare name as start returned it; the bridge resolves it in recordings
        raw_path, folder = stem + RAW_SUFFIX, ""
    else:
        raw_path = check_recording_path(raw, RAW_SUFFIX, "raw")
        folder = ntpath.dirname(raw_path) + "\\"
        stem = ntpath.basename(raw_path)[:-len(RAW_SUFFIX)]
    if usd is None:
        usd_path = f"{folder}{stem}\\{stem}{USD_SUFFIX}"
    else:
        usd_path = check_recording_path(usd, USD_SUFFIX, "usd")
    wait = check_export_timeout(EXPORT_TIMEOUT_S if timeout_s is None else timeout_s)
    cap = check_duration(duration_s)
    try:
        data = observe._bridge(up, EXPORT_TOOL, {"raw": raw_path, "usd": usd_path}, timeout_s=wait)
    except E3DError as exc:
        if exc.code == "app_not_responding":
            exc.hint = (f"{exc.hint} " if exc.hint else "") + (
                "The export may still be running in the app (it blocks the GUI); wait, then look for the .usd. "
                "Use a new usd name to retry: an existing .usd is never overwritten.")
        raise
    nbytes, textures = data.get("usd_bytes"), data.get("textures")
    if not _is_num(nbytes) or not _is_num(textures):
        raise _outdated(EXPORT_TOOL, f"It lacks usd_bytes or textures: {str(data)[:200]}")
    final = data["usd"] if isinstance(data.get("usd"), str) else usd_path
    problems: List[str] = []
    warnings: List[str] = []
    if nbytes <= 0:
        problems.append("the .usd file is empty or missing after the export")
    prims: Optional[int] = None
    tc = TimeCodes(None, False, None)
    if nbytes > 0:
        prims, warn = count_prims(final)
        if warn:
            warnings.append(warn)
        tc = author_time_codes(final, cap)
        if tc.warning:
            warnings.append(tc.warning)
    out: Dict[str, Any] = {
        "status": "unverified" if problems else "ok", "action": "usd_export",
        "raw": data["raw"] if isinstance(data.get("raw"), str) else raw_path, "usd": final,
        "usd_bytes": int(nbytes), "textures": int(textures), "materials": data.get("materials"),
        "prim_count": prims, "time_codes": tc.time_codes, "time_codes_source": tc.source,
        "time_codes_authored": tc.authored, "duration_s": tc.duration_s,
        "frames_per_second": tc.frames_per_second,
        "wall_ms": data.get("wall_ms"),
    }
    if problems:
        out["problems"] = problems
    if warnings:
        out["warnings"] = warnings
    return out


def run_path(
    up: Upstream,
    keyframes: Any,
    fps: Any,
    series: Any,
    width: int = observe.DEFAULT_WIDTH,
    height: int = observe.DEFAULT_HEIGHT,
    interpolation: Any = "linear",
) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """Film a camera path through the running model; returns ``(result, contact_sheet_png_or_None)``.

    Validates everything first (see the module docstring), then for every frame ``k`` runs the model ``1/fps`` s
    (``e3db_run_for``), points the camera at the interpolated position and target (``e3db_view``) and takes a shot
    (``e3db_view_shot``) to ``e3d-mcp\\shots\\<series>\\<kkkk>.png``. A bridge error after the first frame, or the
    wall budget, stops it cleanly (``stopped`` ``error`` / ``timeout``); an error before the first frame is raised.
    The camera is always put back where ``e3db_status`` said it was. Result: ``{status, action, series, interpolation,
    fps, step_s, planned, frames {count, first, last}, model_t [start, end], unverified, memory, stopped, sheet,
    camera_restored, view_restore}`` plus ``error`` and ``warnings``. Every frame uses ``restore=size`` with ``preSize`` = frame 1's
    ``pre_size``; after the batch (also on stop or error) one ``e3db_view_restore(preSize)`` runs and its reply is the top-level
    ``view_restore`` (not ok is a warning; the window is toggled only as a fallback). ``status`` is ``unverified`` when a run step did not end at its
    target model time (the frame numbers are in ``unverified``).
    """
    keys = check_keyframes(keyframes)
    step = check_fps(fps)
    if interpolation not in INTERPOLATIONS:
        raise _invalid(f"interpolation must be one of {', '.join(INTERPOLATIONS)}.", "Default is linear.")
    n = frame_count(keys, float(fps))
    name = observe._check_series_name(series)
    width = observe._int_in("width", width, observe.MIN_SIZE, observe.MAX_WIDTH)
    height = observe._int_in("height", height, observe.MIN_SIZE, observe.MAX_HEIGHT)
    ts = [k[0] for k in keys]
    positions, targets = [k[1] for k in keys], [k[2] for k in keys]

    warnings: List[str] = []
    start_cam = observe._camera_of(observe._bridge(up, observe.STATUS_TOOL, {}), observe.STATUS_TOOL)
    frames: List[Dict[str, Any]] = []
    unverified: List[int] = []
    model_t: List[Optional[float]] = [None, None]
    stopped: Optional[str] = None
    error: Optional[Dict[str, Any]] = None
    deadline = time.monotonic() + PATH_WALL_S
    batch = observe.ViewBatch()
    try:
        for k in range(1, n + 1):
            if time.monotonic() >= deadline:
                stopped = "timeout"
                break
            try:
                adv = replay._advance(up, step, deadline)
                t = ts[0] + k / float(fps)
                observe._bridge(up, observe.VIEW_TOOL, {"position": _vec_text(interpolate(ts, positions, t, interpolation)),
                                                        "target": _vec_text(interpolate(ts, targets, t, interpolation))})
                data = observe._bridge(up, observe.VIEW_SHOT_TOOL, batch.shot_args({
                    "width": width, "height": height, "savePath": f"{observe.SHOT_DIR}\\{name}\\{k:04d}.png"}))
                if not isinstance(data.get("path"), str):
                    raise _outdated(observe.VIEW_SHOT_TOOL, "It returned no path.")
            except E3DError as exc:
                if not frames:
                    raise
                stopped, error = "error", exc.to_dict()
                break
            if model_t[0] is None:
                model_t[0] = adv["t0"]
            model_t[1] = adv["t1"]
            if not adv["ok"]:
                unverified.append(k)
            frames.append({"name": f"{k:04d}", "path": data["path"], "private_mb": observe._private_mb(data)})
            vr = observe._view_restore(data)
            if vr is not None:
                frames[-1]["view_restore"] = vr
            batch.note(vr)
    finally:
        final = batch.finish(up)
        restored = observe._restore_camera(up, start_cam, warnings)
    seen = [f["private_mb"] for f in frames if f["private_mb"] is not None]
    out: Dict[str, Any] = {
        "status": "unverified" if unverified else "ok", "action": "path", "series": name,
        "interpolation": interpolation, "fps": fps, "step_s": step, "planned": n,
        "frames": {"count": len(frames), "first": frames[0]["path"] if frames else None,
                   "last": frames[-1]["path"] if frames else None},
        "model_t": model_t, "unverified": unverified,
        "memory": {"first": seen[0] if seen else None, "last": seen[-1] if seen else None,
                   "peak": max(seen) if seen else None},
        "stopped": stopped, "sheet": None, "camera_restored": restored,
    }
    if error is not None:
        out["error"] = error
    if final is not None:
        out["view_restore"] = final
        if observe._restore_failed(final):
            warnings.append(observe.batch_restore_warning(final))
    if unverified:
        warnings.append(f"{len(unverified)} run step(s) did not end at the target model time; frames {unverified[:10]}.")
    bad = [f["name"] for f in frames if observe._restore_failed(f.get("view_restore"))]
    if bad:
        warnings.append(observe.restore_warning(bad))
    picks = frames if len(frames) <= SHEET_MAX_FRAMES else [
        frames[round(i * (len(frames) - 1) / (SHEET_MAX_FRAMES - 1))] for i in range(SHEET_MAX_FRAMES)]
    sheet_info, sheet = observe._write_sheet(picks, warnings)
    out["sheet"] = sheet_info
    if warnings:
        out["warnings"] = warnings
    return out, sheet


def run_record(
    up: Upstream,
    audit: AuditLog,
    action: str,
    name: Optional[str] = None,
    keyframes: Any = None,
    fps: Any = None,
    series: Optional[str] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    interpolation: Optional[str] = None,
    confirm: Optional[bool] = None,
    raw: Optional[str] = None,
    usd: Optional[str] = None,
    timeout_s: Optional[float] = None,
    duration_s: Optional[float] = None,
) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """Run an ``e3d_record`` action through the guard, the bridge and one audit line; returns ``(result, image_or_None)``.

    The image is the contact sheet of ``path``. Refusals are typed :class:`E3DError` (``invalid_value``,
    ``unknown_argument``) raised before anything is written; bridge failures are mapped like every bridge call. ``status``
    is audited as a read, the other actions by their outcome (``ok`` / ``unverified`` / ``refused`` / ``error``).
    """
    started = time.monotonic()
    outcome, code = "error", None
    given = {"name": name, "keyframes": keyframes, "fps": fps, "series": series, "width": width, "height": height,
             "interpolation": interpolation, "confirm": confirm, "raw": raw, "usd": usd, "timeout_s": timeout_s,
             "duration_s": duration_s}
    target = f"start:{name}" if action == "start" and isinstance(name, str) else (
        f"path:{series}" if action == "path" and isinstance(series, str) else (
            f"usd_export:{ntpath.basename(raw)}" if action == "usd_export" and isinstance(raw, str) else str(action)))
    try:
        guard.check_mutation("e3d_record", {"action": action, **given})
        if action not in RECORD_ACTIONS:
            raise E3DError("invalid_value", f"Unknown action {action!r}. {guard.NOTHING_WRITTEN}",
                           hint=f"action is one of: {', '.join(RECORD_ACTIONS)}.", docs_anchor="invalid_value",
                           did_you_mean=list(RECORD_ACTIONS))
        stray = sorted(k for k, v in given.items() if v is not None and k not in ACTION_ARGS[action])
        if stray:
            raise _invalid(f"{action} does not take {', '.join(stray)}.",
                           f"{action} takes: {', '.join(sorted(ACTION_ARGS[action])) or 'no arguments'}.")
        image: Optional[bytes] = None
        if action == "start":
            result = start(up, name)
        elif action == "stop":
            result = stop(up)
        elif action == "status":
            result = status(up)
        elif action == "connector":
            result = connector(up)
        elif action == "connector_install":
            result = connector_install(up, False if confirm is None else confirm)
        elif action == "usd_export":
            result = usd_export(up, raw, usd, timeout_s, duration_s)
        else:
            result, image = run_path(
                up, keyframes, fps, series, observe.DEFAULT_WIDTH if width is None else width,
                observe.DEFAULT_HEIGHT if height is None else height,
                "linear" if interpolation is None else interpolation)
        outcome = "read" if action in ("status", "connector") else (
            "read" if result["status"] == "plan" else result["status"])
        return result, image
    except E3DError as exc:
        outcome, code = "refused", exc.code
        if exc.code == "invalid_value" and exc.hint in ("", core._HINTS["invalid_value"]):
            exc.hint = RECORD_INVALID_HINT
        raise
    finally:
        audit.record("e3d_record", target, outcome, code=code, ms=(time.monotonic() - started) * 1000)
