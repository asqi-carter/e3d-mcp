#!/usr/bin/env python3
"""Dress an exported USD for filming: write a small film layer that sublayers the export and adds what a render needs.

    dress.py export.usd film.usda --camera "x,y,z;x,y,z" [--deactivate PREFIX]

``film.usda`` gets, on top of the export (added as a sublayer, never edited):

* ``/Film/DomeLight`` and ``/Film/KeyLight`` (a dome and a distant key light),
* ``/Film/Camera``, placed at the first point of ``--camera`` looking at the second (the stage's up axis is respected),
* the time range (start, end, timeCodesPerSecond) of the export, taken from the layer if authored, else from its time
  samples, so a render of "frames a-b" lines up with the recording,
* ``--deactivate PREFIX``: an ``over`` with ``active = false`` on every prim whose name starts with PREFIX (or, when PREFIX
  starts with ``/``, whose path starts with it); children of a deactivated prim are not visited again.

Needs ``pxr`` (usd-core, requirements-usd.txt). Do not run it in the Kit environment (see README.md).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

Vec = Tuple[float, float, float]
CAMERA_PATH = "/Film/Camera"
DOME_PATH = "/Film/DomeLight"
KEY_PATH = "/Film/KeyLight"


def parse_camera(text: str) -> Tuple[Vec, Vec]:
    """Parse ``"x,y,z;x,y,z"`` (position; target) into two float triples. Raises ``ValueError`` otherwise."""
    parts = [p.strip() for p in text.split(";")]
    if len(parts) != 2:
        raise ValueError(f"--camera needs 'x,y,z;x,y,z' (position;target), got {text!r}")
    points: List[Vec] = []
    for p in parts:
        nums = [n.strip() for n in p.strip("()").split(",")]
        if len(nums) != 3:
            raise ValueError(f"--camera point {p!r} needs three numbers x,y,z")
        try:
            vec = tuple(float(n) for n in nums)
        except ValueError:
            raise ValueError(f"--camera point {p!r} has a non-numeric value") from None
        if any(v != v or v in (float("inf"), float("-inf")) for v in vec):
            raise ValueError(f"--camera point {p!r} is not finite")
        points.append(vec)  # type: ignore[arg-type]
    if points[0] == points[1]:
        raise ValueError("--camera position and target are the same point")
    return points[0], points[1]


def export_time_range(layer) -> Optional[Tuple[float, float, Optional[float]]]:
    """Return ``(start, end, timeCodesPerSecond or None)`` of an export layer, or None if it has no time samples.

    Uses the layer's authored start/end time codes, else the lowest and highest of ``ListAllTimeSamples``.
    """
    tcps = layer.timeCodesPerSecond if layer.HasTimeCodesPerSecond() else None
    if layer.HasStartTimeCode() and layer.HasEndTimeCode():
        return float(layer.startTimeCode), float(layer.endTimeCode), tcps
    samples = sorted(layer.ListAllTimeSamples())
    if not samples:
        return None
    return float(samples[0]), float(samples[-1]), tcps


def dress(export: Path, film: Path, camera: Tuple[Vec, Vec], deactivate: Optional[str] = None) -> dict:
    """Write ``film`` (a ``.usda``) over ``export`` and return ``{sublayer, time_range, deactivated, up_axis}``.

    Raises ``FileNotFoundError`` if ``export`` is missing and ``ValueError`` if it cannot be opened as USD.
    """
    from pxr import Gf, Sdf, Usd, UsdGeom, UsdLux  # imported here so --help and argument errors need no USD

    if not export.is_file():
        raise FileNotFoundError(export)
    src = Sdf.Layer.FindOrOpen(str(export))
    if src is None:
        raise ValueError(f"{export} cannot be opened as USD")
    film.parent.mkdir(parents=True, exist_ok=True)
    stage = Usd.Stage.CreateNew(str(film))
    sub = os.path.relpath(export, film.parent).replace("\\", "/")
    stage.GetRootLayer().subLayerPaths.append(sub)

    # Read the export layer itself: a new stage authors its own upAxis, which would hide the sublayer's.
    up_axis = src.pseudoRoot.GetInfo("upAxis") if src.pseudoRoot.HasInfo("upAxis") else UsdGeom.Tokens.y
    if up_axis not in (UsdGeom.Tokens.y, UsdGeom.Tokens.z):
        up_axis = UsdGeom.Tokens.y
    UsdGeom.SetStageUpAxis(stage, up_axis)
    if src.pseudoRoot.HasInfo("metersPerUnit"):
        UsdGeom.SetStageMetersPerUnit(stage, src.pseudoRoot.GetInfo("metersPerUnit"))

    root = UsdGeom.Xform.Define(stage, "/Film")
    stage.SetDefaultPrim(root.GetPrim())

    dome = UsdLux.DomeLight.Define(stage, DOME_PATH)
    dome.CreateIntensityAttr(1000.0)
    key = UsdLux.DistantLight.Define(stage, KEY_PATH)
    key.CreateIntensityAttr(3000.0)
    key.CreateAngleAttr(1.0)
    up = Gf.Vec3d(0, 1, 0) if up_axis == UsdGeom.Tokens.y else Gf.Vec3d(0, 0, 1)
    # A distant light shines down its -Z axis: aim it from above and to the side toward the origin.
    key_eye = Gf.Vec3d(1, 1, 1) if up_axis == UsdGeom.Tokens.y else Gf.Vec3d(1, -1, 1)
    key_xf = Gf.Matrix4d().SetLookAt(key_eye, Gf.Vec3d(0, 0, 0), up).GetInverse()
    UsdGeom.Xformable(key).AddTransformOp().Set(key_xf)

    cam = UsdGeom.Camera.Define(stage, CAMERA_PATH)
    eye, target = (Gf.Vec3d(*camera[0]), Gf.Vec3d(*camera[1]))
    view = Gf.Matrix4d().SetLookAt(eye, target, up)
    UsdGeom.Xformable(cam).AddTransformOp().Set(view.GetInverse())

    time_range = export_time_range(src)
    if time_range is not None:
        start, end, tcps = time_range
        stage.SetStartTimeCode(start)
        stage.SetEndTimeCode(end)
        if tcps is not None:
            stage.SetTimeCodesPerSecond(tcps)

    deactivated: List[str] = []
    if deactivate:
        pred = Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)
        it = iter(Usd.PrimRange(stage.GetPseudoRoot(), pred))
        for prim in it:
            path = str(prim.GetPath())
            if path.startswith("/Film") or prim.IsPseudoRoot():
                continue
            hit = path.startswith(deactivate) if deactivate.startswith("/") else prim.GetName().startswith(deactivate)
            if hit:
                deactivated.append(path)
                it.PruneChildren()
        for path in deactivated:
            stage.OverridePrim(path).SetActive(False)

    stage.GetRootLayer().Save()
    return {"sublayer": sub, "time_range": list(time_range[:2]) if time_range else None,
            "deactivated": deactivated, "up_axis": str(up_axis)}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry; prints the result as one line. Returns the exit code."""
    ap = argparse.ArgumentParser(description="Write a film layer (lights, camera, time range) over an exported USD.")
    ap.add_argument("export", type=Path, help="the exported .usd (never modified)")
    ap.add_argument("film", type=Path, help="the .usda to write (an existing file is not overwritten)")
    ap.add_argument("--camera", required=True, help="'x,y,z;x,y,z': camera position; look-at target")
    ap.add_argument("--deactivate", metavar="PREFIX", default=None,
                    help="deactivate prims whose name starts with PREFIX (or whose path does, if PREFIX starts with '/')")
    args = ap.parse_args(argv)
    try:
        cam = parse_camera(args.camera)
    except ValueError as exc:
        ap.error(str(exc))
    if args.film.suffix.lower() != ".usda":
        ap.error("film must end in .usda")
    if args.film.exists():
        ap.error(f"{args.film} already exists and is not overwritten")
    try:
        result = dress(args.export, args.film, cam, args.deactivate)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
