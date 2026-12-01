#!/usr/bin/env python3
"""Render frames of a dressed USD stage with Omniverse Kit (RTX path tracing), optionally into an mp4.

    render.py stage --camera PRIM --frames a-b --spp N --size WxH --out DIR [--mp4 F] [--dry-run]

Run it with the Kit Python, never with the usd-core venv (see README.md). The arguments are parsed and checked first and
Kit is imported only after that, so ``--help``, a bad argument and ``--dry-run`` need no Kit. ``--dry-run`` prints the
plan as JSON and renders nothing. Frame ``k`` of ``a-b`` (inclusive) is time code ``k`` of the stage and is written to
``DIR/frame_<k:04d>.png``; ``--mp4`` then joins the frames with ffmpeg at the stage's frame rate (25 by default).

Pending bench verification: the Kit calls in :func:`render_with_kit` have not run in the build sandbox (no GPU, no Kit).
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

FRAME_NAME = "frame_{:04d}.png"
DEFAULT_FPS = 25
MAX_SIZE = 8192
MAX_SPP = 65536
_FRAMES = re.compile(r"^(\d+)(?:-(\d+))?$")
_SIZE = re.compile(r"^(\d+)x(\d+)$")


def parse_frames(text: str) -> Tuple[int, int]:
    """Parse ``a-b`` (inclusive, ``a <= b``) or a single ``a``. Raises ``ValueError`` otherwise."""
    m = _FRAMES.match(text.strip())
    if not m:
        raise ValueError(f"--frames must look like 'a-b' (for example 0-62), got {text!r}")
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) is not None else a
    if b < a:
        raise ValueError(f"--frames {text!r}: the last frame is before the first")
    return a, b


def parse_size(text: str) -> Tuple[int, int]:
    """Parse ``WxH`` (each 1..MAX_SIZE). Raises ``ValueError`` otherwise."""
    m = _SIZE.match(text.strip().lower())
    if not m:
        raise ValueError(f"--size must look like 'WxH' (for example 1280x720), got {text!r}")
    w, h = int(m.group(1)), int(m.group(2))
    if not (1 <= w <= MAX_SIZE and 1 <= h <= MAX_SIZE):
        raise ValueError(f"--size {text!r}: each side must be 1..{MAX_SIZE}")
    return w, h


def build_parser() -> argparse.ArgumentParser:
    """The argument parser (no Kit needed)."""
    ap = argparse.ArgumentParser(description="Render a USD stage with Omniverse Kit.")
    ap.add_argument("stage", type=Path, help="the dressed stage (.usd/.usda/.usdc)")
    ap.add_argument("--camera", required=True, help="camera prim path, for example /Film/Camera")
    ap.add_argument("--frames", required=True, help="a-b, inclusive time codes")
    ap.add_argument("--spp", required=True, type=int, help="path tracing samples per pixel per frame")
    ap.add_argument("--size", required=True, help="WxH in pixels")
    ap.add_argument("--out", required=True, type=Path, help="folder for the PNG frames")
    ap.add_argument("--mp4", type=Path, default=None, help="also join the frames into this mp4 (needs ffmpeg)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan as JSON; import no Kit, render nothing")
    return ap


def make_plan(args: argparse.Namespace) -> Dict[str, Any]:
    """Validate parsed arguments and return the plan. Raises ``ValueError`` naming the first problem."""
    if not args.stage.is_file():
        raise ValueError(f"stage {args.stage} is not a file")
    if args.stage.suffix.lower() not in (".usd", ".usda", ".usdc"):
        raise ValueError("stage must be a .usd, .usda or .usdc file")
    if not args.camera.startswith("/") or "//" in args.camera or args.camera.endswith("/") or " " in args.camera:
        raise ValueError(f"--camera must be an absolute prim path like /Film/Camera, got {args.camera!r}")
    first, last = parse_frames(args.frames)
    width, height = parse_size(args.size)
    if not 1 <= args.spp <= MAX_SPP:
        raise ValueError(f"--spp must be 1..{MAX_SPP}, got {args.spp}")
    if args.mp4 is not None and args.mp4.suffix.lower() != ".mp4":
        raise ValueError("--mp4 must end in .mp4")
    frames = list(range(first, last + 1))
    return {
        "stage": str(args.stage), "camera": args.camera, "frames": [first, last], "frame_count": len(frames),
        "spp": args.spp, "size": [width, height], "out": str(args.out),
        "files": [str(args.out / FRAME_NAME.format(frames[0])), str(args.out / FRAME_NAME.format(frames[-1]))],
        "mp4": str(args.mp4) if args.mp4 else None,
        "ffmpeg": ffmpeg_command(args.out, args.mp4, first) if args.mp4 else None,
    }


def ffmpeg_command(out: Path, mp4: Path, first: int, fps: int = DEFAULT_FPS) -> List[str]:
    """The ffmpeg command line that joins ``frame_NNNN.png`` (from ``first``) into ``mp4``."""
    return ["ffmpeg", "-y", "-framerate", str(fps), "-start_number", str(first), "-i", str(out / "frame_%04d.png"),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4)]


def render_with_kit(plan: Dict[str, Any]) -> List[str]:  # pragma: no cover - needs Kit and a GPU
    """Render the planned frames with Kit and return the written file names. Imports Kit here, after argument parsing."""
    import asyncio

    import carb.settings  # noqa: PLC0415
    import omni.kit.app  # noqa: PLC0415
    import omni.timeline  # noqa: PLC0415
    import omni.usd  # noqa: PLC0415
    from omni.kit.viewport.utility import capture_viewport_to_file, get_active_viewport  # noqa: PLC0415

    first, last = plan["frames"]
    width, height = plan["size"]
    out = Path(plan["out"])
    out.mkdir(parents=True, exist_ok=True)
    settings = carb.settings.get_settings()
    settings.set("/rtx/rendermode", "PathTracing")
    settings.set("/rtx/pathtracing/spp", 1)
    settings.set("/rtx/pathtracing/totalSpp", plan["spp"])
    settings.set("/rtx/pathtracing/clampSpp", plan["spp"])
    app = omni.kit.app.get_app()

    async def run() -> List[str]:
        ctx = omni.usd.get_context()
        ok, err = await ctx.open_stage_async(plan["stage"])
        if not ok:
            raise RuntimeError(f"cannot open {plan['stage']}: {err}")
        viewport = get_active_viewport()
        viewport.camera_path = plan["camera"]
        viewport.resolution = (width, height)
        written: List[str] = []
        for k in range(first, last + 1):
            omni.timeline.get_timeline_interface().set_current_time(k / ctx.get_stage().GetTimeCodesPerSecond())
            for _ in range(plan["spp"] + 2):  # one path tracing sample per update
                await app.next_update_async()
            target = out / FRAME_NAME.format(k)
            await capture_viewport_to_file(viewport, str(target))
            written.append(target.name)
        return written

    return asyncio.get_event_loop().run_until_complete(run())


def join_mp4(plan: Dict[str, Any]) -> None:
    """Join the frames into the mp4 with ffmpeg; raises ``RuntimeError`` if ffmpeg is missing or fails."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not on PATH; the frames are written, join them by hand: " + " ".join(plan["ffmpeg"]))
    Path(plan["mp4"]).parent.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(plan["ffmpeg"], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {done.stderr[-300:]}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry. Returns the exit code (2 for a bad argument, 1 for a render failure)."""
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        plan = make_plan(args)
    except ValueError as exc:
        ap.error(str(exc))
    if args.dry_run:
        print(json.dumps({"dry_run": True, **plan}, indent=2))
        return 0
    try:
        written = render_with_kit(plan)
        if plan["mp4"]:
            join_mp4(plan)
    except Exception as exc:  # noqa: BLE001 - report any Kit failure as one line
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"frames": len(written), "out": plan["out"], "mp4": plan["mp4"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
