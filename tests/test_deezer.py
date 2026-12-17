import os
from unittest.mock import AsyncMock, Mock, patch

import deezer
import httpx2
import pytest
import requests
from Cryptodome.Cipher import Blowfish
from util import arun

from streamrip.client.deezer import DeezerClient
from streamrip.client.downloadable import DeezerDownloadable
from streamrip.config import Config
from streamrip.exceptions import NonStreamableError
from streamrip.metadata import SearchResults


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
    mock_deezer_client.client.gw.get_track.side_effect = requests.ConnectionError(
        "No song data"
    )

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
    """Unit test: genre id 0 is passed, not the selection name.

    The empty-query default uses the selection feed because the
    releases endpoint returns no data for any genre.
    """
    mock_deezer_client.client.api.get_editorial_selection.return_value = {
        "data": [{"id": 1}]
    }

    pages = arun(mock_deezer_client.search("featured", "", limit=5))

    assert pages == [{"data": [{"id": 1}]}]
    mock_deezer_client.client.api.get_editorial_selection.assert_called_once_with(
        0, index=0, limit=10
    )


def test_deezer_search_with_total_but_no_data_is_empty(mock_deezer_client):
    """Unit test: Deezer can return total > 0 with data == []."""
    mock_deezer_client.client.api.search_track.return_value = {"total": 285, "data": []}

    assert arun(mock_deezer_client.search("track", "daft punk")) == []


def test_deezer_metadata_errors_become_non_streamable(mock_deezer_client):
    """Unit test: deezer-py errors (e.g. bad id) must not crash resolve()."""
    mock_deezer_client.client.api.get_album.side_effect = requests.ConnectionError(
        "no data"
    )
    mock_deezer_client.client.api.get_playlist.side_effect = requests.ConnectionError(
        "no data"
    )
    mock_deezer_client.client.api.get_artist.side_effect = requests.ConnectionError(
        "no data"
    )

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


def test_deezer_small_plain_download_roundtrips(tmp_path):
    content = bytes(i % 251 for i in range(5000))
    requests_seen = []
    dl = _downloadable_with_content(
        "https://example.com/song.mp3", content, requests_seen
    )
    path = str(tmp_path / "song.mp3")

    arun(dl._download(path, lambda n: None))

    assert len(requests_seen) == 1
    assert open(path, "rb").read() == content


def test_deezer_small_html_error_body_is_rejected(tmp_path):
    dl = _downloadable_with_content(
        "https://example.com/song.mp3", b"<html>404 not found</html>", []
    )

    with pytest.raises(NonStreamableError, match="File not found"):
        arun(dl._download(str(tmp_path / "song.mp3"), lambda n: None))


def test_deezer_small_json_error_body_is_rejected(tmp_path):
    dl = _downloadable_with_content(
        "https://example.com/song.mp3",
        b'{"error": 123, "message": "track unavailable"}',
        [],
    )

    with pytest.raises(NonStreamableError, match="track unavailable"):
        arun(dl._download(str(tmp_path / "song.mp3"), lambda n: None))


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


def _gw_track(**overrides):
    info = {
        "FILESIZE_FLAC": 25000000,
        "FILESIZE_MP3_320": 5000000,
        "FILESIZE_MP3_128": 2000000,
        "TRACK_TOKEN": "test_token",
    }
    info.update(overrides)
    return info


def test_deezer_unknown_media_type_is_non_streamable(mock_deezer_client):
    """Unit test: label/video/etc must not crash resolve with a generic Exception."""
    for media_type in ("label", "video", "podcast", "show", "user", ""):
        with pytest.raises(NonStreamableError):
            arun(mock_deezer_client.get_metadata("123", media_type))


def test_deezer_wrong_license_falls_back_to_lower_quality(mock_deezer_client):
    """Unit test: no HiFi license + quality fallback enabled means MP3_320, not failure."""
    mock_deezer_client.client.gw.get_track.return_value = _gw_track()

    def get_url(token, fmt):
        if fmt == "FLAC":
            raise deezer.WrongLicense(fmt)
        return "https://test.mp3"

    mock_deezer_client.client.get_track_url.side_effect = get_url

    downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

    assert downloadable.quality == 1
    assert downloadable.extension == "mp3"


