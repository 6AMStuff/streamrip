import asyncio
import logging
from collections.abc import Callable
from typing import Any, TypeVar

import deezer
import requests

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

T = TypeVar("T")

CALL_TIMEOUT_S = 30

UPSTREAM_ERRORS = (
    deezer.DeezerError,
    requests.RequestException,
    TimeoutError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
)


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

    SEARCH_MEDIA_TYPES = ("track", "album", "artist", "playlist", "podcast")

    def __init__(self, config: Config):
        self.global_config = config
        self.client = deezer.Deezer()
        self.logged_in = False
        self.config = config.session.deezer
        self._album_cache: dict[str, tuple[dict, list]] = {}

    async def _call(
        self,
        fn: Callable[..., T],
        *args: Any,
        timeout_s: float = CALL_TIMEOUT_S,
        **kwargs: Any,
    ) -> T:
        try:
            async with asyncio.timeout(timeout_s):
                return await asyncio.to_thread(fn, *args, **kwargs)
        except TimeoutError:
            logger.warning(
                "Deezer API call timed out after %ss; "
                "the underlying thread may still be running.",
                timeout_s,
            )
            raise

    async def login(self):
        # Used for track downloads
        old_session = getattr(self, "session", None)
        if old_session is not None:
            await old_session.aclose()
        self.session = await self.get_session(
            verify_ssl=self.global_config.session.downloads.verify_ssl
        )
        arl = self.config.arl
        if not arl:
            raise MissingCredentialsError
        success = await self._call(self.client.login_via_arl, arl, timeout_s=60)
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
            "podcast": self.get_podcast,
            "show": self.get_podcast,
        }
        getter = getters.get(media_type)
        if getter is None:
            raise NonStreamableError(f"Media type {media_type} not available on deezer")
        try:
            return await getter(item_id)
        except NonStreamableError:
            raise
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(e) from e

    async def _paginated(self, fetch, item_id: str) -> list:
        data: list = []
        index = 0
        prev_ids: list | None = None
        while True:
            page = await self._call(fetch, item_id, index=index, limit=100)
            if not isinstance(page, dict):
                logger.error(f"Unexpected page response for {item_id}: {page!r}")
                return data
            batch = page.get("data") or []
            ids = [t.get("id") if isinstance(t, dict) else None for t in batch]
            if batch and ids == prev_ids:
                logger.error(
                    f"Paginated fetch for {item_id} repeated a page at "
                    f"index {index}; stopping after {len(data)} entries."
                )
                return data
            prev_ids = ids
            data.extend(batch)
            total = page.get("total") or 0
            if len(batch) < 100 or (total and len(data) >= total):
                return data
            index += 100

    async def _album_and_tracks(self, album_id: str) -> tuple[dict, list]:
        key = str(album_id)
        cached = self._album_cache.get(key)
        if cached is not None:
            meta, tracks = cached
            return dict(meta), list(tracks)

        meta, tracks = await asyncio.gather(
            self._call(self.client.api.get_album, album_id),
            self._paginated(self.client.api.get_album_tracks, album_id),
        )
        if isinstance(meta, dict):
            if len(self._album_cache) >= 16:
                self._album_cache.pop(next(iter(self._album_cache)))
            self._album_cache[key] = (dict(meta), list(tracks))
        return meta, list(tracks)

    async def get_track(self, item_id: str) -> dict:
        try:
            item = await self._call(self.client.api.get_track, item_id)
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(e) from e

        album = item.get("album") if isinstance(item, dict) else None
        if not isinstance(album, dict) or "id" not in album:
            return item
        album_id = album["id"]
        try:
            album_metadata, album_tracks = await self._album_and_tracks(album_id)
        except Exception as e:
            logger.error(f"Error fetching album of track {item_id}: {e}")
            return item

        album_metadata["tracks"] = album_tracks
        album_metadata["track_total"] = len(album_tracks)
        item["album"] = album_metadata

        return item

    async def get_album(self, item_id: str) -> dict:
        album_metadata, album_tracks = await self._album_and_tracks(item_id)
        album_metadata["tracks"] = album_tracks
        album_metadata["track_total"] = len(album_tracks)
        try:
            gw_tracks = await self._call(self.client.gw.get_album_tracks, item_id)
            per_track_best: list[int] = []
            for gw_track in gw_tracks or []:
                if not isinstance(gw_track, dict):
                    continue
                best = 0
                for q, fmt in (
                    (2, "FILESIZE_FLAC"),
                    (1, "FILESIZE_MP3_320"),
                    (0, "FILESIZE_MP3_128"),
                ):
                    try:
                        size = int(gw_track.get(fmt, 0) or 0)
                    except (TypeError, ValueError):
                        size = 0
                    if size > 0:
                        best = q
                        break
                per_track_best.append(best)
            if per_track_best:
                album_metadata["deezer_album_quality"] = min(per_track_best)
        except Exception as e:
            logger.debug(f"Could not probe album quality for {item_id}: {e}")
        return album_metadata

    async def get_podcast(self, item_id: str) -> dict:
        try:
            show = await self._call(self.client.api.api_call, f"podcast/{item_id}")
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(e) from e
        if not isinstance(show, dict) or "id" not in show:
            raise NonStreamableError(f"No podcast data for {item_id}")
        episodes = await self._paginated(
            lambda sid, index=0, limit=100: self.client.api.api_call(
                f"podcast/{sid}/episodes", {"index": index, "limit": limit}
            ),
            item_id,
        )
        return {**show, "tracks": episodes}

    async def get_episode(self, item_id: str) -> dict:
        try:
            episode = await self._call(self.client.api.api_call, f"episode/{item_id}")
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(e) from e
        if not isinstance(episode, dict) or "id" not in episode:
            raise NonStreamableError(f"No episode data for {item_id}")
        return episode

    async def get_episode_downloadable(
        self, item_id: str, quality: int = 2
    ) -> DeezerDownloadable:
        quality = min(max(quality, 0), self.max_quality)
        try:
            info = await self._call(
                self.client.gw.api_call,
                "episode.getData",
                {"episode_id": str(item_id)},
            )
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(
                f"Could not fetch episode stream data for {item_id}: {e}"
            ) from e
        if not isinstance(info, dict):
            raise NonStreamableError(f"Deezer returned no episode data for {item_id}.")
        url = info.get("EPISODE_DIRECT_STREAM_URL")
        if not url:
            raise NonStreamableError(
                "Deezer returned no direct stream URL for this episode."
            )

        size = 0
        content_type = ""
        try:
            head = await self.session.head(url)
            head.raise_for_status()
            size = int(head.headers.get("content-length") or 0)
            content_type = head.headers.get("content-type") or ""
        except Exception as e:
            logger.warning(f"Could not determine episode file size: {e}")

        dl_info: dict = {
            "quality": 0,
            "quality_to_size": [size or 1, 0, 0],
            "id": str(item_id),
            "url": url,
            "encrypted": False,
        }

        async def refresh_url() -> str:
            fresh = await self.get_episode_downloadable(item_id, quality)
            return fresh.url

        dl_info["url_refresher"] = refresh_url
        downloadable = DeezerDownloadable(self.session, dl_info)
        downloadable.extension = self._episode_extension(url, content_type)
        return downloadable

    @staticmethod
    def _episode_extension(url: str, content_type: str) -> str:
        suffix = url.split("?", 1)[0].rsplit(".", 1)[-1].lower()
        if suffix in ("mp3", "m4a", "ogg", "opus", "flac", "wav"):
            return suffix
        if suffix == "mp4":
            return "m4a"
        return {
            "audio/mpeg": "mp3",
            "audio/mp4": "m4a",
            "audio/ogg": "ogg",
            "audio/opus": "opus",
            "audio/flac": "flac",
            "audio/x-flac": "flac",
            "audio/wav": "wav",
            "audio/x-wav": "wav",
        }.get(content_type.split(";", 1)[0].strip().lower(), "mp3")

    async def get_playlist(self, item_id: str) -> dict:
        pl_metadata, pl_tracks = await asyncio.gather(
            self._call(self.client.api.get_playlist, item_id),
            self._paginated(self.client.api.get_playlist_tracks, item_id),
        )
        pl_metadata["tracks"] = pl_tracks
        pl_metadata["track_total"] = len(pl_tracks)
        return pl_metadata

    async def get_artist(self, item_id: str) -> dict:
        artist, albums = await asyncio.gather(
            self._call(self.client.api.get_artist, item_id),
            self._paginated(self.client.api.get_artist_albums, item_id),
        )
        artist["albums"] = albums
        return artist

    async def search(
        self, media_type: str, query: str, limit: int = 200, offset: int = 0
    ) -> list[dict]:
        try:
            return await self._search(media_type, query, limit=limit, offset=offset)
        except NonStreamableError:
            raise
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(e) from e

    async def _search(
        self, media_type: str, query: str, limit: int, offset: int
    ) -> list[dict]:
        if media_type == "featured":
            return await self._search_featured(query, limit=limit, offset=offset)
        if media_type not in self.SEARCH_MEDIA_TYPES:
            raise NonStreamableError(
                f"Search by {media_type!r} is not supported on deezer"
            )

        if media_type == "podcast":

            def search_function(query, index=0, limit=25):  # type: ignore[no-redef]
                return self.client.api.api_call(
                    "search/podcast", {"q": query, "index": index, "limit": limit}
                )

        else:
            search_function = getattr(self.client.api, f"search_{media_type}")
        data: list = []
        total = None
        index = offset
        remaining = limit
        while remaining > 0:
            page = await self._call(
                search_function, query, index=index, limit=min(100, remaining)
            )
            if not isinstance(page, dict):
                break
            batch = page.get("data") or []
            if total is None:
                total = page.get("total")
            data.extend(batch)
            index += len(batch)
            remaining -= len(batch)
            if len(batch) == 0 or (total is not None and index >= total):
                break
        if not data:
            return []
        result: dict = {"data": data}
        if total is not None:
            result["total"] = total
        return [result]

    async def _search_featured(self, query: str, limit: int, offset: int) -> list[dict]:
        selection = query or "selection"
        if selection == "selection":
            response = await self._call(
                self.client.api.get_editorial_selection,
                0,
                index=0,
                limit=10,
            )
            data = (response.get("data") or [])[offset : offset + limit]
            return [{"data": data}] if data else []
        elif selection == "releases":
            response = await self._call(
                self.client.api.get_editorial_releases,
                0,
                index=offset,
                limit=limit,
            )
            return [response] if response.get("data") else []
        elif selection == "charts":
            response = await self._call(
                self.client.api.get_editorial_charts,
                0,
                index=offset,
                limit=limit,
            )
            return [response]
        raise NonStreamableError(f'Invalid editorial selection "{query}"')

    async def _fresh_track_url(self, item_id: str, quality: int) -> str:
        downloadable = await self.get_downloadable(item_id, quality)
        return downloadable.url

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
            track_info = await self._call(self.client.gw.get_track, item_id)
        except UPSTREAM_ERRORS as e:
            raise NonStreamableError(e) from e
        if not isinstance(track_info, dict):
            raise NonStreamableError(f"Deezer returned no track data for {item_id}.")

        fallback = track_info.get("FALLBACK")
        fallback_id = fallback.get("SNG_ID") if isinstance(fallback, dict) else None

        async def follow_fallback() -> DeezerDownloadable:
            logger.warning(
                "Track %s is not available; using fallback track %s "
                "(metadata may describe the original version).",
                item_id,
                fallback_id,
            )
            return await self.get_downloadable(
                fallback_id, requested_quality, is_retry=True
            )

        requested_quality = quality

        quality_map = [
            (9, "MP3_128"),  # quality 0
            (3, "MP3_320"),  # quality 1
            (1, "FLAC"),  # quality 2
        ]

        def _filesize(fmt: str) -> int:
            try:
                return int(track_info.get(f"FILESIZE_{fmt}", 0) or 0)
            except (TypeError, ValueError):
                return 0

        size_map = [_filesize(format) for _, format in quality_map]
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
            elif not is_retry and fallback_id:
                return await follow_fallback()
            else:
                # No fallback - raise error
                raise NonStreamableError(
                    f"The requested quality {quality} is not available and fallback is disabled."
                )

        if size_map[quality] == 0:
            if not is_retry and fallback_id:
                return await follow_fallback()
            raise NonStreamableError(
                "Deezer has no downloadable files for this track at any quality."
            )

        # Update the quality in dl_info to reflect the final quality used
        dl_info["quality"] = quality

        token = track_info.get("TRACK_TOKEN")
        if not token:
            if not is_retry and fallback_id:
                return await follow_fallback()
            raise NonStreamableError("Deezer returned no stream token for this track.")

        url = None
        while True:
            _, format_str = quality_map[quality]
            try:
                logger.debug("Fetching deezer url with token %s", token)
                url = await self._call(self.client.get_track_url, token, format_str)
            except deezer.WrongLicense:
                if self.config.lower_quality_if_not_available and quality > 0:
                    logger.warning(
                        "Quality %s is not allowed by your subscription. "
                        "Falling back to quality %s",
                        quality,
                        quality - 1,
                    )
                    quality -= 1
                    dl_info["quality"] = quality
                    continue
                raise NonStreamableError(
                    "Your subscription does not allow the requested quality "
                    f"{requested_quality}. Deezer HiFi is required for FLAC; "
                    "otherwise the maximum quality allowed is lower."
                ) from None
            except deezer.WrongGeolocation:
                if not is_retry and fallback_id:
                    return await follow_fallback()
                raise NonStreamableError(
                    "The requested track is not available. This may be due to your country/location.",
                ) from None
            except deezer.DeezerError as e:
                if not is_retry and fallback_id:
                    return await follow_fallback()
                raise NonStreamableError(
                    str(e) or "Deezer rejected the download request for this track."
                ) from e
            except requests.RequestException as e:
                raise NonStreamableError(e) from e
            break

        if url is None:
            # No URL: follow FALLBACK once, if present.
            if not is_retry and fallback_id:
                logger.debug(
                    "No download URL for track %s; retrying with fallback ID %s",
                    item_id,
                    fallback_id,
                )
                return await follow_fallback()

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

        async def refresh_url() -> str:
            return await self._fresh_track_url(item_id, quality)

        dl_info["url_refresher"] = refresh_url
        logger.debug("dz track info: %s", track_info)
        return DeezerDownloadable(self.session, dl_info)
