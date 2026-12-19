# SPDX-License-Identifier: MIT
# Copyright (c) 2026 ENERGYCODE
"""Background loading of every frame in a mission.

With an on-disk cache.

Each frame needs its LPI page (for coordinates) and its small thumbnail.
Both are cached under ``data/lpi`` (or ``$ORBITER_CACHE_DIR``)::

    data/lpi/frames/<frame_id>.json   parsed page
    (orbiter.lpi.FrameMetadata) data/lpi/thumbs/<frame_id>.jpg    LPI
    thumbnail, as downloaded

Files are written atomically, so an interrupted run never leaves a
partial one. The cache never expires: the archive is historical and does
not change. To force a fresh download, delete ``data/lpi`` or the files
of one frame. Frames that failed are not cached and are retried the next
time the app starts.

``DOWNLOAD_WORKERS`` threads share one rate limit, so request starts are
always at least ``REQUEST_DELAY_SECONDS`` apart.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import numpy as np
import requests
from PIL import Image

from orbiter.globe import MAX_TILE_PIXELS, GlobeImage, camera_of
from orbiter.lpi import (
    USER_AGENT,
    FrameMetadata,
    fetch_mission_frames,
    parse_frame_page,
)
from orbiter.urls import MISSIONS_NUM, ORBITER_URL, frame_url

REQUEST_DELAY_SECONDS = 0.25
DOWNLOAD_WORKERS = 3
# Stored at the largest size the globe may use; it downsizes per tile.
TILE_SIZE = (MAX_TILE_PIXELS, MAX_TILE_PIXELS)


def default_cache_dir() -> Path:
    """Return ``$ORBITER_CACHE_DIR`` if set.

    Else ``data/lpi`` in the cwd.
    """
    return Path(
        os.environ.get("ORBITER_CACHE_DIR", Path.cwd() / "data" / "lpi")
    )


def thumbnail_url(frame_id: str) -> str:
    """Return the URL of a frame's small LPI thumbnail.

    About 120 x 140 px.
    """
    return f"{ORBITER_URL}/images/thumb/{frame_id}.jpg"


def _texture(image_bytes: bytes) -> np.ndarray:
    """Decode image bytes into a grayscale uint8 array.

    Shrunk to fit ``TILE_SIZE``.
    """
    image = Image.open(BytesIO(image_bytes)).convert("L")
    image.thumbnail(TILE_SIZE, Image.Resampling.LANCZOS)
    return np.asarray(image, dtype=np.uint8)


def _new_session() -> requests.Session:
    """Create an HTTP session that sends the app's ``USER_AGENT``."""
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def _write_atomic(path: Path, data: bytes) -> None:
    """Write through a temporary file.

    An interrupted run never leaves a partial file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


class TileStore:
    """Read frame tiles from disk, downloading the missing ones.

    Safe to call from several threads: each thread gets its own HTTP
    session, and all threads share the rate limit.

    Parameters
    ----------
    cache_dir : Path
        Root of the cache (see the module docstring for layout).
    delay : float, default REQUEST_DELAY_SECONDS
        Minimum seconds between the starts of two requests.
    session_factory : callable, default _new_session
        Creates the HTTP session for each thread; tests replace it with
        a fake.
    """

    def __init__(
        self,
        cache_dir: Path,
        delay: float = REQUEST_DELAY_SECONDS,
        session_factory: Callable[[], requests.Session] = _new_session,
    ):
        self.cache_dir = Path(cache_dir)
        self.delay = delay
        self._session_factory = session_factory
        self._local = threading.local()
        self._rate_lock = threading.Lock()
        self._next_request = 0.0

    def _get(self, url: str) -> requests.Response:
        """GET a URL with this thread's session.

        After the shared rate-limit wait.

        Raises ``requests.HTTPError`` for error status codes.
        """
        with self._rate_lock:
            start = max(time.monotonic(), self._next_request)
            self._next_request = start + self.delay
        time.sleep(max(0.0, start - time.monotonic()))

        if not hasattr(self._local, "session"):
            self._local.session = self._session_factory()
        response = self._local.session.get(url, timeout=20)
        response.raise_for_status()
        return response

    def metadata(self, frame_id: str) -> FrameMetadata | None:
        """Return a frame's cached page metadata, downloading nothing.

        Returns
        -------
        FrameMetadata or None
            The parsed page, or ``None`` if it is not cached.

        Raises
        ------
        OSError
            If the cached file cannot be read.
        ValueError
            If it is corrupt.
        """
        path = self.cache_dir / "frames" / f"{frame_id}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def load(self, frame_id: str) -> GlobeImage:
        """Return a frame's tile.

        Downloading and caching what is missing.

        Makes up to two requests (page and thumbnail); none when both
        files are cached.

        Parameters
        ----------
        frame_id : str
            Numeric LPI frame ID.

        Returns
        -------
        GlobeImage
            The tile, with its texture reduced to at most ``TILE_SIZE``.

        Raises
        ------
        requests.RequestException
            On HTTP errors, timeouts or no connection.
        orbiter.lpi.LpiError
            If the page lacks coordinates or a preview.
        OSError
            If the cache cannot be read or written, or the image cannot
            be decoded.
        ValueError
            If a cached JSON file is corrupt (delete it to retry).
        """
        metadata_path = self.cache_dir / "frames" / f"{frame_id}.json"
        thumbnail_path = self.cache_dir / "thumbs" / f"{frame_id}.jpg"

        if metadata_path.exists():
            metadata = json.loads(metadata_path.read_text())
        else:
            page = self._get(frame_url(frame_id)).text
            metadata = parse_frame_page(frame_id, page)
            _write_atomic(metadata_path, json.dumps(metadata).encode())

        if thumbnail_path.exists():
            image_bytes = thumbnail_path.read_bytes()
        else:
            image_bytes = self._get(thumbnail_url(frame_id)).content
            _write_atomic(thumbnail_path, image_bytes)

        return GlobeImage(
            frame_id=frame_id,
            latitude=float(metadata["latitude"]),
            longitude=float(metadata["longitude"]),
            altitude_km=metadata.get("spacecraft_altitude_km"),
            texture=_texture(image_bytes),
            spacecraft_latitude=metadata.get("spacecraft_latitude"),
            spacecraft_longitude=metadata.get("spacecraft_longitude"),
            emission_angle=metadata.get("emission_angle"),
            camera=camera_of(str(metadata["image_url"])),
        )


@dataclass
class MissionProgress:
    """State of one mission's download.

    Attributes
    ----------
    total : int
        Frames listed for the mission; 0 until the list has arrived.
    failed : int
        Frames that could not be loaded; the rest of the mission still
        loads. They are retried when the app restarts.
    finished : bool
        True once every frame has been tried, or the listing failed.
    error : Exception or None
        Why the mission list could not be fetched; frames are not
        attempted then. ``None`` otherwise.
    tiles : dict of str to GlobeImage
        Loaded tiles by frame ID.
    """

    total: int = 0
    failed: int = 0
    finished: bool = False
    error: Exception | None = None
    tiles: dict[str, GlobeImage] = field(default_factory=dict)


class MissionLoader:
    """Load whole missions in background threads.

    Safe to poll from callbacks.

    Parameters
    ----------
    store : TileStore
        Where tiles are read from and cached.
    """

    def __init__(self, store: TileStore):
        self.store = store
        self._lock = threading.Lock()
        self._missions: dict[int, MissionProgress] = {}

    def start(self, mission: int) -> None:
        """Start loading a mission in the background and return at once.

        Does nothing if the mission is loading or loaded; a mission
        whose listing failed is started again.
        """
        with self._lock:
            current = self._missions.get(mission)
            # A failed mission listing may be retried; anything else
            # runs once.
            if current is not None and current.error is None:
                return
            self._missions[mission] = MissionProgress()
        threading.Thread(
            target=self._run, args=(mission,), daemon=True
        ).start()

    def progress(self, mission: int) -> MissionProgress:
        """Return a snapshot of a mission's progress.

        The snapshot has its own ``tiles`` dict, so later loads do not
        change it; the tiles themselves are shared and must not be
        modified. Unknown missions give an empty, unfinished
        :class:`MissionProgress`.
        """
        with self._lock:
            current = self._missions.get(mission, MissionProgress())
            return MissionProgress(
                total=current.total,
                failed=current.failed,
                finished=current.finished,
                error=current.error,
                tiles=dict(current.tiles),
            )

    def _run(self, mission: int) -> None:
        """Fetch the mission's frame list.

        Then load every frame into its progress.

        Runs in a background thread; a listing error is stored in the
        progress.
        """
        progress = self._missions[mission]
        try:
            frame_ids = fetch_mission_frames(mission)
        except (requests.RequestException, ValueError) as error:
            with self._lock:
                progress.error = error
                progress.finished = True
            return

        with self._lock:
            progress.total = len(frame_ids)

        def load(frame_id: str) -> None:
            """Load one frame into the progress.

            Counting it as failed on error.
            """
            try:
                tile = self.store.load(frame_id)
            except (requests.RequestException, ValueError, OSError):
                with self._lock:
                    progress.failed += 1
                return
            with self._lock:
                progress.tiles[frame_id] = tile

        with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as executor:
            list(executor.map(load, frame_ids))
        with self._lock:
            progress.finished = True


def download(missions: list[int], poll_seconds: float = 2.0) -> int:
    """Fill the disk cache for ``missions`` and print progress.

    Already cached frames are read from disk, so running it again is
    cheap. Live progress is only shown on a terminal; logs get one line
    per mission.

    Returns
    -------
    int
        The number of frames that could not be loaded (0 when all
        succeed).
    """
    loader = MissionLoader(TileStore(default_cache_dir()))
    live = sys.stdout.isatty()
    failed = 0
    for mission in missions:
        loader.start(mission)
        while not (progress := loader.progress(mission)).finished:
            if live:
                loaded, total = len(progress.tiles), progress.total or "…"
                print(
                    f"\rMission {mission}: {loaded}/{total}",
                    end="",
                    flush=True,
                )
            time.sleep(poll_seconds)
        prefix = "\r" if live else ""
        if progress.error is not None:
            print(
                f"{prefix}Mission {mission}: listing failed: {progress.error}"
            )
            failed += 1
            continue
        extra = f", {progress.failed} failed" if progress.failed else ""
        loaded, total = len(progress.tiles), progress.total
        print(f"{prefix}Mission {mission}: {loaded}/{total} frames{extra}")
        failed += progress.failed
    return failed


def main(argv: list[str] | None = None) -> int:
    """Run the command line ``python -m orbiter.catalog [MISSION ...]``.

    Without missions, all of them.
    """
    arguments = sys.argv[1:] if argv is None else argv
    missions = [int(argument) for argument in arguments] or list(
        range(1, MISSIONS_NUM + 1)
    )
    return 1 if download(missions) else 0


if __name__ == "__main__":
    raise SystemExit(main())
