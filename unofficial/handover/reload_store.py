"""Box preference for the resident service, separate from root recovery state."""

import logging
import os
import re
import stat
import tempfile
from pathlib import Path

DIRECTORY = Path("/var/lib/plus4-box")


class Preference:
    def __init__(self, directory, profile, setting="reload"):
        # systemd owns the parent and creates this private StateDirectory.
        info = directory.lstat()
        if (
            setting not in ("reload", "tag-boot", "tag-insert")
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or not re.fullmatch("[0-9a-f]{64}", profile)
        ):
            raise ValueError("Invalid Box preference directory or commission")
        self.path = directory / (profile + "." + setting)
        self.saved = None

    def read(self):
        self.saved = None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError:
            pass
        else:
            try:
                info = os.fstat(fd)
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_nlink == 1
                    and info.st_size == 2
                ):
                    value = os.read(fd, 3)
                    if value in (b"0\n", b"1\n"):
                        self.saved = value == b"1\n"
                        return self.saved
            finally:
                os.close(fd)
        logging.getLogger(__name__).warning(
            "Invalid Box preference, disabling %s", self.path.suffix
        )
        return False

    def write(self, enabled):
        if self.saved is enabled:
            return
        # After any failure the next request must flush the preference again,
        # even if the desired state matches the previous in-memory setting.
        self.saved = None
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
            name = handle.name
            try:
                handle.write(b"1\n" if enabled else b"0\n")
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(name, self.path)
            except OSError:
                os.unlink(name)
                raise
        fd = os.open(self.path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.saved = enabled
