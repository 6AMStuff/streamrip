import asyncio
import os
import shutil
from unittest.mock import Mock

import pytest
from util import arun

import streamrip.db as db
from streamrip.client.downloadable import Downloadable
from streamrip.client.qobuz import QobuzClient
from streamrip.config import Config
from streamrip.exceptions import NonStreamableError
from streamrip.media.album import Album
from streamrip.media.track import PendingSingle, Track


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ,
    reason="Qobuz credentials not found in env.",
)
def test_pending_resolve(qobuz_client: QobuzClient):
    qobuz_client.config.session.downloads.folder = "./tests"
    p = PendingSingle(
        "19512574",
        qobuz_client,
        qobuz_client.config,
        db.Database(db.Dummy(), db.Dummy()),
    )
    t = arun(p.resolve())
    dir = "tests/tests/Fleetwood Mac - Rumours (1977) [FLAC] [24B-96kHz]"
    assert os.path.isdir(dir)
    assert os.path.isfile(os.path.join(dir, "cover.jpg"))
    assert os.path.isfile(t.cover_path)
    assert isinstance(t, Track)
    assert isinstance(t.downloadable, Downloadable)
    assert t.cover_path is not None
    shutil.rmtree(dir)


class _DelistedClient:
    source = "deezer"
    session = Mock()

    async def get_metadata(self, item_id, media_type):
        return {
            "id": 1,
            "isrc": "X",
            "title": "T",
            "explicit_lyrics": False,
            "track_position": 1,
            "disk_number": 1,
            "contributors": [{"name": "A", "type": "artist"}],
            "album": {
                "id": 9,
                "title": "AL",
                "release_date": "2020-01-01",
                "cover_xl": "http://x/xl",
                "cover_big": "http://x/b",
                "cover_medium": "http://x/m",
                "cover_small": "http://x/s",
            },
        }

    async def get_downloadable(self, item_id, quality):
        raise NonStreamableError("no url (delisted)")


def test_pending_single_delisted_track_resolves_to_none(tmp_path, monkeypatch):
    """A delisted single must resolve to None, not crash the whole resolve gather."""
    cfg = Config.defaults()
    cfg.session.downloads.folder = str(tmp_path)

    async def fake_cover(self, covers, folder):
        return None

    monkeypatch.setattr(PendingSingle, "_download_cover", fake_cover)
    p = PendingSingle(
        "1",
        _DelistedClient(),
        cfg,
        db.Database(db.Dummy(), db.Dummy()),
    )

    assert arun(p.resolve()) is None


def test_album_download_bounds_concurrent_resolves():
    """Album rip must not resolve every track at once (rate-limit/quota hangs)."""
    active = 0
    peak = 0
    resolved = 0

    class FakePending:
        async def resolve(self):
            nonlocal active, peak, resolved
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            resolved += 1
            return None

    album = Album(
        meta=Mock(),
        tracks=[FakePending() for _ in range(45)],
        config=Config.defaults(),
        folder="",
        db=db.Database(db.Dummy(), db.Dummy()),
    )

    arun(album.download())

    assert resolved == 45
    assert peak <= 20
