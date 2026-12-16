import os
from unittest.mock import Mock, patch

import deezer
import httpx2
import pytest
from Cryptodome.Cipher import Blowfish
from util import arun

from streamrip.client.deezer import DeezerClient
from streamrip.client.downloadable import DeezerDownloadable
from streamrip.config import Config
from streamrip.exceptions import NonStreamableError


@pytest.fixture(scope="session")
def deezer_client():
    """Integration test fixture - requires DEEZER_ARL environment variable"""
    config = Config.defaults()
    config.session.deezer.arl = os.environ.get("DEEZER_ARL", "")
    config.session.deezer.quality = 2  # FLAC
    config.session.deezer.lower_quality_if_not_available = True
    client = DeezerClient(config)
    arun(client.login())

    yield client

    arun(client.session.aclose())


@pytest.fixture
def mock_deezer_client():
    """Unit test fixture - mocked client for fast testing"""
    config = Config.defaults()
    config.session.deezer.arl = "test_arl"
    config.session.deezer.quality = 2
    config.session.deezer.lower_quality_if_not_available = True

    client = DeezerClient(config)
    client.client = Mock()
    client.client.gw = Mock()
    client.session = Mock()

    return client


# ===== UNIT TESTS =====


def test_deezer_fallback_logic_with_mock_data(mock_deezer_client):
    """Unit test: fallback logic works with mocked track data"""
    # Mock track info where FLAC is unavailable but MP3_320 is available
    # quality_map: [(9, "MP3_128"), (3, "MP3_320"), (1, "FLAC")]  # noqa: ERA001
    # So FILESIZE_MP3_128 = quality 0, FILESIZE_MP3_320 = quality 1, FILESIZE_FLAC = quality 2
    mock_track_info = {
        "FILESIZE_FLAC": 0,  # FLAC unavailable (quality 2)
        "FILESIZE_MP3_320": 5000000,  # MP3_320 available (quality 1)
        "FILESIZE_MP3_128": 2000000,  # MP3_128 available (quality 0)
        "TRACK_TOKEN": "test_token",
    }

    # Mock the client methods
    mock_deezer_client.client.gw.get_track.return_value = mock_track_info
    mock_deezer_client.client.get_track_url.return_value = "https://test.mp3"

    # Test fallback behavior
    with patch.object(mock_deezer_client, "get_session"):
        downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

        # Should have fallen back to quality 1 (MP3_320) since FLAC is unavailable
        assert downloadable.quality == 1


def test_deezer_no_fallback_when_quality_available(mock_deezer_client):
    """Unit test: no fallback when requested quality is available"""
    # Mock track info where FLAC is available
    # quality_map: [(9, "MP3_128"), (3, "MP3_320"), (1, "FLAC")]  # noqa: ERA001
    mock_track_info = {
        "FILESIZE_FLAC": 25000000,  # FLAC available (quality 2)
        "FILESIZE_MP3_320": 5000000,  # MP3_320 available (quality 1)
        "FILESIZE_MP3_128": 2000000,  # MP3_128 available (quality 0)
        "TRACK_TOKEN": "test_token",
    }

    mock_deezer_client.client.gw.get_track.return_value = mock_track_info
    mock_deezer_client.client.get_track_url.return_value = "https://test.flac"

    with patch.object(mock_deezer_client, "get_session"):
        downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

        # Should use requested quality 2 (FLAC)
        assert downloadable.quality == 2


def test_deezer_fallback_to_lowest_available_quality(mock_deezer_client):
    """Unit test: fallback walks down quality list until finding available quality"""
    # Mock track info where only MP3_128 is available
    # quality_map: [(9, "MP3_128"), (3, "MP3_320"), (1, "FLAC")]  # noqa: ERA001
    mock_track_info = {
        "FILESIZE_FLAC": 0,  # FLAC unavailable (quality 2)
        "FILESIZE_MP3_320": 0,  # MP3_320 unavailable (quality 1)
        "FILESIZE_MP3_128": 2000000,  # MP3_128 available (quality 0)
        "TRACK_TOKEN": "test_token",
    }

    mock_deezer_client.client.gw.get_track.return_value = mock_track_info
    mock_deezer_client.client.get_track_url.return_value = "https://test.mp3"

    with patch.object(mock_deezer_client, "get_session"):
        downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

        # Should have fallen back to quality 0 (MP3_128) since higher qualities unavailable
        assert downloadable.quality == 0


