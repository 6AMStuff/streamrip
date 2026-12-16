import logging
import os
from dataclasses import dataclass

from ..client import Client
from ..config import Config
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import clean_filepath
from ..metadata import AlbumMetadata, TrackMetadata
from ..metadata.track import TrackInfo
from .artwork import download_artwork
from .media import Media, Pending
from .playlist import Playlist
from .track import Track

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class Podcast(Playlist):
    pass


@dataclass(slots=True)
class PendingPodcastTrack(Pending):
    episode: dict
    client: Client
    config: Config
    db: Database
    folder: str = ""
    position: int = 1
    show_title: str = ""

    async def resolve(self) -> Track | None:
        episode_id = str(self.episode["id"])
        if self.db.downloaded(episode_id):
            logger.info(
                f"Episode ({episode_id}) already in downloads database. Skipping."
            )
            return None

        try:
            episode = await self.client.get_episode(episode_id)
        except NonStreamableError as e:
            logger.error(f"Could not fetch episode {episode_id}: {e}")
            return None

        show = (
            episode.get("podcast") if isinstance(episode.get("podcast"), dict) else {}
        )
        show_title = show.get("title") or self.show_title or "Unknown Podcast"
        release_date = str(episode.get("release_date") or "Unknown")
        picture = (
            episode.get("picture_xl")
            or episode.get("picture_big")
            or episode.get("picture_medium")
            or episode.get("picture")
        )
        album_resp = {
            "id": show.get("id", 0),
            "title": show_title,
            "track_total": 1,
            "tracks": [{"disk_number": 1}],
            "genres": {"data": []},
            "release_date": release_date,
            "contributors": [{"name": show_title, "type": "artist"}],
            "cover_xl": picture,
            "cover_big": episode.get("picture_big") or picture,
            "cover_medium": episode.get("picture_medium") or picture,
            "cover_small": episode.get("picture_small") or picture,
        }
        try:
            album = AlbumMetadata.from_deezer(album_resp)
        except Exception as e:
            logger.error(f"Error building podcast album metadata: {e}")
            return None

        meta = TrackMetadata(
            info=TrackInfo(
                id=episode_id,
                quality=album.info.quality,
                bit_depth=16,
                explicit=False,
                sampling_rate=44.1,
            ),
            title=str(episode.get("title") or "Unknown Episode"),
            album=album,
            artist=show_title,
            tracknumber=self.position,
            discnumber=1,
            composer=None,
            isrc=None,
        )

        quality = self.config.session.get_source(self.client.source).quality
        try:
            downloadable = await self.client.get_episode_downloadable(
                episode_id, quality
            )
        except NonStreamableError as e:
            logger.error(f"Error fetching download info for episode {episode_id}: {e}")
            self.db.set_failed(self.client.source, "track", episode_id)
            return None

        meta.apply_downloadable_quality(downloadable.quality)

        folder = self.folder or os.path.join(
            self.config.session.downloads.folder, clean_filepath(show_title)
        )
        os.makedirs(folder, exist_ok=True)
        embedded_cover_path, _ = await download_artwork(
            self.client.session,
            folder,
            album.covers,
            self.config.session.artwork,
            for_playlist=True,
        )

        return Track(
            meta, downloadable, self.config, folder, embedded_cover_path, self.db
        )


@dataclass(slots=True)
class PendingPodcast(Pending):
    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Media | None:
        try:
            resp = await self.client.get_metadata(self.id, "podcast")
        except NonStreamableError as e:
            logger.error(
                f"Podcast {self.id} not available on {self.client.source} ({e})"
            )
            return None

        name = str(resp["title"])
        parent = self.config.session.downloads.folder
        folder = os.path.join(parent, clean_filepath(name))
        tracks = [
            PendingPodcastTrack(
                episode=episode,
                client=self.client,
                config=self.config,
                db=self.db,
                folder=folder,
                position=position + 1,
                show_title=name,
            )
            for position, episode in enumerate(resp["tracks"])
        ]
        return Podcast(name, self.config, self.client, tracks)