def test_deezer_wrong_license_raises_when_fallback_disabled(mock_deezer_client):
    """Unit test: license failure respects lower_quality_if_not_available=False."""
    mock_deezer_client.config.lower_quality_if_not_available = False
    mock_deezer_client.client.gw.get_track.return_value = _gw_track()
    mock_deezer_client.client.get_track_url.side_effect = deezer.WrongLicense("FLAC")

    with pytest.raises(NonStreamableError, match="subscription"):
        arun(mock_deezer_client.get_downloadable("123", quality=2))


def test_deezer_generic_deezer_error_becomes_non_streamable(mock_deezer_client):
    """Unit test: non-license/geo DeezerErrors must not crash resolve."""
    mock_deezer_client.client.gw.get_track.return_value = _gw_track()
    mock_deezer_client.client.get_track_url.side_effect = deezer.DeezerError("boom")

    with pytest.raises(NonStreamableError):
        arun(mock_deezer_client.get_downloadable("123", quality=2))


def test_deezer_generic_error_follows_fallback_track(mock_deezer_client):
    """Unit test: a generic media error on the original recovers via FALLBACK."""

    def get_track(track_id):
        if track_id == "123":
            return _gw_track(FALLBACK={"SNG_ID": "456"})
        return _gw_track()

    def get_url(token, fmt):
        raise deezer.DeezerError("boom")

    mock_deezer_client.client.gw.get_track.side_effect = get_track
    mock_deezer_client.client.get_track_url.side_effect = get_url
    # Fallback attempt must also not crash with a raw DeezerError.
    with pytest.raises(NonStreamableError):
        arun(mock_deezer_client.get_downloadable("123", quality=2))


def test_deezer_connection_error_becomes_non_streamable(mock_deezer_client):
    """Unit test: transport failures from get_track_url become NonStreamableError."""
    mock_deezer_client.client.gw.get_track.return_value = _gw_track()
    mock_deezer_client.client.get_track_url.side_effect = requests.ConnectionError(
        "boom"
    )

    with pytest.raises(NonStreamableError):
        arun(mock_deezer_client.get_downloadable("123", quality=2))


def test_deezer_fallback_track_tried_when_quality_fallback_disabled(
    mock_deezer_client,
):
    """Unit test: exact quality missing on original but present on FALLBACK track."""
    mock_deezer_client.config.lower_quality_if_not_available = False

    def get_track(track_id):
        if track_id == "123":
            return _gw_track(
                FILESIZE_FLAC=0,
                FALLBACK={"SNG_ID": "456"},
            )
        return _gw_track()

    mock_deezer_client.client.gw.get_track.side_effect = get_track
    mock_deezer_client.client.get_track_url.return_value = "https://test.flac"

    downloadable = arun(mock_deezer_client.get_downloadable("123", quality=2))

    assert downloadable.id == "456"
    assert downloadable.quality == 2


def test_deezer_search_paginates_beyond_100(mock_deezer_client):
    """Unit test: limit=250 must page through the API cap of 100 instead of truncating."""

    def search_page(query, index=0, limit=25):
        n = min(100, 250 - index)
        return {
            "total": 250,
            "data": [{"id": index + i} for i in range(n)],
        }

    mock_deezer_client.client.api.search_track.side_effect = search_page

    pages = arun(mock_deezer_client.search("track", "x", limit=250))

    assert len(pages) == 1
    assert len(pages[0]["data"]) == 250
    assert pages[0]["data"][0]["id"] == 0
    assert pages[0]["data"][-1]["id"] == 249


def test_deezer_search_unsupported_media_type_is_non_streamable(mock_deezer_client):
    """Unit test: search types with no summary/client support fail cleanly."""
    for media_type in ("label", "user", "radio", "bogus"):
        with pytest.raises(NonStreamableError):
            arun(mock_deezer_client.search(media_type, "x"))


def test_deezer_featured_selection_respects_limit_and_offset(mock_deezer_client):
    """Unit test: the selection endpoint ignores limit/offset, so slice client-side."""
    mock_deezer_client.client.api.get_editorial_selection.return_value = {
        "data": [{"id": i} for i in range(10)]
    }

    pages = arun(mock_deezer_client.search("featured", "selection", limit=3))

    assert [d["id"] for d in pages[0]["data"]] == [0, 1, 2]

    pages = arun(mock_deezer_client.search("featured", "selection", limit=3, offset=8))

    assert [d["id"] for d in pages[0]["data"]] == [8, 9]


