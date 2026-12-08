"""Publish complete HAProxy list files without truncating the live copies."""
import fcntl
import os
import stat
import tempfile
from pathlib import Path


def camouflage_host_and_port(domain):
    """Split a camouflage URL the same way the panel always has.

    A value without a scheme keeps port 443. ``http://`` with no explicit port
    is port 80. A parse failure keeps port 443 rather than failing the update.
    """
    if not domain:
        return "", 443
    name = domain
    if name.startswith("https://"):
        name = name[8:]
    elif name.startswith("http://"):
        name = name[7:]
    if "/" in name:
        name = name.split("/", 1)[0]
    if ":" in name:
        name = name.split(":", 1)[0]

    port = 443
    try:
        hostport = domain.split("/")[2]
        if ":" in hostport:
            port = int(hostport.split(":", 1)[1])
        elif domain.startswith("http://"):
            port = 80
    except Exception:
        port = 443
    if not 1 <= port <= 65535:
        port = 443
    return name, port


def list_entry(value):
    """Return a single ACL token, or None when it would break the file format."""
    if not isinstance(value, str) or not value or any(char in value for char in ("\n", "\r", "\x00")):
        return None
    return value


def publish_lists(folder, build):
    """Build the documents while holding the lock, then install each atomically.

    Returns True when at least one file changed. A failure leaves the previous
    complete files in place.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".list-update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        documents = build()
        with tempfile.TemporaryDirectory(prefix=".list-set-", dir=folder) as stage:
            stage = Path(stage)
            changed = []
            for name, text in documents.items():
                target = folder / name
                data = text.encode("utf-8")
                try:
                    if target.read_bytes() == data:
                        continue
                    mode = stat.S_IMODE(target.stat().st_mode)
                    os.link(target, stage / (name + ".old"))
                except FileNotFoundError:
                    mode = 0o644
                with (stage / name).open("xb") as output:
                    os.fchmod(output.fileno(), mode)
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                changed.append(name)

            installed = []
            directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for name in changed:
                    os.replace(stage / name, folder / name)
                    installed.append(name)
                if installed:
                    os.fsync(directory)
            except OSError:
                for name in reversed(installed):
                    old = stage / (name + ".old")
                    if old.exists():
                        os.replace(old, folder / name)
                    else:
                        (folder / name).unlink()
                os.fsync(directory)
                raise
            finally:
                os.close(directory)
            return bool(installed)
