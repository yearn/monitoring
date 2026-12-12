"""Track detached child process groups so a terminating script can stop them.

A CLI agent runs as the leader of its own process group, so signals sent to the
script's group don't reach it, and the ``finally`` that normally kills it can't
run while the script is stuck waiting on a worker thread. ``utils.runner`` kills
everything registered here when the script receives SIGTERM.
"""

import os
import signal
from pathlib import Path

_registered_groups: set[int] = set()


def kill_process_group(pgid: int) -> None:
    """SIGKILL ``pgid`` and every process that still shares its session.

    ``os.killpg`` only reaches the leader's process group. A shell with job
    control moves a background command into a new group while keeping the
    session, and that child then survives the leader. The session id of a
    process started with ``start_new_session`` is the leader's pid.

    Args:
        pgid: Process group id, which is also the session id for those leaders.
    """
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    _kill_session(pgid)


def _kill_session(sid: int) -> None:
    """SIGKILL every live process whose session id is ``sid``."""
    proc = Path("/proc")
    if sid <= 1 or not proc.is_dir():
        return
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] == "Z" or int(fields[3]) != sid:
                continue
            os.kill(int(entry.name), signal.SIGKILL)
        except FileNotFoundError, ProcessLookupError, IndexError, ValueError, OSError:
            continue


def register_process_group(pgid: int) -> None:
    """Mark ``pgid`` to be killed if this script is terminated."""
    _registered_groups.add(pgid)


def unregister_process_group(pgid: int) -> None:
    """Forget ``pgid`` once it has been cleaned up."""
    _registered_groups.discard(pgid)


def kill_registered_process_groups() -> None:
    """SIGKILL every process group that is still registered."""
    for pgid in list(_registered_groups):
        kill_process_group(pgid)