def test_deezer_featured_empty_query_uses_selection(mock_deezer_client):
    """Unit test: releases endpoint is dead (always empty); default to selection."""
    mock_deezer_client.client.api.get_editorial_releases.return_value = {
        "data": [],
        "total": 0,
    }
    mock_deezer_client.client.api.get_editorial_selection.return_value = {
        "data": [{"id": 7}]
    }

    pages = arun(mock_deezer_client.search("featured", "", limit=5))

    assert [d["id"] for d in pages[0]["data"]] == [7]
    mock_deezer_client.client.api.get_editorial_selection.assert_called_once()


def test_deezer_featured_charts_search_results_are_typed(mock_deezer_client):
    """Unit test: charts sections become typed summaries incl. per-item media_type."""
    mock_deezer_client.client.api.get_editorial_charts.return_value = {
        "tracks": {"data": [{"id": 1, "title": "T", "artist": {"name": "A"}}]},
        "albums": {"data": [{"id": 2, "title": "AL", "artist": {"name": "A"}}]},
        "artists": {"data": [{"id": 3, "name": "A"}]},
        "playlists": {"data": [{"id": 4, "title": "P", "nb_tracks": 9}]},
        "podcasts": {"data": [{"id": 5, "title": "Pod"}]},
    }

    pages = arun(mock_deezer_client.search("featured", "charts", limit=5))
    results = SearchResults.from_pages("deezer", "featured", pages)

    assert [r.media_type() for r in results.results] == [
        "track",
        "album",
        "artist",
        "playlist",
    ]
    assert [r.id for r in results.results] == ["1", "2", "3", "4"]


def test_deezer_featured_selection_results_are_albums():
    """Unit test: selection items summarize as albums, not an invalid-media-type crash."""
    pages = [{"data": [{"id": 9, "title": "AL", "artist": {"name": "A"}}]}]

    results = SearchResults.from_pages("deezer", "featured", pages)

    assert results.results[0].media_type() == "album"
    assert results.results[0].id == "9"


def test_deezer_get_track_without_album_returns_item(mock_deezer_client):
    """Unit test: a track response without an album dict must not KeyError."""
    mock_deezer_client.client.api.get_track.return_value = {"id": 1, "title": "T"}

    item = arun(mock_deezer_client.get_track("1"))

    assert item["id"] == 1


def test_deezer_album_fetch_is_cached_across_tracks(mock_deezer_client):
    """Unit test: resolving many tracks of one album fetches album data once."""
    mock_deezer_client.client.api.get_track.return_value = {
        "id": 1,
        "album": {"id": 9},
    }
    mock_deezer_client.client.api.get_album.return_value = {"id": 9, "title": "AL"}
    mock_deezer_client.client.api.get_album_tracks.return_value = {
        "total": 2,
        "data": [{"id": 1}, {"id": 2}],
    }

    arun(mock_deezer_client.get_track("1"))
    arun(mock_deezer_client.get_track("2"))

    assert mock_deezer_client.client.api.get_album.call_count == 1
    assert mock_deezer_client.client.api.get_album_tracks.call_count == 1


def test_deezer_paginated_stops_when_api_repeats_page(mock_deezer_client):
    """Unit test: an API that ignores index must not loop forever duplicating a page."""

    def page(item_id, index=0, limit=100):
        if index > 400:
            raise RuntimeError("pagination did not stop")
        return {"data": [{"id": i} for i in range(100)]}

    mock_deezer_client.client.api.get_playlist_tracks.side_effect = page
    mock_deezer_client.client.api.get_playlist.return_value = {"id": "9"}

    playlist = arun(mock_deezer_client.get_playlist("9"))

    assert len(playlist["tracks"]) == 100


