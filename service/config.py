"""Process configuration, loaded once from environment variables."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

DEFAULT_UPSTREAM_URL = "http://127.0.0.1:9080/mcp"
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8786


def default_state_dir(env: Mapping[str, str], platform: str = sys.platform) -> Path:
    """Return the default state dir: %LOCALAPPDATA%\\e3d-mcp on Windows, ~/.e3d-mcp elsewhere."""
    if platform.startswith("win"):
        local = env.get("LOCALAPPDATA")
        if local:
            return Path(local) / "e3d-mcp"
    return Path.home() / ".e3d-mcp"


def default_data_dir(env: Mapping[str, str], platform: str = sys.platform) -> Path:
    """Return the default data dir: ``<Documents>\\e3d-mcp`` on Windows (the folder that holds ``shots``), ``~/e3d-mcp`` elsewhere."""
    if platform.startswith("win"):
        profile = env.get("USERPROFILE")
        home = Path(profile) if profile else Path.home()
        return home / "Documents" / "e3d-mcp"
    return Path.home() / "e3d-mcp"


@dataclass(frozen=True)
class Config:
    """Service configuration. Build with :meth:`Config.from_env`."""

    upstream_url: str = DEFAULT_UPSTREAM_URL
    bind: str = DEFAULT_BIND
    port: int = DEFAULT_PORT
    token: Optional[str] = None
    state_dir: Path = Path.home() / ".e3d-mcp"
    #: Startup-only flag (``E3D_ALLOW_REAL_TARGETS=1``) that lets e3d_tags configure non-emulator
    #: targets. Read once here; it is never a tool argument.
    allow_real_targets: bool = False
    #: Folder holding the files the service reads and writes (``views``, ``parts``, ``replay``, ``textures`` subfolders);
    #: ``E3D_DATA_DIR``. Resolve file arguments only through :func:`service.datafiles.resolve`.
    data_dir: Path = Path.home() / "e3d-mcp"

    @classmethod
    def from_env(
        cls, env: Optional[Mapping[str, str]] = None, platform: str = sys.platform
    ) -> "Config":
        """Load configuration from ``env`` (defaults to ``os.environ``).

        Raises ValueError if E3D_PORT is not an integer in 0..65535.
        """
        env = os.environ if env is None else env
        raw_port = env.get("E3D_PORT") or str(DEFAULT_PORT)
        try:
            port = int(raw_port)
        except ValueError:
            raise ValueError(f"E3D_PORT must be an integer, got {raw_port!r}") from None
        if not 0 <= port <= 65535:
            raise ValueError(f"E3D_PORT out of range: {port}")
        state = env.get("E3D_STATE_DIR")
        data = env.get("E3D_DATA_DIR")
        return cls(
            upstream_url=env.get("E3D_UPSTREAM_URL") or DEFAULT_UPSTREAM_URL,
            bind=env.get("E3D_BIND") or DEFAULT_BIND,
            port=port,
            token=env.get("E3D_TOKEN") or None,
            state_dir=Path(state) if state else default_state_dir(env, platform),
            data_dir=Path(data) if data else default_data_dir(env, platform),
            allow_real_targets=(env.get("E3D_ALLOW_REAL_TARGETS") or "").strip() == "1",
        )
