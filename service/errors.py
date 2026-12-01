"""Typed errors for the e3d-mcp service.

One typed hierarchy: ``{code, message, hint, docs_anchor, did_you_mean?, state?}``.
The valid codes are the list under "Error codes" in the README.
"""
from __future__ import annotations

from typing import Any, Dict, FrozenSet, Optional


ERROR_CODES: FrozenSet[str] = frozenset(
    {
        "bridge_missing",
        "bridge_outdated",
        "upstream_down",
        "app_not_responding",
        "target_not_emulator",
        "unknown_property",
        "readonly_property",
        "invalid_value",
        "tag_not_found",
        "server_connect_failed",
        "unsaved_ai_changes",
        # Added with the guard (the README "Error codes" list has both):
        "unknown_argument",
        "forbidden_upstream_tool",
        # Added with e3d_tags:
        "tag_type_unsupported",
        "duplicate_binding",
        # Added with e3d_bridge ensure:
        "bridge_compile_failed",
        # Added with the Omniverse connector (e3d_record connector_install / usd_export):
        "capability_missing",
    }
)


class E3DError(Exception):
    """Typed service error with the envelope ``{code, message, hint, docs_anchor, ...}``.

    Raises ``ValueError`` if ``code`` is not in :data:`ERROR_CODES`.
    """

    def __init__(
        self,
        code: str,
        message: str,
        hint: str = "",
        docs_anchor: str = "",
        did_you_mean: Optional[Any] = None,
        state: Optional[Any] = None,
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown E3DError code: {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.docs_anchor = docs_anchor
        self.did_you_mean = did_you_mean
        self.state = state

    def to_dict(self) -> Dict[str, Any]:
        """Return the error envelope; optional fields appear only when set."""
        out: Dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "docs_anchor": self.docs_anchor,
        }
        if self.did_you_mean is not None:
            out["did_you_mean"] = self.did_you_mean
        if self.state is not None:
            out["state"] = self.state
        return out