def test_deezer_downloadable_refreshes_expired_url(tmp_path):
    """Unit test: a 403 from an expired signed URL fetches a fresh URL once."""
    content = b"x" * 30000
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx2.Response(403, content=b"expired")
        return httpx2.Response(200, content=content)

    refreshed_urls = []

    async def refresher():
        refreshed_urls.append("https://example.com/song.mp3")
        return "https://example.com/song.mp3"

    session = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    info = {
        "url": "https://example.com/song.mp3",
        "quality": 1,
        "quality_to_size": [0, len(content), 0],
        "id": "123",
        "url_refresher": refresher,
    }
    dl = DeezerDownloadable(session, info)
    path = str(tmp_path / "song.mp3")

    arun(dl._download(path, lambda n: None))

    assert refreshed_urls == ["https://example.com/song.mp3"]
    assert open(path, "rb").read() == content


def test_deezer_call_timeout_raises_instead_of_hanging(mock_deezer_client):
    import time

    def wedged(item_id):
        time.sleep(2)
        return {}

    with pytest.raises(TimeoutError):
        arun(mock_deezer_client._call(wedged, "1", timeout_s=0.1))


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


# ===== PODCAST / EPISODE =====


def _episode_show():
    return {"id": 123, "title": "The Show", "type": "podcast"}


def _episode(ep_id=9, **overrides):
    ep = {
        "id": ep_id,
        "title": "Episode One",
        "duration": 1800,
        "release_date": "2024-01-02",
        "picture": "http://x/p.jpg",
        "picture_small": "http://x/ps.jpg",
        "picture_medium": "http://x/pm.jpg",
        "picture_big": "http://x/pb.jpg",
        "picture_xl": "http://x/pxl.jpg",
        "type": "episode",
    }
    ep.update(overrides)
    return ep


def test_deezer_podcast_metadata_lists_episodes(mock_deezer_client):
    """Unit test: show/podcast ids resolve to a title + episode list."""

    def api_call(method, args=None):
        if method == "podcast/123":
            return _episode_show()
        if method == "podcast/123/episodes":
            return {"data": [_episode(9), _episode(10)], "total": 2}
        raise AssertionError(method)

    mock_deezer_client.client.api.api_call.side_effect = api_call

    for media_type in ("podcast", "show"):
        resp = arun(mock_deezer_client.get_metadata("123", media_type))
        assert resp["title"] == "The Show"
        assert [t["id"] for t in resp["tracks"]] == [9, 10]


def test_deezer_podcast_search_and_summaries(mock_deezer_client):
    """Unit test: podcast search pages become PodcastSummary results."""

    def api_call(method, args=None):
        assert method == "search/podcast"
        return {"data": [{"id": 5, "title": "News Show"}], "total": 1}

    mock_deezer_client.client.api.api_call.side_effect = api_call

    pages = arun(mock_deezer_client.search("podcast", "news", limit=5))
    results = SearchResults.from_pages("deezer", "podcast", pages)

    assert results.results[0].media_type() == "podcast"
    assert results.results[0].id == "5"


def test_deezer_episode_downloadable_uses_gw_direct_stream(mock_deezer_client):
    """Unit test: episodes use GW episode.getData's direct stream URL.

    The public-API episode track_token does not redeem at get_url
    (empty media); the GW episode data carries the stream URL directly.
    """
    head_response = Mock()
    head_response.headers = {"content-length": "12345", "content-type": "audio/mpeg"}
    mock_deezer_client.session = Mock()
    mock_deezer_client.session.head = AsyncMock(return_value=head_response)
    mock_deezer_client.client.gw.api_call.return_value = {
        "EPISODE_ID": 9,
        "EPISODE_TITLE": "Episode One",
        "EPISODE_DIRECT_STREAM_URL": "https://audio.example.com/ep.mp3",
        "DURATION": 300,
    }

    downloadable = arun(mock_deezer_client.get_episode_downloadable("9", quality=2))

    assert downloadable.id == "9"
    assert downloadable.url == "https://audio.example.com/ep.mp3"
    assert downloadable._size == 12345
    assert downloadable.extension == "mp3"
    mock_deezer_client.client.gw.api_call.assert_called_once_with(
        "episode.getData", {"episode_id": "9"}
    )
    mock_deezer_client.client.gw.get_track.assert_not_called()
    mock_deezer_client.client.get_track_url.assert_not_called()


