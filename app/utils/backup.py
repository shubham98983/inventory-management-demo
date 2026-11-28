"""Database backup helper."""
import re
import shutil
from pathlib import Path

from flask import current_app


class InvalidBackupFilename(ValueError):
    """The requested backup filename is unsafe."""


def create_backup(filename):
    """Copy the SQLite database file into the backup directory."""
    if (
        not isinstance(filename, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", filename) is None
        or ".." in filename
    ):
        raise InvalidBackupFilename("Invalid backup filename")

    backup_dir = Path(current_app.config["BACKUP_DIR"]).resolve()
    target = (backup_dir / filename).resolve()
    if target == backup_dir or not target.is_relative_to(backup_dir):
        raise InvalidBackupFilename("Invalid backup filename")

    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(current_app.config["DATABASE"], target)
    return str(target)
