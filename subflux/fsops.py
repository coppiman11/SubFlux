"""Every change SubFlux makes to files goes through FileOps (SPEC §15).

FileOps enforces the safety rules in one place:

- DRY_RUN: changes to media, the collection output and /movies are logged
  and recorded as planned, never made. Temporary files under /config are
  still written, since analysis (extracting, syncing) needs them.
- Never overwrite an existing file or folder.
- Never write outside the allowed folders; never write to /subs (only to
  /subs-out, which is mapped separately).
- Never delete media: only subtitle and archive files, or anything in the
  work folder.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from subflux.config import Config

log = logging.getLogger("subflux.fsops")

DELETABLE_SUFFIXES = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".zip", ".rar", ".7z"}


class SafetyError(RuntimeError):
    """An operation would break a safety rule. Nothing was changed."""


class CopyFailed(RuntimeError):
    """rsync could not finish a copy. The message is shown on the dashboard."""


@dataclass
class PlannedChange:
    action: str
    path: str
    target: str | None = None

    def __str__(self) -> str:
        return f"{self.action} {self.path}" + (f" -> {self.target}" if self.target else "")


@dataclass
class FileOps:
    config: Config
    dry_run: bool = False
    planned: list[PlannedChange] = field(default_factory=list)

    @classmethod
    def from_config(cls, config: Config) -> "FileOps":
        return cls(config=config, dry_run=config.dry_run)

    # -- public operations -------------------------------------------------

    def mkdir(self, path: Path) -> None:
        """Create a folder (and missing parents). Existing folders are fine."""
        self._check_writable(path)
        if path.is_dir():
            return
        if self._skip("create folder", path):
            return
        path.mkdir(parents=True, exist_ok=True)

    def move(self, src: Path, dst: Path) -> None:
        """Move or rename a file or a whole folder. Never onto something existing."""
        self._check_writable(src)
        self._check_writable(dst)
        if not src.exists():
            raise SafetyError(f"cannot move {src}: it does not exist")
        if dst.exists():
            raise SafetyError(f"cannot move {src} to {dst}: destination already exists")
        if self._skip("move", src, dst):
            return
        os.rename(src, dst)  # same filesystem only: never copy-then-delete

    def write_text(self, path: Path, text: str) -> None:
        """Write a new UTF-8 text file. Fails if the file exists."""
        self._check_writable(path)
        if self._skip("write", path):
            return
        with open(path, "x", encoding="utf-8", newline="") as fh:
            fh.write(text)

    def copy_file(self, src: Path, dst: Path) -> None:
        """Copy a file unchanged. Fails if the destination exists."""
        self._check_writable(dst)
        if dst.exists():
            raise SafetyError(f"cannot copy to {dst}: it already exists")
        if self._skip("copy", src, dst):
            return
        with open(src, "rb") as fin, open(dst, "xb") as fout:
            shutil.copyfileobj(fin, fout)

    def delete_file(self, path: Path) -> None:
        """Delete a subtitle or archive file, or anything in the work folder."""
        self._check_writable(path)
        if not self._inside(path, self.config.work_dir):
            if path.suffix.lower() not in DELETABLE_SUFFIXES:
                raise SafetyError(f"refusing to delete {path}: not a subtitle or archive")
        if path.is_dir():
            raise SafetyError(f"refusing to delete folder {path}")
        if self._skip("delete", path):
            return
        path.unlink()

    def clear_work_dir(self) -> None:
        """Empty /config/work (after each processing unit). Always real."""
        work = self.config.work_dir
        if work.is_dir():
            for child in work.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()

    def rsync_folder(self, src: Path, dst: Path, tick, interval: float = 1.0) -> str:
        """Copy the contents of folder `src` into the existing folder `dst`
        (copy queue, SPEC §10). Only into /movies. Resumes an interrupted
        copy: files already there whole are skipped, a partly copied file is
        continued (--append-verify checks the part already there).

        `tick()` is called every `interval` seconds; when it returns False
        rsync is stopped and "stopped" is returned (pause, shutdown).
        Returns "done", or raises CopyFailed.
        """
        if not self._inside(dst, self.config.movies_dir):
            raise SafetyError(f"refusing to copy outside {self.config.movies_dir}: {dst}")
        self._check_writable(dst)
        if self._skip("copy folder", src, dst):
            return "done"
        umask = os.umask(0)
        os.umask(umask)
        cmd = ["rsync", "-rt", "--perms", f"--chmod=D{0o777 & ~umask:o},F{0o666 & ~umask:o}",
               "--append-verify", "--partial", f"{src}/", f"{dst}/"]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        stopped = False
        while True:
            try:
                proc.wait(timeout=interval)
                break
            except subprocess.TimeoutExpired:
                pass
            if not tick():
                stopped = True
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                break
        err = proc.stderr.read() if proc.stderr else ""
        if stopped:
            return "stopped"
        if proc.returncode != 0:
            raise CopyFailed(rsync_reason(err, proc.returncode))
        return "done"

    # -- rules -------------------------------------------------------------

    def _skip(self, action: str, path: Path, target: Path | None = None) -> bool:
        """In dry run, record and log the change instead of making it.

        Changes inside /config are always made.
        """
        if not self.dry_run or self._inside(path, self.config.config_dir):
            return False
        change = PlannedChange(action, str(path), str(target) if target else None)
        self.planned.append(change)
        log.info("DRY RUN, would %s", change)
        return True

    def _check_writable(self, path: Path) -> None:
        c = self.config
        if self._inside(path, c.subs_dir):
            raise SafetyError(f"refusing to write to the read-only collection: {path}")
        allowed = (c.media_dir, c.subs_out_dir, c.config_dir, c.movies_dir)
        if not any(self._inside(path, root) for root in allowed):
            raise SafetyError(f"refusing to write outside SubFlux's folders: {path}")

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        try:
            Path(os.path.abspath(path)).relative_to(os.path.abspath(root))
            return True
        except ValueError:
            return False


def rsync_reason(stderr: str, code: int) -> str:
    """rsync's error in plain words for the dashboard."""
    low = stderr.lower()
    if "no space left" in low:
        return "Not enough free space in Movies."
    if "permission denied" in low:
        return "Permission denied while writing to Movies."
    if "no such file or directory" in low:
        return "A file disappeared during the copy. Was the folder moved or renamed?"
    lines = [x.strip() for x in stderr.splitlines() if x.strip()]
    detail = next((x for x in reversed(lines) if not x.startswith("rsync error")), lines[-1] if lines else "")
    return f"rsync stopped with error {code}" + (f": {detail}" if detail else ".")
