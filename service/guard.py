"""Single choke point for mutations: refuse before anything is written.

Every refusal raised here is an :class:`E3DError` whose message ends with
:data:`NOTHING_WRITTEN`.
"""
from __future__ import annotations

import difflib
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional

from service.errors import E3DError

NOTHING_WRITTEN = "Nothing was written."

#: Upstream tools that must never be called through the client, with the hint to give.
FORBIDDEN_UPSTREAM_TOOLS: Dict[str, str] = {
    "document_reset": (
        'Use e3d_run(action="reset") instead; it resets on the UI thread. '
        "The built-in document_reset is not available."
    ),
}

#: Allowed argument names per mutating service tool. Extend with
#: :func:`register_mutation_tool` when a new mutating tool is added.
MUTATION_ARGS: Dict[str, FrozenSet[str]] = {
    "e3d_scene": frozenset({
        "action", "creator", "template", "top_color", "bottom_color", "show_floor", "visual", "image",
        "length", "width", "height", "conveyor", "verify_s",
    }),
    "e3d_record": frozenset({
        "action", "name", "keyframes", "fps", "series", "width", "height", "interpolation",
        "confirm", "raw", "usd", "timeout_s", "duration_s",
    }),
    "e3d_set": frozenset({"visual", "properties", "dry_run"}),
    "e3d_run": frozenset({"action", "until", "seconds", "mode", "timeout_s"}),
    "e3d_tags": frozenset({
        "action", "server", "address", "tag", "tags", "visual", "property", "value",
        "search", "limit", "timeout_s", "access",
    }),
    "e3d_document": frozenset({"action", "name", "path", "overwrite", "template"}),
    "e3d_bridge": frozenset({"action", "run_document_tests"}),
    "e3d_build": frozenset({"action", "parts", "parts_file", "group", "replace"}),
    "e3d_replay": frozenset({
        "action", "csv", "mapping", "mapping_file", "start_row", "max_rows", "reset", "warmup_s",
        "frames_per_row", "series", "view", "width", "height", "timeout_s",
    }),
}


def register_mutation_tool(tool: str, arg_names: Iterable[str]) -> None:
    """Declare the complete set of argument names ``tool`` accepts."""
    MUTATION_ARGS[tool] = frozenset(arg_names)


def check_upstream_tool(tool: str) -> None:
    """Raise ``forbidden_upstream_tool`` if ``tool`` may never be called upstream."""
    hint = FORBIDDEN_UPSTREAM_TOOLS.get(tool)
    if hint is not None:
        raise E3DError(
            "forbidden_upstream_tool",
            f"Upstream tool {tool!r} is forbidden. {NOTHING_WRITTEN}",
            hint=hint,
            docs_anchor="forbidden_upstream_tool",
        )


def _suggest(name: str, allowed: Iterable[str]) -> List[str]:
    """Return close matches for ``name``, or every allowed name if none are close."""
    options = sorted(allowed)
    return difflib.get_close_matches(name, options, n=3, cutoff=0.5) or options


def check_mutation(tool: str, args: Optional[Mapping[str, Any]] = None) -> None:
    """Refuse a mutation with unknown argument names, before anything is written.

    Raises ``forbidden_upstream_tool`` for banned upstream tools and
    ``unknown_argument`` (with ``did_you_mean``) for unrecognised argument
    names. Raises ``ValueError`` for a tool nobody registered (fail closed).
    """
    check_upstream_tool(tool)
    allowed = MUTATION_ARGS.get(tool)
    if allowed is None:
        raise ValueError(f"guard: mutating tool {tool!r} is not registered")
    for name in args or {}:
        if name not in allowed:
            raise E3DError(
                "unknown_argument",
                f"{tool} does not accept argument {name!r}. {NOTHING_WRITTEN}",
                hint=f"Accepted arguments: {', '.join(sorted(allowed))}.",
                docs_anchor="unknown_argument",
                did_you_mean=_suggest(str(name), allowed),
            )