def test_deezer_no_url_raises_instead_of_building_legacy_cdn_url(mock_deezer_client):
    """Unit test: no URL raises instead of building a retired-CDN URL."""
    mock_track_info = {
        "FILESIZE_FLAC": 25000000,
        "FILESIZE_MP3_320": 5000000,
        "FILESIZE_MP3_128": 2000000,
        "TRACK_TOKEN": "test_token",
        "MD5_ORIGIN": "abc123def456abc123def456abc12345",
        "MEDIA_VERSION": "1",
    }

    mock_deezer_client.client.gw.get_track.return_value = mock_track_info
    mock_deezer_client.client.get_track_url.return_value = None

    with patch.object(mock_deezer_client, "get_session"):
        with pytest.raises(NonStreamableError) as excinfo:
            arun(mock_deezer_client.get_downloadable("123", quality=2))

    assert "no download URL" in str(excinfo.value)


def test_deezer_no_url_follows_fallback_track(mock_deezer_client):
    """Unit test: a delisted track is recovered through FALLBACK.SNG_ID."""

    def gw_get_track(track_id):
        if track_id == "123":
            return {
                "FILESIZE_FLAC": 0,
                "FILESIZE_MP3_320": 0,
                "FILESIZE_MP3_128": 0,
                "TRACK_TOKEN": "token_123",
                "FALLBACK": {"SNG_ID": "456"},
            }
        return {
            "FILESIZE_FLAC": 25000000,
            "FILESIZE_MP3_320": 5000000,
            "FILESIZE_MP3_128": 2000000,
            "TRACK_TOKEN": "token_456",
        }

    mock_deezer_client.client.gw.get_track.side_effect = gw_get_track
    mock_deezer_client.client.get_track_url.side_effect = lambda token, fmt: (
        None if token == "token_123" else "https://test.flac"
    )

    with patch.object(mock_deezer_client, "get_session"):
        downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

    # id must follow the served track (it derives the Blowfish key).
    assert downloadable.id == "456"
    assert downloadable.quality == 2


def test_deezer_fallback_is_not_followed_twice(mock_deezer_client):
    """Unit test: a dead fallback raises instead of recursing again."""
    mock_deezer_client.client.gw.get_track.return_value = {
        "FILESIZE_FLAC": 25000000,
        "FILESIZE_MP3_320": 5000000,
        "FILESIZE_MP3_128": 2000000,
        "TRACK_TOKEN": "test_token",
        "FALLBACK": {"SNG_ID": "456"},
    }
    mock_deezer_client.client.get_track_url.return_value = None

    with patch.object(mock_deezer_client, "get_session"):
        with pytest.raises(NonStreamableError, match="no download URL"):
            arun(mock_deezer_client.get_downloadable("123", quality=2))

    assert mock_deezer_client.client.gw.get_track.call_count == 2


def test_deezer_geoblocked_fallback_uses_requested_quality(mock_deezer_client):
    """Unit test: a geoblocked track's fallback is fetched as FLAC, not MP3_128."""

    def gw_get_track(track_id):
        if track_id == "123":
            return {
                "FILESIZE_FLAC": 0,
                "FILESIZE_MP3_320": 0,
                "FILESIZE_MP3_128": 2000000,
                "TRACK_TOKEN": "token_123",
                "FALLBACK": {"SNG_ID": "456"},
            }
        return {
            "FILESIZE_FLAC": 25000000,
            "FILESIZE_MP3_320": 5000000,
            "FILESIZE_MP3_128": 2000000,
            "TRACK_TOKEN": "token_456",
        }

    def get_track_url(token, fmt):
        if token == "token_123":
            raise deezer.WrongGeolocation("US")
        return "https://test.flac"

    mock_deezer_client.client.gw.get_track.side_effect = gw_get_track
    mock_deezer_client.client.get_track_url.side_effect = get_track_url

    with patch.object(mock_deezer_client, "get_session"):
        downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

    assert downloadable.id == "456"
    assert downloadable.quality == 2
    assert downloadable.extension == "flac"


