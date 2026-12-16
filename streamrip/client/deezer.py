import asyncio
import logging

import deezer

from ..config import Config
from ..exceptions import (
    AuthenticationError,
    MissingCredentialsError,
    NonStreamableError,
)
from .client import Client
from .downloadable import DeezerDownloadable

logger = logging.getLogger("streamrip")
logging.captureWarnings(True)


class DeezerClient(Client):
    """Client to handle deezer API. Does not do rate limiting.

    Attributes:
        global_config: Entire config object
        client: client from deezer py used for API requests
        logged_in: True if logged in
        config: deezer local config
        session: httpx2.AsyncClient, used only for track downloads not API requests

    """

    source = "deezer"
    max_quality = 2

    def __init__(self, config: Config):
        self.global_config = config
        self.client = deezer.Deezer()
        self.logged_in = False
        self.config = config.session.deezer

    async def login(self):
        # Used for track downloads
        self.session = await self.get_session(
            verify_ssl=self.global_config.session.downloads.verify_ssl
        )
        arl = self.config.arl
        if not arl:
            raise MissingCredentialsError
        success = await asyncio.to_thread(self.client.login_via_arl, arl)
        if not success:
            raise AuthenticationError
        self.logged_in = True

    async def get_metadata(self, item_id: str, media_type: str) -> dict:
        # TODO: open asyncio PR to deezer py and integrate
        getters = {
            "track": self.get_track,
            "album": self.get_album,
            "playlist": self.get_playlist,
            "artist": self.get_artist,
        }
        getter = getters.get(media_type)
        if getter is None:
            raise Exception(f"Media type {media_type} not available on deezer")
        try:
            return await getter(item_id)
        except NonStreamableError:
            raise
        except Exception as e:
            raise NonStreamableError(e)

    async def _paginated(self, fetch, item_id: str) -> list:
        data: list = []
        index = 0
        while True:
            page = await asyncio.to_thread(fetch, item_id, index=index, limit=100)
            batch = page.get("data") or []
            data.extend(batch)
            total = page.get("total") or 0
            if len(batch) < 100 or (total and len(data) >= total):
                return data
            index += 100

    async def get_track(self, item_id: str) -> dict:
        try:
            item = await asyncio.to_thread(self.client.api.get_track, item_id)
        except Exception as e:
            raise NonStreamableError(e)

        album_id = item["album"]["id"]
        try:
            album_metadata, album_tracks = await asyncio.gather(
                asyncio.to_thread(self.client.api.get_album, album_id),
                self._paginated(self.client.api.get_album_tracks, album_id),
            )
        except Exception as e:
            logger.error(f"Error fetching album of track {item_id}: {e}")
            return item

        album_metadata["tracks"] = album_tracks
        album_metadata["track_total"] = len(album_tracks)
        item["album"] = album_metadata

        return item

    async def get_album(self, item_id: str) -> dict:
        album_metadata, album_tracks = await asyncio.gather(
            asyncio.to_thread(self.client.api.get_album, item_id),
            self._paginated(self.client.api.get_album_tracks, item_id),
        )
        album_metadata["tracks"] = album_tracks
        album_metadata["track_total"] = len(album_tracks)
        return album_metadata

    async def get_playlist(self, item_id: str) -> dict:
        pl_metadata, pl_tracks = await asyncio.gather(
            asyncio.to_thread(self.client.api.get_playlist, item_id),
            self._paginated(self.client.api.get_playlist_tracks, item_id),
        )
        pl_metadata["tracks"] = pl_tracks
        pl_metadata["track_total"] = len(pl_tracks)
        return pl_metadata

    async def get_artist(self, item_id: str) -> dict:
        artist, albums = await asyncio.gather(
            asyncio.to_thread(self.client.api.get_artist, item_id),
            self._paginated(self.client.api.get_artist_albums, item_id),
        )
        artist["albums"] = albums
        return artist

    async def search(
        self, media_type: str, query: str, limit: int = 200, offset: int = 0
    ) -> list[dict]:
        # TODO: use limit parameter
        if media_type == "featured":
            try:
                if query:
                    search_function = getattr(self.client.api, f"get_editorial_{query}")
                else:
                    search_function = self.client.api.get_editorial_releases
            except AttributeError:
                raise Exception(f'Invalid editorical selection "{query}"')
            response = await asyncio.to_thread(
                search_function, 0, index=offset, limit=limit
            )
        else:
            try:
                search_function = getattr(self.client.api, f"search_{media_type}")
            except AttributeError:
                raise Exception(f"Invalid media type {media_type}")
            response = await asyncio.to_thread(
                search_function,
                query,
                index=offset,
                limit=limit,  # type: ignore
            )
        if response.get("data"):
            return [response]
        return []

    async def get_downloadable(
        self,
        item_id: str,
        quality: int = 2,
        is_retry: bool = False,
    ) -> DeezerDownloadable:
        if item_id is None:
            raise NonStreamableError(
                "No item id provided. This can happen when searching for fallback songs.",
            )
        quality = min(max(quality, 0), self.max_quality)
        # TODO: optimize such that all of the ids are requested at once
        dl_info: dict = {"quality": quality, "id": item_id}

        try:
            track_info = await asyncio.to_thread(self.client.gw.get_track, item_id)
        except Exception as e:
            raise NonStreamableError(e)

        fallback_id = (track_info.get("FALLBACK") or {}).get("SNG_ID")

        requested_quality = quality

        quality_map = [
            (9, "MP3_128"),  # quality 0
            (3, "MP3_320"),  # quality 1
            (1, "FLAC"),  # quality 2
        ]
        size_map = [
            int(track_info.get(f"FILESIZE_{format}", 0)) for _, format in quality_map
        ]
        dl_info["quality_to_size"] = size_map

        # Check if requested quality is available
        if size_map[quality] == 0:
            if self.config.lower_quality_if_not_available:
                # Fallback to lower quality
                while size_map[quality] == 0 and quality > 0:
                    logger.warning(
                        "The requested quality %s is not available. Falling back to quality %s",
                        quality,
                        quality - 1,
                    )
                    quality -= 1
            else:
                # No fallback - raise error
                raise NonStreamableError(
                    f"The requested quality {quality} is not available and fallback is disabled."
                )

        if size_map[quality] == 0:
            if not is_retry and fallback_id:
                return await self.get_downloadable(
                    fallback_id, requested_quality, is_retry=True
                )
            raise NonStreamableError(
                "Deezer has no downloadable files for this track at any quality."
            )

        # Update the quality in dl_info to reflect the final quality used
        dl_info["quality"] = quality

        _, format_str = quality_map[quality]

        token = track_info.get("TRACK_TOKEN")
        if not token:
            if not is_retry and fallback_id:
                return await self.get_downloadable(
                    fallback_id, requested_quality, is_retry=True
                )
            raise NonStreamableError("Deezer returned no stream token for this track.")
        try:
            logger.debug("Fetching deezer url with token %s", token)
            url = await asyncio.to_thread(self.client.get_track_url, token, format_str)
        except deezer.WrongLicense:
            raise NonStreamableError(
                "The requested quality is not available with your subscription. "
                "Deezer HiFi is required for quality 2. Otherwise, the maximum "
                "quality allowed is 1.",
            )
        except deezer.WrongGeolocation:
            if not is_retry and fallback_id:
                return await self.get_downloadable(
                    fallback_id, requested_quality, is_retry=True
                )
            raise NonStreamableError(
                "The requested track is not available. This may be due to your country/location.",
            )

        if url is None:
            # No URL: follow FALLBACK once, if present.
            if not is_retry and fallback_id:
                logger.debug(
                    "No download URL for track %s; retrying with fallback ID %s",
                    item_id,
                    fallback_id,
                )
                return await self.get_downloadable(
                    fallback_id, requested_quality, is_retry=True
                )

            if not is_retry:
                # get_track_url also returns None on transient errors; retry once.
                return await self.get_downloadable(
                    item_id, requested_quality, is_retry=True
                )

            raise NonStreamableError(
                "Deezer returned no download URL for this track. It may be "
                "delisted or geoblocked, or Deezer's download server rejected "
                "the request.",
            )

        dl_info["url"] = url
        logger.debug("dz track info: %s", track_info)
        return DeezerDownloadable(self.session, dl_info)
