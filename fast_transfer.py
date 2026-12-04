"""High-speed parallel MTProto media downloader/uploader and OpenSSL AES-IGE shim."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.util
import logging
import math
import os
from pathlib import Path
import random
from typing import Any

from telethon import errors
from telethon.network import MTProtoSender
from telethon.tl import functions, types

log = logging.getLogger("archiver.fast")

PART_SIZE_BYTES = 512 * 1024  # 512 KB max MTProto chunk size
MIN_PARALLEL_BYTES = 2 * 1024 * 1024  # Use parallel workers for files >= 2 MB

_FAST_AES_INITIALIZED = False


def _load_libcrypto():
    """Locate and load OpenSSL libcrypto (which exports AES_ige_encrypt on OpenSSL 3)."""
    candidates: list[str] = []
    prefix = os.environ.get("PREFIX", "").strip()
    if prefix:
        candidates.extend(
            [
                str(Path(prefix) / "lib" / "libcrypto.so.3"),
                str(Path(prefix) / "lib" / "libcrypto.so"),
            ]
        )
    candidates.extend(
        [
            "/data/data/com.termux/files/usr/lib/libcrypto.so.3",
            "/data/data/com.termux/files/usr/lib/libcrypto.so",
        ]
    )
    found = ctypes.util.find_library("crypto")
    if found:
        candidates.append(found)
    candidates.extend(["libcrypto.so.3", "libcrypto.so", "libcrypto.dylib"])

    for cand in candidates:
        if not cand:
            continue
        try:
            lib = ctypes.CDLL(cand)
            if (
                hasattr(lib, "AES_ige_encrypt")
                and hasattr(lib, "AES_set_encrypt_key")
                and hasattr(lib, "AES_set_decrypt_key")
            ):
                return lib
        except OSError:
            continue
    return None


class _AESKey(ctypes.Structure):
    _fields_ = [
        ("rd_key", ctypes.c_uint32 * 60),
        ("rounds", ctypes.c_uint),
    ]


def _libcrypto_decrypt_ige(lib, cipher_text: bytes, key: bytes, iv: bytes) -> bytes:
    n = len(cipher_text)
    if n == 0:
        return b""
    aes_key = _AESKey()
    key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
    iv_buf = (ctypes.c_ubyte * len(iv)).from_buffer_copy(iv)
    in_buf = (ctypes.c_ubyte * n).from_buffer_copy(cipher_text)
    out_buf = (ctypes.c_ubyte * n)()
    lib.AES_set_decrypt_key(key_buf, ctypes.c_int(8 * len(key)), ctypes.byref(aes_key))
    lib.AES_ige_encrypt(
        ctypes.byref(in_buf),
        ctypes.byref(out_buf),
        ctypes.c_size_t(n),
        ctypes.byref(aes_key),
        ctypes.byref(iv_buf),
        ctypes.c_int(0),
    )
    return bytes(out_buf)


def _libcrypto_encrypt_ige(lib, plain_text: bytes, key: bytes, iv: bytes) -> bytes:
    padding = len(plain_text) % 16
    if padding:
        plain_text = plain_text + os.urandom(16 - padding)
    n = len(plain_text)
    if n == 0:
        return b""
    aes_key = _AESKey()
    key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
    iv_buf = (ctypes.c_ubyte * len(iv)).from_buffer_copy(iv)
    in_buf = (ctypes.c_ubyte * n).from_buffer_copy(plain_text)
    out_buf = (ctypes.c_ubyte * n)()
    lib.AES_set_encrypt_key(key_buf, ctypes.c_int(8 * len(key)), ctypes.byref(aes_key))
    lib.AES_ige_encrypt(
        ctypes.byref(in_buf),
        ctypes.byref(out_buf),
        ctypes.c_size_t(n),
        ctypes.byref(aes_key),
        ctypes.byref(iv_buf),
        ctypes.c_int(1),
    )
    return bytes(out_buf)


def ensure_fast_aes() -> str:
    """Ensure Telethon uses C/Rust AES-IGE instead of slow pure-Python pyaes."""
    global _FAST_AES_INITIALIZED
    from telethon.crypto import aes as tl_aes
    from telethon.crypto import libssl as tl_libssl

    if getattr(tl_aes, "cryptg", None) is not None:
        _FAST_AES_INITIALIZED = True
        return "cryptg"
    if getattr(tl_libssl, "decrypt_ige", None) is not None:
        _FAST_AES_INITIALIZED = True
        return "libssl"
    if _FAST_AES_INITIALIZED:
        return "libcrypto"

    lib = _load_libcrypto()
    if lib is None:
        return "pyaes"

    def _fast_decrypt_ige(cipher_text: bytes, key: bytes, iv: bytes) -> bytes:
        return _libcrypto_decrypt_ige(lib, cipher_text, key, iv)

    def _fast_encrypt_ige(plain_text: bytes, key: bytes, iv: bytes) -> bytes:
        return _libcrypto_encrypt_ige(lib, plain_text, key, iv)

    tl_aes.AES.decrypt_ige = staticmethod(_fast_decrypt_ige)
    tl_aes.AES.encrypt_ige = staticmethod(_fast_encrypt_ige)
    tl_libssl.decrypt_ige = _fast_decrypt_ige
    tl_libssl.encrypt_ige = _fast_encrypt_ige
    _FAST_AES_INITIALIZED = True
    log.debug("Enabled OpenSSL libcrypto AES-IGE acceleration")
    return "libcrypto"


def _is_real_client(client) -> bool:
    from unittest.mock import NonCallableMock

    if client is None or isinstance(client, NonCallableMock):
        return False
    return (
        hasattr(client, "session")
        and callable(getattr(client, "_borrow_exported_sender", None))
        and callable(getattr(client, "_call", None))
        and hasattr(client, "_connection")
        and hasattr(client, "_log")
        and callable(getattr(client, "_get_dc", None))
    )


async def _open_parallel_senders(client, dc_id: int, count: int) -> tuple[list[Any], Any]:
    """Open `count` MTProto senders for `dc_id`, returning (all_senders, borrowed_sender0)."""
    home_dc = getattr(client.session, "dc_id", None)
    dc = await client._get_dc(dc_id)
    borrowed0 = None
    extra_senders: list[Any] = []

    if dc_id != home_dc:
        borrowed0 = await client._borrow_exported_sender(dc_id)
        senders = [borrowed0]
        auth_key = borrowed0.auth_key
    else:
        auth_key = client.session.auth_key
        s0 = MTProtoSender(auth_key, loggers=client._log)
        await s0.connect(
            client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=client._log,
                proxy=getattr(client, "_proxy", None),
                local_addr=getattr(client, "_local_addr", None),
            )
        )
        init_req = getattr(client, "_init_request", None)
        if init_req is not None:
            from telethon.tl.alltlobjects import LAYER

            await s0.send(functions.InvokeWithLayerRequest(LAYER, init_req))
        extra_senders.append(s0)
        senders = [s0]

    for _ in range(max(0, count - 1)):
        s = MTProtoSender(auth_key, loggers=client._log)
        await s.connect(
            client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=client._log,
                proxy=getattr(client, "_proxy", None),
                local_addr=getattr(client, "_local_addr", None),
            )
        )
        init_req = getattr(client, "_init_request", None)
        if init_req is not None:
            from telethon.tl.alltlobjects import LAYER

            await s.send(functions.InvokeWithLayerRequest(LAYER, init_req))
        extra_senders.append(s)
        senders.append(s)

    return senders, (borrowed0, extra_senders)


async def _close_parallel_senders(client, handle: tuple[Any, list[Any]] | None) -> None:
    if not handle:
        return
    borrowed0, extra_senders = handle
    for s in extra_senders:
        with contextlib.suppress(Exception):
            await s.disconnect()
    if borrowed0 is not None and hasattr(client, "_return_exported_sender"):
        with contextlib.suppress(Exception):
            await client._return_exported_sender(borrowed0)


async def parallel_download_document(
    client,
    doc,
    target_path: Path,
    workers: int = 6,
) -> str | None:
    """Download a Telethon Document >= 2 MB in parallel across multiple DC connections."""
    file_size = getattr(doc, "size", None)
    dc_id = getattr(doc, "dc_id", None)
    doc_id = getattr(doc, "id", None)
    access_hash = getattr(doc, "access_hash", None)
    if (
        not isinstance(file_size, int)
        or file_size < MIN_PARALLEL_BYTES
        or not isinstance(dc_id, int)
        or not isinstance(doc_id, int)
        or access_hash is None
    ):
        return None

    total_parts = math.ceil(file_size / PART_SIZE_BYTES)
    worker_count = min(max(2, workers if file_size >= 10 * 1024 * 1024 else 4), total_parts)

    location = types.InputDocumentFileLocation(
        id=doc_id,
        access_hash=access_hash,
        file_reference=getattr(doc, "file_reference", None) or b"",
        thumb_size="",
    )

    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.part")

    queue: asyncio.Queue[int] = asyncio.Queue()
    for part_idx in range(total_parts):
        queue.put_nowait(part_idx)

    sender_handle = None
    try:
        senders, sender_handle = await _open_parallel_senders(client, dc_id, worker_count)
        with open(tmp_path, "wb") as fh:
            fh.truncate(file_size)
            write_lock = asyncio.Lock()

            async def worker(sender):
                while True:
                    try:
                        part_idx = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    offset = part_idx * PART_SIZE_BYTES
                    req = functions.upload.GetFileRequest(
                        location=location,
                        offset=offset,
                        limit=PART_SIZE_BYTES,
                    )
                    res = await client._call(sender, req)
                    if isinstance(res, types.upload.FileCdnRedirect):
                        raise RuntimeError("CDN redirect requires standard Telethon fallback")
                    chunk = getattr(res, "bytes", b"") or b""
                    if not chunk:
                        continue
                    async with write_lock:
                        fh.seek(offset)
                        fh.write(chunk)

            await asyncio.gather(*(worker(s) for s in senders))

        if tmp_path.stat().st_size == 0:
            raise RuntimeError("Empty parallel download")
        tmp_path.replace(target_path)
        return str(target_path)
    except Exception as exc:  # noqa: BLE001
        log.debug("parallel download fallback triggered: %s", exc)
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        return None
    finally:
        await _close_parallel_senders(client, sender_handle)


async def fast_download_media(client, msg, target_path: Path, workers: int = 6) -> str | None:
    """Download message media using parallel chunks for large files, falling back safely."""
    ensure_fast_aes()
    media = getattr(msg, "media", None)
    doc = getattr(media, "document", None) if media is not None else None
    if doc is not None and _is_real_client(client):
        fast_path = await parallel_download_document(client, doc, Path(target_path), workers=workers)
        if fast_path:
            return fast_path
    return await client.download_media(msg, file=str(target_path))


async def parallel_upload_file(client, file_path: Path, workers: int = 6):
    """Upload a local file >= 2 MB in parallel across multiple MTProto senders."""
    p = Path(file_path)
    if not p.is_file():
        return None
    file_size = p.stat().st_size
    if file_size < MIN_PARALLEL_BYTES or not _is_real_client(client):
        return None

    home_dc = getattr(client.session, "dc_id", None)
    if not isinstance(home_dc, int):
        return None

    total_parts = math.ceil(file_size / PART_SIZE_BYTES)
    worker_count = min(max(2, workers if file_size >= 10 * 1024 * 1024 else 4), total_parts)
    file_id = random.getrandbits(63)

    queue: asyncio.Queue[int] = asyncio.Queue()
    for part_idx in range(total_parts):
        queue.put_nowait(part_idx)

    sender_handle = None
    try:
        senders, sender_handle = await _open_parallel_senders(client, home_dc, worker_count)
        with open(p, "rb") as fh:
            read_lock = asyncio.Lock()

            async def worker(sender):
                while True:
                    try:
                        part_idx = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    offset = part_idx * PART_SIZE_BYTES
                    async with read_lock:
                        fh.seek(offset)
                        chunk = fh.read(PART_SIZE_BYTES)
                    req = functions.upload.SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        file_total_parts=total_parts,
                        bytes=chunk,
                    )
                    ok = await client._call(sender, req)
                    if not ok:
                        raise RuntimeError(f"SaveBigFilePartRequest failed at part {part_idx}")

            await asyncio.gather(*(worker(s) for s in senders))

        return types.InputFileBig(id=file_id, parts=total_parts, name=p.name)
    except Exception as exc:  # noqa: BLE001
        log.debug("parallel upload fallback triggered: %s", exc)
        return None
    finally:
        await _close_parallel_senders(client, sender_handle)


async def fast_send_file(
    client,
    target,
    path: str | list[str],
    mtype: str | None = None,
    caption: str = "",
    source_doc=None,
    workers: int = 6,
    **kwargs,
):
    """Send a media file using parallel upload for large single videos/files."""
    ensure_fast_aes()
    send_kw = dict(kwargs)
    send_kw.setdefault("supports_streaming", (mtype == "video"))
    if isinstance(path, str) and _is_real_client(client):
        p = Path(path)
        if p.is_file() and p.stat().st_size >= MIN_PARALLEL_BYTES:
            uploaded = await parallel_upload_file(client, p, workers=workers)
            if uploaded is not None:
                up_kw = dict(send_kw)
                if source_doc is not None and "attributes" not in up_kw:
                    attrs = [
                        a
                        for a in (getattr(source_doc, "attributes", None) or [])
                        if isinstance(a, (types.DocumentAttributeVideo, types.DocumentAttributeAudio))
                    ]
                    if attrs:
                        up_kw["attributes"] = attrs
                if source_doc is not None and "mime_type" not in up_kw:
                    mime = getattr(source_doc, "mime_type", None)
                    if mime:
                        up_kw["mime_type"] = mime
                try:
                    return await client.send_file(
                        target,
                        uploaded,
                        caption=caption,
                        file_size=p.stat().st_size,
                        **up_kw,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.debug("send_file with InputFileBig fallback: %s", exc)
    return await client.send_file(
        target,
        path,
        caption=caption,
        **send_kw,
    )
