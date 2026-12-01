"""Small copies of shared images for the phone's file list (ticket 36).

The Files view drew each 44-point thumbnail from the full image: 175 KB
for a typical cover, more than 870 KB for one in ten and up to 6 MB, all
through ngrok, and again on every visit (879 image downloads in the log
by 2026-11-30, none reused). A thumbnail here is a JPEG at most THUMB_PX
on its longest side, about 15 KB, made once with macOS's built-in
``sips`` and kept on disk.

The cache key covers the file's real path, size, modification time and
the thumbnail size, so an edited image gets a new thumbnail and the old
one is simply never asked for again. ``prune`` drops thumbnails nobody
asked for in PRUNE_DAYS; every hit refreshes a thumbnail's time.

A file ``sips`` can't read (a damaged image) gets no thumbnail; the
router then serves the original, as before. Transparent pixels come out
white, since JPEG has no transparency.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import structlog

log = structlog.get_logger()

# Longest side in pixels. The phone shows 44 points (132 px at 3x) and
# crops to a square, so a 16:9 cover still has 144 px on its short side.
THUMB_PX = 256
JPEG_QUALITY = 70
# Images this small are served as they are: a thumbnail would not be
# smaller by much, and an upscaled icon would only look worse.
SMALL_IMAGE_BYTES = 48 * 1024
SIPS = "/usr/bin/sips"
SIPS_TIMEOUT_SECONDS = 20
# At most this many sips at once, so opening a big folder the first time
# can't hog the Mac's cores.
MAX_PARALLEL = 4
PRUNE_DAYS = 60


class Thumbnails:
    def __init__(
        self,
        cache_dir: Path,
        *,
        px: int = THUMB_PX,
        sips: str = SIPS,
        timeout: float = SIPS_TIMEOUT_SECONDS,
    ) -> None:
        self.cache_dir = cache_dir
        self.px = px
        self.sips = sips
        self.timeout = timeout
        self._slots = threading.BoundedSemaphore(MAX_PARALLEL)

    def _target(self, real: Path, st: os.stat_result) -> Path:
        key = hashlib.sha256(f"{real}\0{st.st_size}\0{st.st_mtime_ns}\0{self.px}".encode()).hexdigest()
        return self.cache_dir / key[:2] / f"{key}.jpg"

    def get(self, real: Path) -> Optional[Path]:
        """The thumbnail for ``real``, made now if needed. None when the
        original should be served instead (small, unreadable, or sips
        failed)."""
        try:
            st = real.stat()
        except OSError:
            return None
        if st.st_size <= SMALL_IMAGE_BYTES:
            return None
        target = self._target(real, st)
        if target.is_file():
            try:
                os.utime(target)  # keeps it through prune
            except OSError:
                pass
            return target
        return self._make(real, target)

    def _make(self, real: Path, target: Path) -> Optional[Path]:
        target.parent.mkdir(parents=True, exist_ok=True)
        # A private temp name, so two requests for the same image never
        # write into each other's file; the rename makes it appear whole.
        tmp = target.with_name(f".{target.stem}.{os.getpid()}.{threading.get_ident()}.jpg")
        args = [
            self.sips,
            "-s", "format", "jpeg",
            "-s", "formatOptions", str(JPEG_QUALITY),
            "-Z", str(self.px),
            str(real),
            "--out", str(tmp),
        ]  # fmt: skip
        with self._slots:
            try:
                done = subprocess.run(args, capture_output=True, timeout=self.timeout, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.warning("thumbs.failed", path=str(real), error=type(exc).__name__)
                tmp.unlink(missing_ok=True)
                return None
        if done.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            log.warning("thumbs.failed", path=str(real), returncode=done.returncode)
            tmp.unlink(missing_ok=True)
            return None
        try:
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            return None
        return target

    def prune(self, days: int = PRUNE_DAYS) -> int:
        """Delete thumbnails not asked for in ``days`` days, and temp files
        a crash left behind. Returns how many were deleted."""
        if not self.cache_dir.is_dir():
            return 0
        now = time.time()
        cutoff = now - days * 86400
        # A temp file younger than this may still be in the middle of a write.
        stale_tmp = now - 3600
        removed = 0
        for path in self.cache_dir.glob("*/*.jpg"):
            try:
                mtime = path.stat().st_mtime
                if mtime < (stale_tmp if path.name.startswith(".") else cutoff):
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
