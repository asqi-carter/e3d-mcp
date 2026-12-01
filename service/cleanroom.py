"""Clean-room matchers shared by the clean-room tests and tools/public_mirror.py (PRD 0022).

Standard library only. Every name pattern is stored reversed so this file never matches itself.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

FORBIDDEN_EXTENSIONS = (
    ".demo3d", ".raw3d", ".usd", ".usdc", ".usdz", ".dll", ".exe",
    ".acd", ".l5x", ".zip", ".mp4", ".png", ".jpg",
)
MAX_BYTES = 1024 * 1024
# PRD 0022: "nattuR" (a site name) joins the customer list.
_REVERSED_NAMES = ["nosraeP", "5DCU", "]9-0[EC", "eeB-A", "nohtaKOR", "eeba", "aipoC", "nattuR"]
NAME_PATTERN = re.compile("|".join(s[::-1] for s in _REVERSED_NAMES))

# Internal host/user names, built from reversed strings so this file never matches itself.
_INTERNAL_NAMES = [
    s[::-1]
    for s in ("alodnog", "11w", "vrsq", "vrst", "vrsb", "vrsh",
              "xomxor", "xomxot", "xomxoq", "rtq")
]
_NAMES_ALT = "|".join(re.escape(n) for n in _INTERNAL_NAMES)
_HOST_RE = re.compile(rf"(?<![A-Za-z0-9])(?:{_NAMES_ALT})", re.IGNORECASE)
_REPO_PATH = "/opt/" + "noitanidrooc"[::-1]
_REPO_RE = re.compile(re.escape(_REPO_PATH))
_IP_BEFORE = r"(?<![\d.])"
_IP_AFTER = r"(?!\d|\.\d)"
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PRIVATE_IP_RE = re.compile(
    _IP_BEFORE
    + "(?:"
    + r"10\.{o}\.{o}\.{o}".format(o=_OCTET)
    + r"|172\.(?:1[6-9]|2\d|3[01])\.{o}\.{o}".format(o=_OCTET)
    + r"|192\.168\.{o}\.{o}".format(o=_OCTET)
    + ")"
    + _IP_AFTER
)
# PRD 0022: a personal webmail address (the largest consumer webmail domain) is a hit.
_PERSONAL_MAIL_RE = re.compile(re.escape("moc.liamg@"[::-1]), re.IGNORECASE)
# PRD 0033: commit-trailer strings, the vendor mail domain and ".local" mail addresses are hits. Reversed so this
# file never matches itself.
_TRAILER_NAMES = ("yB-derohtuA-oC", "noisses-edualC")
_TRAILER_RE = re.compile("|".join(re.escape(s[::-1] + ":") for s in _TRAILER_NAMES), re.IGNORECASE)
# A whole trailer line (used by tools/public_mirror.py to refuse messages and verify the commit body).
TRAILER_LINE_RE = re.compile(
    r"^[ \t]*(?:" + "|".join(re.escape(s[::-1]) for s in _TRAILER_NAMES) + r")[ \t]*:", re.IGNORECASE | re.MULTILINE
)
_MAIL_USER = r"[A-Za-z0-9._%+\-]+@"
_VENDOR_MAIL_RE = re.compile(
    _MAIL_USER + r"(?:[A-Za-z0-9\-]+\.)*" + re.escape("moc.ciporhtna"[::-1]) + r"(?![A-Za-z0-9\-])", re.IGNORECASE
)
_LOCAL_MAIL_RE = re.compile(
    _MAIL_USER + r"[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*" + re.escape("lacol."[::-1]) + r"(?![A-Za-z0-9\-])", re.IGNORECASE
)
# PRD 0034: a hardware-id label followed by a run of 20+ base64 characters is a hit ("REDACTED" is not). The label is
# stored reversed so this file never matches itself.
_HWID_RE = re.compile(re.escape("diwh"[::-1]) + r" *[:=] *[A-Za-z0-9+/=]{20,}", re.IGNORECASE)
PROFILE_NAMES_OK = {"example", "op", "x", "user"}
_WIN_PROFILE_RE = re.compile(
    r"[A-Za-z]:(?:\\+|/)Users(?:\\+|/)(?P<name>[^\\/\s\"'`<>|*?:]+)", re.IGNORECASE
)
_HOME_RE = re.compile(r"/home/(?P<name>[^/\s\"'`<>|*?:]+)/")


def internal_name_hits(text: str) -> list[str]:
    """Return the matched internal host/user names, repo paths, private IPs, personal mail, commit trailers,
    vendor/.local mail, hardware ids (PRD 0034) and profile paths in text."""
    hits: list[str] = []
    for rx in (_HOST_RE, _REPO_RE, _PRIVATE_IP_RE, _PERSONAL_MAIL_RE, _TRAILER_RE, _VENDOR_MAIL_RE, _LOCAL_MAIL_RE,
               _HWID_RE):
        hits.extend(m.group(0) for m in rx.finditer(text))
    for rx in (_WIN_PROFILE_RE, _HOME_RE):
        hits.extend(
            m.group(0) for m in rx.finditer(text)
            if m.group("name").lower() not in PROFILE_NAMES_OK
        )
    return hits


def _is_text(data: bytes) -> bool:
    """Return True when the bytes look like text (no NUL byte)."""
    return b"\0" not in data


def scan_tree(root: Path) -> list[str]:
    """Return sorted '<relative path>: <reason>' lines for every clean-room violation under root.

    Skips any .git directory. Reports forbidden extensions, files over MAX_BYTES, customer-name matches
    (in the path or in text files) and internal-name matches in text files.
    """
    root = Path(root)
    lines: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for fname in filenames:
            path = Path(dirpath) / fname
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if path.suffix.lower() in FORBIDDEN_EXTENSIONS:
                lines.add(f"{rel}: forbidden extension {path.suffix.lower()}")
            size = path.stat().st_size
            if size > MAX_BYTES:
                lines.add(f"{rel}: size {size} bytes over {MAX_BYTES}")
            if NAME_PATTERN.search(rel):
                lines.add(f"{rel}: customer name in path")
            data = path.read_bytes()
            if not _is_text(data):
                continue
            text = data.decode("utf-8", "replace")
            if NAME_PATTERN.search(text):
                lines.add(f"{rel}: customer name in text")
            for hit in sorted(set(internal_name_hits(text))):
                lines.add(f"{rel}: internal name {hit!r}")
    return sorted(lines)