def test_deezer_no_url_retries_once(mock_deezer_client):
    """Unit test: a transient missing URL recovers on one retry."""
    mock_deezer_client.client.gw.get_track.return_value = {
        "FILESIZE_FLAC": 25000000,
        "FILESIZE_MP3_320": 5000000,
        "FILESIZE_MP3_128": 2000000,
        "TRACK_TOKEN": "test_token",
    }
    mock_deezer_client.client.get_track_url.side_effect = [None, "https://test.flac"]

    with patch.object(mock_deezer_client, "get_session"):
        downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

    assert downloadable.quality == 2
    assert downloadable.extension == "flac"


def test_deezer_no_fallback_when_disabled(mock_deezer_client):
    """Unit test: no fallback when lower_quality_if_not_available is False"""
    # Disable fallback
    mock_deezer_client.config.lower_quality_if_not_available = False

    # Mock track info where FLAC is unavailable
    # quality_map: [(9, "MP3_128"), (3, "MP3_320"), (1, "FLAC")]  # noqa: ERA001
    mock_track_info = {
        "FILESIZE_FLAC": 0,  # FLAC unavailable (quality 2)
        "FILESIZE_MP3_320": 5000000,  # MP3_320 available (quality 1)
        "FILESIZE_MP3_128": 2000000,  # MP3_128 available (quality 0)
        "TRACK_TOKEN": "test_url",
    }

    mock_deezer_client.client.gw.get_track.return_value = mock_track_info
    mock_deezer_client.client.get_track_url.return_value = "https://test.mp3"

    # Should raise an error when requested quality is unavailable and fallback is disabled
    with patch.object(mock_deezer_client, "get_session"):
        with pytest.raises(
            NonStreamableError,
            match="The requested quality 2 is not available and fallback is disabled",
        ):
            arun(mock_deezer_client.get_downloadable("123", quality=2))


def test_deezer_gw_error_becomes_non_streamable(mock_deezer_client):
    """Unit test: a GW error for a bad track id must not crash resolve()."""
    mock_deezer_client.client.gw.get_track.side_effect = Exception("No song data")

    with pytest.raises(NonStreamableError):
        arun(mock_deezer_client.get_downloadable("999999999", quality=2))


def test_deezer_all_zero_sizes_become_non_streamable(mock_deezer_client):
    """Unit test: no files at any quality and no fallback fails clearly."""
    mock_deezer_client.client.gw.get_track.return_value = {
        "FILESIZE_FLAC": 0,
        "FILESIZE_MP3_320": 0,
        "FILESIZE_MP3_128": 0,
        "TRACK_TOKEN": "test_token",
    }

    with pytest.raises(NonStreamableError, match="no downloadable files"):
        arun(mock_deezer_client.get_downloadable("123", quality=2))

    mock_deezer_client.client.get_track_url.assert_not_called()


def test_deezer_playlist_tracks_are_paginated(mock_deezer_client):
    """Unit test: pages of 100 are fetched until the playlist is complete."""
    mock_deezer_client.client.api.get_playlist.return_value = {
        "id": "9",
        "title": "big",
    }

    def tracks_page(item_id, index=0, limit=100):
        assert limit == 100
        if index == 0:
            return {"total": 150, "data": [{"id": i} for i in range(100)]}
        return {"total": 150, "data": [{"id": i} for i in range(100, 150)]}

    mock_deezer_client.client.api.get_playlist_tracks.side_effect = tracks_page

    playlist = arun(mock_deezer_client.get_playlist("9"))

    assert len(playlist["tracks"]) == 150
    assert playlist["track_total"] == 150


def test_deezer_editorial_search_uses_genre_zero(mock_deezer_client):
    """Unit test: selection name is not passed as the genre argument."""
    mock_deezer_client.client.api.get_editorial_releases.return_value = {
        "data": [{"id": 1}]
    }

    pages = arun(mock_deezer_client.search("featured", "", limit=5))

    assert pages == [{"data": [{"id": 1}]}]
    mock_deezer_client.client.api.get_editorial_releases.assert_called_once_with(
        0, index=0, limit=5
    )