def test_deezer_episode_without_direct_stream_is_non_streamable(mock_deezer_client):
    """Unit test: no direct stream URL fails cleanly, never falls back to songs."""
    mock_deezer_client.client.gw.api_call.return_value = {"EPISODE_ID": 9}

    with pytest.raises(NonStreamableError, match="episode"):
        arun(mock_deezer_client.get_episode_downloadable("9", quality=1))


def test_deezer_episode_gw_error_is_non_streamable(mock_deezer_client):
    """Unit test: GW episode fetch failures become NonStreamableError."""
    mock_deezer_client.client.gw.api_call.side_effect = requests.ConnectionError(
        "gw down"
    )

    with pytest.raises(NonStreamableError, match="episode"):
        arun(mock_deezer_client.get_episode_downloadable("9", quality=1))


def test_deezer_album_max_quality_probed_from_gw(mock_deezer_client):
    """Unit test: MP3-only albums are labelled MP3, FLAC albums FLAC."""
    mock_deezer_client.client.api.get_album.return_value = {
        "id": 9,
        "title": "AL",
        "tracks": {"data": [{"id": 1}]},
        "genres": {"data": []},
        "release_date": "2020-01-01",
        "contributors": [{"name": "A", "type": "artist"}],
        "cover_xl": "http://x/xl",
        "cover_big": "http://x/b",
        "cover_medium": "http://x/m",
        "cover_small": "http://x/s",
    }
    mock_deezer_client.client.api.get_album_tracks.return_value = {
        "total": 1,
        "data": [{"id": 1, "disk_number": 1}],
    }

    from streamrip.metadata import AlbumMetadata

    mock_deezer_client.client.gw.get_album_tracks.return_value = [
        {"FILESIZE_FLAC": "0", "FILESIZE_MP3_320": "5000", "FILESIZE_MP3_128": "2000"}
    ]
    album = arun(mock_deezer_client.get_album("9"))
    meta = AlbumMetadata.from_album_resp(album, "deezer")
    assert meta.info.container == "MP3"
    assert meta.info.bit_depth is None

    mock_deezer_client.client.gw.get_album_tracks.return_value = [
        {
            "FILESIZE_FLAC": "25000000",
            "FILESIZE_MP3_320": "5000",
            "FILESIZE_MP3_128": "2000",
        }
    ]
    mock_deezer_client._album_cache.clear()
    album = arun(mock_deezer_client.get_album("9"))
    meta = AlbumMetadata.from_album_resp(album, "deezer")
    assert meta.info.container == "FLAC"
    assert meta.info.bit_depth == 16

    # Mixed album (one FLAC track, one MP3-only): label must not claim FLAC.
    mock_deezer_client.client.gw.get_album_tracks.return_value = [
        {"FILESIZE_FLAC": "25000000", "FILESIZE_MP3_320": "5000"},
        {"FILESIZE_FLAC": "0", "FILESIZE_MP3_320": "5000"},
    ]
    mock_deezer_client._album_cache.clear()
    album = arun(mock_deezer_client.get_album("9"))
    meta = AlbumMetadata.from_album_resp(album, "deezer")
    assert meta.info.container == "MP3"


def test_deezer_search_api_error_is_non_streamable(mock_deezer_client):
    """Unit test: malformed/failed search responses fail cleanly, not with tracebacks."""
    mock_deezer_client.client.api.search_track.side_effect = ValueError("not json")
    with pytest.raises(NonStreamableError):
        arun(mock_deezer_client.search("track", "x"))

    mock_deezer_client.client.api.get_editorial_selection.side_effect = ValueError(
        "not json"
    )
    with pytest.raises(NonStreamableError):
        arun(mock_deezer_client.search("featured", "selection"))


def test_deezer_downloadable_explicit_unencrypted_media_url(tmp_path):
    """Unit test: encrypted=False overrides URL-pattern detection (episode streams)."""
    content = b"y" * 30000
    requests_seen = []

    def handler(request):
        requests_seen.append(request.url)
        return httpx2.Response(200, content=content)

    session = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    info = {
        "url": "https://example.com/media/1/episode.mp3",
        "quality": 0,
        "quality_to_size": [len(content), 0, 0],
        "id": "9",
        "encrypted": False,
    }
    dl = DeezerDownloadable(session, info)
    path = str(tmp_path / "episode.mp3")

    arun(dl._download(path, lambda n: None))

    assert open(path, "rb").read() == content
