import asyncio
import base64
import functools
import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Optional

import aiofiles
import httpx2
import m3u8
from Cryptodome.Cipher import AES, Blowfish
from Cryptodome.Util import Counter

from .. import converter
from ..exceptions import NonStreamableError
from ..utils.http_client import create_client

logger = logging.getLogger("streamrip")


BLOWFISH_SECRET = "g4el58wc0zvf9na1"


def generate_temp_path(url: str):
    return os.path.join(
        tempfile.gettempdir(),
        f"__streamrip_{hash(url)}_{time.time()}.download",
    )


async def fast_async_download(path, url, headers, callback):
    """Synchronous download with yield for every 1MB read.

    Using aiofiles/httpx2 with a streaming response avoids buffering the whole
    file in memory and yields to the event loop for every 1MB read.
    """
    chunk_size: int = 2**17  # 131 KB
    counter = 0
    yield_every = 8  # 1 MB
    async with create_client() as session:
        async with session.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()

            async with aiofiles.open(path, "wb") as file:
                async for chunk in resp.aiter_bytes(chunk_size):
                    if not chunk:
                        continue

                    await file.write(chunk)
                    callback(len(chunk))

                    if counter % yield_every == 0:
                        await asyncio.sleep(0)

                    counter += 1


@dataclass(slots=True)
class Downloadable(ABC):
    session: httpx2.AsyncClient
    url: str
    extension: str
    source: str = "Unknown"
    _size_base: Optional[int] = None

    async def download(self, path: str, callback: Callable[[int], Any]):
        await self._download(path, callback)

    async def size(self) -> int:
        if hasattr(self, "_size") and self._size is not None:
            return self._size

        response = await self.session.head(self.url)
        response.raise_for_status()
        content_length = response.headers.get("Content-Length", 0)
        self._size = int(content_length)
        return self._size

    @property
    def _size(self):
        return self._size_base

    @_size.setter
    def _size(self, v):
        self._size_base = v

    @abstractmethod
    async def _download(self, path: str, callback: Callable[[int], None]):
        raise NotImplementedError


class BasicDownloadable(Downloadable):
    """Just downloads a URL."""

    def __init__(
        self,
        session: httpx2.AsyncClient,
        url: str,
        extension: str,
        source: str | None = None,
    ):
        self.session = session
        self.url = url
        self.extension = extension
        self._size = None
        self.source: str = source or "Unknown"

    async def _download(self, path: str, callback):
        await fast_async_download(path, self.url, self.session.headers, callback)