def test_deezer_search_with_total_but_no_data_is_empty(mock_deezer_client):
    """Unit test: Deezer can return total > 0 with data == []."""
    mock_deezer_client.client.api.search_track.return_value = {"total": 285, "data": []}

    assert arun(mock_deezer_client.search("track", "daft punk")) == []


def test_deezer_metadata_errors_become_non_streamable(mock_deezer_client):
    """Unit test: deezer-py errors (e.g. bad id) must not crash resolve()."""
    mock_deezer_client.client.api.get_album.side_effect = Exception("no data")
    mock_deezer_client.client.api.get_playlist.side_effect = Exception("no data")
    mock_deezer_client.client.api.get_artist.side_effect = Exception("no data")

    for media_type in ("album", "playlist", "artist"):
        with pytest.raises(NonStreamableError):
            arun(mock_deezer_client.get_metadata("999999999", media_type))


def test_deezer_quality_above_max_is_clamped(mock_deezer_client):
    """Unit test: quality 3/4 (allowed by CLI) must not index past FLAC."""
    mock_deezer_client.client.gw.get_track.return_value = {
        "FILESIZE_FLAC": 25000000,
        "FILESIZE_MP3_320": 5000000,
        "FILESIZE_MP3_128": 2000000,
        "TRACK_TOKEN": "test_token",
    }
    mock_deezer_client.client.get_track_url.return_value = "https://test.flac"

    downloadable = arun(mock_deezer_client.get_downloadable("123", quality=4))

    assert downloadable.quality == 2


def _downloadable_with_content(url, content, requests_seen):
    def handler(request):
        requests_seen.append(request.url)
        return httpx2.Response(200, content=content)

    session = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    info = {
        "url": url,
        "quality": 1,
        "quality_to_size": [0, len(content), 0],
        "id": "123",
    }
    return DeezerDownloadable(session, info)


def test_deezer_plain_download_makes_one_request(tmp_path):
    """Unit test: plain files are streamed from the open response, not re-fetched."""
    content = b"x" * 30000
    requests_seen = []
    dl = _downloadable_with_content(
        "https://example.com/song.mp3", content, requests_seen
    )
    path = str(tmp_path / "song.mp3")

    arun(dl._download(path, lambda n: None))

    assert len(requests_seen) == 1
    assert open(path, "rb").read() == content


def test_deezer_encrypted_download_roundtrips(tmp_path):
    """Unit test: striped Blowfish decryption restores the plain file."""
    plain = bytes(i % 251 for i in range(10000))
    key = DeezerDownloadable._generate_blowfish_key("123")
    encrypted = bytearray(plain)
    for start in range(0, len(plain), 6144):
        stripe = plain[start : start + 2048]
        encrypted[start : start + len(stripe)] = Blowfish.new(
            key, Blowfish.MODE_CBC, b"\x00\x01\x02\x03\x04\x05\x06\x07"
        ).encrypt(stripe)

    requests_seen = []
    dl = _downloadable_with_content(
        "https://media.deezer.com/song.flac", bytes(encrypted), requests_seen
    )
    dl.quality = 2
    path = str(tmp_path / "song.flac")

    arun(dl._download(path, lambda n: None))

    assert len(requests_seen) == 1
    assert open(path, "rb").read() == plain


# ===== INTEGRATION TEST =====


@pytest.mark.skipif(
    "DEEZER_ARL" not in os.environ, reason="Deezer ARL not found in env."
)
def test_deezer_fallback_actually_occurred(deezer_client):
    """Integration test: verify fallback works with real track 77874822"""
    # We know track 77874822 doesn't have FLAC available, so test fallback scenario
    downloadable = arun(deezer_client.get_downloadable("77874822", quality=2))

    # Since we requested FLAC (quality=2) but it's not available,
    # we should have fallen back to the next available quality (1 = MP3_320)
    assert downloadable.quality == 1, (
        "Should have fallen back to MP3_320 when FLAC unavailable"
    )
    print("Fallback occurred: FLAC unavailable, fell back to MP3_320")

    # Verify the URL is actually accessible and working
    assert downloadable.url.startswith("https://")
    assert downloadable._size > 0, "Downloadable should have a valid file size"
    assert downloadable.extension == "mp3", "MP3_320 should have .mp3 extension"
