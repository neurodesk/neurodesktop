"""Initialize the workspace directory used by a new Jupyter AI chat.

Jupyter AI creates each chat as a ``.chat`` file and gives ACP agents the
file's parent directory as their working directory. The terminal Codex and
OpenCode wrappers are not part of that ACP launch path, so this Jupyter
contents hook provides the equivalent editable ``AGENTS.md`` seed.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


AGENTS_SOURCE = Path("/opt/AGENTS.md")
AGENTS_FILENAME = "AGENTS.md"
PREVIOUS_SEEDS = Path("/opt/neurodesktop/agents_previous_seeds.sha256")


def _warn(contents_manager: Any, error: OSError) -> None:
    """Report a seed failure without turning it into a failed chat save."""
    log = getattr(contents_manager, "log", None)
    if log is not None:
        log.warning(
            "Unable to seed AGENTS.md for Jupyter AI chat from %s: %s",
            AGENTS_SOURCE,
            error,
        )


def _is_previous_seed(path: Path) -> bool:
    """Whether *path* is an unedited copy of an earlier image revision."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        digests = {
            line.strip()
            for line in PREVIOUS_SEEDS.read_text(encoding="ascii").splitlines()
            if line.strip() and not line.startswith("#")
        }
        return hashlib.sha256(path.read_bytes()).hexdigest() in digests
    except (OSError, ValueError):
        return False


def _publish(source: Path, destination: Path) -> bool:
    """Move *source* to *destination* only if *destination* does not exist."""
    try:
        os.link(source, destination)
    except FileExistsError:
        return False
    except OSError:
        # No hard links on this filesystem: fall back to a checked rename.
        if os.path.lexists(destination):
            return False
        os.rename(source, destination)
        return True
    source.unlink()
    return True


def _refresh_previous_seed(destination: Path, guidance: bytes) -> None:
    """Replace an unedited earlier seed without risking a concurrent edit.

    The destination is renamed aside and verified *after* the move, and the
    new copy is published exclusively, so a file saved or created between the
    first look and the replacement is restored or kept, never overwritten.
    """
    if not _is_previous_seed(destination):
        return
    file_descriptor, name = tempfile.mkstemp(
        prefix=f".{AGENTS_FILENAME}.", dir=destination.parent
    )
    temporary = Path(name)
    aside = destination.with_name(f"{temporary.name}.previous")
    try:
        with os.fdopen(file_descriptor, "wb") as temporary_file:
            temporary_file.write(guidance)
        os.chmod(temporary, 0o644)
        os.rename(destination, aside)
        if not _is_previous_seed(aside):
            # Changed after the first look: put the user's file back. If
            # something new took its place, keep both rather than lose either.
            _publish(aside, destination)
            return
        aside.unlink()
        _publish(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def seed_agents_on_chat_save(
    *, os_path: str, model: dict[str, Any], contents_manager: Any
) -> None:
    """Copy the Neurodesktop guidance beside a newly saved ``.chat`` file.

    The destination is created exclusively so simultaneous chat creations
    cannot overwrite each other or a project-authored ``AGENTS.md``. An
    existing file is replaced only when it is byte-identical to an earlier
    image revision, so outdated unedited seeds pick up current guidance. Seeding
    is deliberately fail-open: the chat remains usable if the image seed is
    unexpectedly unavailable or its workspace is not writable.
    """
    if model.get("type") != "file" or Path(os_path).suffix != ".chat":
        return

    destination = Path(os_path).parent / AGENTS_FILENAME
    try:
        guidance = AGENTS_SOURCE.read_bytes()
    except OSError as error:
        _warn(contents_manager, error)
        return

    file_descriptor: int | None = None
    created_destination = False
    try:
        file_descriptor = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o644,
        )
        created_destination = True
        with os.fdopen(file_descriptor, "wb") as destination_file:
            file_descriptor = None
            destination_file.write(guidance)
    except FileExistsError:
        try:
            _refresh_previous_seed(destination, guidance)
        except OSError as error:
            _warn(contents_manager, error)
        return
    except OSError as error:
        if file_descriptor is not None:
            os.close(file_descriptor)
        if created_destination:
            try:
                destination.unlink()
            except OSError:
                pass
        _warn(contents_manager, error)