class DeezerDownloadable(Downloadable):
    is_encrypted = re.compile(r"(?:/m(?:obile|edia)/|://media\.deezer\.com/)")

    def __init__(self, session: httpx2.AsyncClient, info: dict):
        logger.debug("Deezer info for downloadable: %s", info)
        self.session = session
        self.url = info["url"]
        self.source: str = "deezer"
        qualities_available = [
            i for i, size in enumerate(info["quality_to_size"]) if size > 0
        ]
        if len(qualities_available) == 0:
            raise NonStreamableError(
                "Missing download info. Skipping.",
            )
        max_quality_available = max(qualities_available)
        self.quality = min(info["quality"], max_quality_available)
        self._size = info["quality_to_size"][self.quality]
        if self.quality <= 1:
            self.extension = "mp3"
        else:
            self.extension = "flac"
        self.id = str(info["id"])
        refresher = info.get("url_refresher")
        self._url_refresher = refresher if callable(refresher) else None
        encrypted = info.get("encrypted")
        self._encrypted = encrypted if isinstance(encrypted, bool) else None

    async def _download(self, path: str, callback):
        try:
            await self._stream_to_file(path, callback)
        except httpx2.HTTPStatusError as e:
            if self._url_refresher is None or e.response.status_code not in (
                401,
                403,
            ):
                raise
            logger.warning(
                "Deezer download URL was rejected with %s; fetching a fresh URL.",
                e.response.status_code,
            )
            fresh_url = await self._url_refresher()
            if not fresh_url:
                raise NonStreamableError(
                    "Deezer returned no fresh download URL for this track."
                ) from e
            self.url = fresh_url
            await self._stream_to_file(path, callback)

    async def _stream_to_file(self, path: str, callback):
        # with requests.Session().get(self.url, allow_redirects=True) as resp:
        async with self.session.stream("GET", self.url, follow_redirects=True) as resp:
            resp.raise_for_status()
            self._size = int(resp.headers.get("Content-Length") or self._size or 0)
            small_body: bytes | None = None
            if self._size < 20000 and not self.url.endswith(".jpg"):
                small_body = await resp.aread()
                self._raise_for_small_error_body(small_body)

            async def chunks():
                if small_body is not None:
                    yield small_body
                else:
                    async for data in resp.aiter_bytes():
                        yield data

            encrypted = (
                self._encrypted
                if self._encrypted is not None
                else self.is_encrypted.search(self.url) is not None
            )
            async with aiofiles.open(path, "wb") as audio:
                if not encrypted:
                    logger.debug(f"Deezer file at {self.url} not encrypted.")
                    async for data in chunks():
                        await audio.write(data)
                        callback(len(data))
                else:
                    blowfish_key = self._generate_blowfish_key(self.id)
                    logger.debug(
                        "Deezer file (id %s) at %s is encrypted. Decrypting with %s",
                        self.id,
                        self.url,
                        blowfish_key,
                    )
                    buf = bytearray()
                    async for data in chunks():
                        buf += data
                        callback(len(data))
                        while len(buf) >= 6144:
                            stripe = bytes(buf[:6144])
                            del buf[:6144]
                            await audio.write(
                                self._decrypt_chunk(blowfish_key, stripe[:2048])
                                + stripe[2048:]
                            )
                    if len(buf) >= 2048:
                        await audio.write(
                            self._decrypt_chunk(blowfish_key, bytes(buf[:2048]))
                            + bytes(buf[2048:])
                        )
                    elif buf:
                        await audio.write(bytes(buf))

    @staticmethod
    def _raise_for_small_error_body(body: bytes) -> None:
        if not body:
            raise NonStreamableError("File not found.")
        try:
            info = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if body.lstrip()[:1] == b"<":
                raise NonStreamableError("File not found.") from None
            return
        if isinstance(info, dict) and "error" in info:
            raise NonStreamableError(
                f"{info['error']} - {info.get('message', '')}"
            ) from None
        raise NonStreamableError(info) from None

    @staticmethod
    def _decrypt_chunk(key, data):
        """Decrypt a chunk of a Deezer stream.

        :param key:
        :param data:
        """
        return Blowfish.new(
            key,
            Blowfish.MODE_CBC,
            b"\x00\x01\x02\x03\x04\x05\x06\x07",
        ).decrypt(data)

    @staticmethod
    def _generate_blowfish_key(track_id: str) -> bytes:
        """Generate the blowfish key for Deezer downloads.

        :param track_id:
        :type track_id: str
        """
        md5_hash = hashlib.md5(track_id.encode()).hexdigest()
        # good luck :)
        return "".join(
            chr(functools.reduce(lambda x, y: x ^ y, map(ord, t)))
            for t in zip(md5_hash[:16], md5_hash[16:], BLOWFISH_SECRET)
        ).encode()


class TidalDownloadable(Downloadable):
    """A wrapper around BasicDownloadable that includes Tidal-specific
    error messages.
    """

    def __init__(
        self,
        session: httpx2.AsyncClient,
        url: str | None,
        codec: str,
        encryption_key: str | None,
        restrictions,
    ):
        self.session = session
        self.source = "tidal"
        codec = codec.lower()
        if codec in ("flac", "mqa"):
            self.extension = "flac"
        else:
            self.extension = "m4a"

        if url is None:
            # Turn CamelCase code into a readable sentence
            if restrictions:
                words = re.findall(r"([A-Z][a-z]+)", restrictions[0]["code"])
                raise NonStreamableError(
                    words[0] + " " + " ".join(map(str.lower, words[1:])),
                )
            raise NonStreamableError(
                f"Tidal download: dl_info = {url, codec, encryption_key}"
            )
        self.url = url
        self.enc_key = encryption_key
        self.downloadable = BasicDownloadable(session, url, self.extension, "tidal")

    async def _download(self, path: str, callback):
        await self.downloadable._download(path, callback)
        if self.enc_key is not None:
            dec_bytes = await self._decrypt_mqa_file(path, self.enc_key)
            async with aiofiles.open(path, "wb") as audio:
                await audio.write(dec_bytes)

    @property
    def _size(self):
        return self.downloadable._size

    @_size.setter
    def _size(self, v):
        self.downloadable._size = v

    @staticmethod
    async def _decrypt_mqa_file(in_path, encryption_key):
        """Decrypt an MQA file.

        :param in_path:
        :param out_path:
        :param encryption_key:
        """

        # Do not change this
        master_key = "UIlTTEMmmLfGowo/UC60x2H45W6MdGgTRfo/umg4754="

        # Decode the base64 strings to ascii strings
        master_key = base64.b64decode(master_key)
        security_token = base64.b64decode(encryption_key)

        # Get the IV from the first 16 bytes of the securityToken
        iv = security_token[:16]
        encrypted_st = security_token[16:]

        # Initialize decryptor
        decryptor = AES.new(master_key, AES.MODE_CBC, iv)

        # Decrypt the security token
        decrypted_st = decryptor.decrypt(encrypted_st)

        # Get the audio stream decryption key and nonce from the decrypted security token
        key = decrypted_st[:16]
        nonce = decrypted_st[16:24]

        counter = Counter.new(64, prefix=nonce, initial_value=0)
        decryptor = AES.new(key, AES.MODE_CTR, counter=counter)

        async with aiofiles.open(in_path, "rb") as enc_file:
            dec_bytes = decryptor.decrypt(await enc_file.read())
            return dec_bytes


