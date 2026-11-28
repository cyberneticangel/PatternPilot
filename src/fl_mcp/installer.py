"""Install only the generated, self-contained FL controller script."""

import os
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

from .mailbox import create_mailbox

SCRIPT_NAME = "device_fl_mcp.py"
PIANO_RESOURCE = "apply_notes.pyscript"
PIANO_NAME = "FL MCP Apply Notes.pyscript"
MANAGED_MARKER = "# Managed by fl-mcp install-bridge.\n"


def install_bridge(
    user_data: Path, mailbox: Path, *, allow_writes: bool = False, replace: bool = False
) -> Path:
    settings = user_data / "Settings"
    if not settings.is_dir():
        raise ValueError("Expected the FL user data root containing an existing Settings folder.")
    destination = settings / "Hardware" / "FL MCP" / SCRIPT_NAME
    piano = piano_script_path(user_data)
    scripts = (
        (destination, SCRIPT_NAME, "# name=FL MCP\n"),
        (piano, PIANO_RESOURCE, "# FL MCP Apply Notes\n"),
    )
    for path, _, header in scripts:
        _preflight(path, header, replace=replace)
    create_mailbox(mailbox)
    for path, resource, header in scripts:
        script = files("fl_mcp.fl_bridge").joinpath(resource).read_text(encoding="utf-8")
        script = script.replace(
            "MAILBOX_ROOT = None  # fl-mcp installer setting", f"MAILBOX_ROOT = {str(mailbox)!a}", 1,
        ).replace(
            "ALLOW_WRITES = False  # fl-mcp installer setting", f"ALLOW_WRITES = {allow_writes!r}", 1,
        )
        script = header + MANAGED_MARKER + script.removeprefix(header)
        _publish(path, script, replace=replace)
    return destination


def piano_script_path(user_data: Path) -> Path:
    return user_data / "Settings" / "Piano roll scripts" / PIANO_NAME


def _preflight(destination: Path, header: str, *, replace: bool) -> None:
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError("Won't install over a symlink or other non-file entry.")
    if destination.exists():
        with destination.open("r", encoding="utf-8") as existing:
            if existing.read(len(header + MANAGED_MARKER)) != header + MANAGED_MARKER:
                raise ValueError(f"Won't replace a script not managed by fl-mcp: {destination}")
        if not replace:
            raise ValueError("Scripts already installed. Use --replace to update managed scripts.")


def _publish(destination: Path, script: str, *, replace: bool) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(script)
        if replace and destination.exists():
            os.replace(tmp, destination)
        else:
            # Atomic no-clobber publication even if another file appeared mid-install.
            os.link(tmp, destination)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
