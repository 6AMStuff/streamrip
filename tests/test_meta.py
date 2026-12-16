import json

from streamrip.metadata import AlbumMetadata, TrackMetadata

with open("tests/qobuz_album_resp.json") as f:
    qobuz_album_resp = json.load(f)

with open("tests/qobuz_track_resp.json") as f:
    qobuz_track_resp = json.load(f)


def test_album_metadata_qobuz():
    m = AlbumMetadata.from_qobuz(qobuz_album_resp)
    info = m.info
    assert info.id == "19512572"
    assert info.quality == 3
    assert info.container == "FLAC"
    assert info.label == "Rhino - Warner Records"
    assert info.explicit is False
    assert info.sampling_rate == 96
    assert info.bit_depth == 24
    assert info.booklets is None

    assert m.album == "Rumours"
    assert m.albumartist == "Fleetwood Mac"
    assert m.year == "1977"
    assert "Pop" in m.genre
    assert "Rock" in m.genre
    assert not m.covers.empty()

    assert m.albumcomposer == "Various Composers"
    assert m.comment is None
    assert m.compilation is None
    assert (
        m.copyright
        == "© 1977 Warner Records Inc. ℗ 1977 Warner Records Inc. Marketed by Rhino Entertainment Company, A Warner Music Group Company."
    )
    assert m.date == "1977-02-04"
    assert m.description == ""
    assert m.disctotal == 1
    assert m.encoder is None
    assert m.grouping is None
    assert m.lyrics is None
    assert m.purchase_date is None
    assert m.tracktotal == 11


def _deezer_album_resp(**overrides):
    resp = {
        "id": 42,
        "title": "AL",
        "track_total": 0,
        "tracks": [],
        "genres": {"data": []},
        "release_date": "2020-01-01",
        "contributors": [{"name": "A", "type": "artist"}],
        "cover_xl": "http://x/xl",
        "cover_big": "http://x/b",
        "cover_medium": "http://x/m",
        "cover_small": "http://x/s",
    }
    resp.update(overrides)
    return resp


def test_album_metadata_deezer_empty_tracks():
    m = AlbumMetadata.from_deezer(_deezer_album_resp())

    assert m.disctotal == 1


def test_deezer_track_quality_applied_from_downloadable():
    album = AlbumMetadata.from_deezer(
        _deezer_album_resp(
            track_total=1,
            tracks=[{"disk_number": 1}],
        )
    )
    resp = {
        "id": 1,
        "isrc": "X",
        "explicit_lyrics": False,
        "title": "T",
        "contributors": [{"name": "A", "type": "artist"}],
        "track_position": 1,
        "disk_number": 1,
    }
    t = TrackMetadata.from_deezer(album, resp)

    t.apply_downloadable_quality(1)

    assert t.info.quality == 1
    assert t.info.bit_depth is None
    assert t.info.sampling_rate is None
    assert t.album.info.quality == 1
    assert t.album.info.container == "MP3"
    assert t.album.info.bit_depth is None
    assert t.album.info.sampling_rate is None

    t.apply_downloadable_quality(2)

    assert t.info.quality == 2
    assert t.info.bit_depth == 16
    assert t.album.info.container == "FLAC"
    assert t.album.info.bit_depth == 16
    assert t.album.info.sampling_rate == 44100


def test_track_metadata_qobuz():
    a = AlbumMetadata.from_qobuz(qobuz_track_resp["album"])
    t = TrackMetadata.from_qobuz(a, qobuz_track_resp)
    info = t.info
    assert info.id == "216020864"
    assert info.quality == 3
    assert info.bit_depth == 24
    assert info.sampling_rate == 96
    assert info.work is None

    assert t.title == "Water Tower"
    assert t.album == a
    assert t.artist == "The Mountain Goats"
    assert t.tracknumber == 9
    assert t.discnumber == 1
    assert t.composer == "John Darnielle"