class SoundcloudDownloadable(Downloadable):
    def __init__(self, session, info: dict):
        self.session = session
        self.file_type = info["type"]
        self.source = "soundcloud"
        if self.file_type == "mp3":
            self.extension = "mp3"
        elif self.file_type == "original":
            self.extension = "flac"
        else:
            raise Exception(f"Invalid file type: {self.file_type}")
        self.url = info["url"]

    async def _download(self, path, callback):
        if self.file_type == "mp3":
            await self._download_mp3(path, callback)
        else:
            await self._download_original(path, callback)

    async def _download_original(self, path: str, callback):
        downloader = BasicDownloadable(
            self.session, self.url, "flac", source="soundcloud"
        )
        await downloader.download(path, callback)
        self.size = downloader.size
        engine = converter.FLAC(path)
        await engine.convert(path)

    async def _download_mp3(self, path: str, callback):
        # TODO: make progress bar reflect bytes
        resp = await self.session.get(self.url)
        content = resp.text

        parsed_m3u = m3u8.loads(content)
        self._size = len(parsed_m3u.segments)
        segment_count = len(parsed_m3u.segments)
        tasks = [
            asyncio.create_task(self._download_segment(i, segment.uri))
            for i, segment in enumerate(parsed_m3u.segments)
        ]

        segment_paths: dict[int, str] = {}
        for coro in asyncio.as_completed(tasks):
            index, downloaded_path = await coro
            segment_paths[index] = downloaded_path
            callback(1)

        ordered_paths = [segment_paths[i] for i in range(segment_count)]
        await concat_audio_files(ordered_paths, path, "mp3")

    async def _download_segment(self, index: int, segment_uri: str) -> tuple[int, str]:
        tmp = generate_temp_path(segment_uri)
        resp = await self.session.get(segment_uri)
        resp.raise_for_status()
        async with aiofiles.open(tmp, "wb") as file:
            await file.write(resp.content)
        return index, tmp

    async def size(self) -> int:
        if self.file_type == "mp3":
            resp = await self.session.get(self.url)
            parsed_m3u = m3u8.loads(resp.text)
            self._size = len(parsed_m3u.segments)
        return await super().size()


async def concat_audio_files(paths: list[str], out: str, ext: str, max_files_open=128):
    """Concatenate audio files using FFmpeg. Batched by max files open.

    Recurses log_{max_file_open}(len(paths)) times.
    """
    if shutil.which("ffmpeg") is None:
        raise Exception("FFmpeg must be installed.")

    # Base case
    if len(paths) == 1:
        shutil.move(paths[0], out)
        return

    it = iter(paths)
    num_batches = len(paths) // max_files_open + (
        1 if len(paths) % max_files_open != 0 else 0
    )
    tempdir = tempfile.gettempdir()
    outpaths = [
        os.path.join(
            tempdir,
            f"__streamrip_ffmpeg_{hash(paths[i * max_files_open])}.{ext}",
        )
        for i in range(num_batches)
    ]

    for p in outpaths:
        try:
            os.remove(p)  # in case of failure
        except FileNotFoundError:
            pass

    proc_futures = []
    for i in range(num_batches):
        command = (
            "ffmpeg",
            "-i",
            f"concat:{'|'.join(itertools.islice(it, max_files_open))}",
            "-acodec",
            "copy",
            "-loglevel",
            "warning",
            outpaths[i],
        )
        fut = asyncio.create_subprocess_exec(*command, stderr=asyncio.subprocess.PIPE)
        proc_futures.append(fut)

    # Create all processes concurrently
    processes = await asyncio.gather(*proc_futures)

    # wait for all of them to finish
    await asyncio.gather(*[p.communicate() for p in processes])
    for proc in processes:
        if proc.returncode != 0:
            raise Exception(
                f"FFMPEG returned with status code {proc.returncode} error: {proc.stderr} output: {proc.stdout}",
            )

    # Recurse on remaining batches
    await concat_audio_files(outpaths, out, ext)
