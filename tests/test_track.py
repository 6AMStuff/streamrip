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


def _deezer_track_resp(track_id, title, album_title):
    return {
        "id": track_id,
        "isrc": "X",
        "title": title,
        "explicit_lyrics": False,
        "track_position": 3,
        "disk_number": 1,
        "contributors": [{"name": "A", "type": "artist"}],
        "album": {
            "id": 100 + track_id,
            "title": album_title,
            "release_date": "2020-01-01",
            "track_total": 9,
            "tracks": [{"disk_number": 1}],
            "genres": {"data": []},
            "contributors": [{"name": "A", "type": "artist"}],
            "cover_xl": "http://x/xl",
            "cover_big": "http://x/b",
            "cover_medium": "http://x/m",
            "cover_small": "http://x/s",
        },
    }


class _FakeDownloadable:
    def __init__(self, id, quality):
        self.id = id
        self.quality = quality
        self.extension = "mp3"
        self.url = "https://example.com/song.mp3"
        self.source = "deezer"


class _FallbackClient:
    source = "deezer"
    session = Mock()

    async def get_metadata(self, item_id, media_type):
        if str(item_id) == "456":
            return _deezer_track_resp(456, "Fallback Song", "Fallback Album")
        return _deezer_track_resp(1, "Original Song", "Original Album")

    async def get_downloadable(self, item_id, quality):
        return _FakeDownloadable("456", quality=1)


def test_pending_track_rebuilds_metadata_for_fallback(tmp_path):
    """Album-context tracks served from FALLBACK get the fallback's metadata."""
    from streamrip.media.track import PendingTrack
    from streamrip.metadata import AlbumMetadata

    cfg = Config.defaults()
    cfg.session.downloads.folder = str(tmp_path)
    cfg.session.artwork.embed = False
    cfg.session.artwork.save_artwork = False
    album = AlbumMetadata.from_track_resp(
        _deezer_track_resp(1, "Original Song", "Original Album"), "deezer"
    )
    pending = PendingTrack(
        "1",
        album=album,
        client=_FallbackClient(),
        config=cfg,
        folder=str(tmp_path),
        db=db.Database(db.Dummy(), db.Dummy()),
        cover_path=None,
    )

    track = arun(pending.resolve())

    assert track is not None
    assert track.meta.title == "Fallback Song"
    assert track.meta.album.album == "Fallback Album"
    assert track.meta.info.quality == 1
    assert track.folder == str(tmp_path)
