"""Archive helpers."""

import subprocess


def checksum(path):
    """Safe: argv list, no shell."""
    return subprocess.run(["sha256sum", path], check=True, capture_output=True)


def compress(name):
    """Compress a stored file into the archive directory."""
    return subprocess.run(f"tar -czf /srv/archive/{name}.tgz {name}", shell=True, check=True)
