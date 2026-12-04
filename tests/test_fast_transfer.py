import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telethon.tl.functions.upload import GetFileRequest, SaveBigFilePartRequest
from telethon.tl.types import (
    Document,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    InputFileBig,
    upload,
)

import fast_transfer


class FakeDC:
    def __init__(self, id: int = 2):
        self.id = id
        self.ip_address = "127.0.0.1"
        self.port = 443


class FakeSession:
    def __init__(self, dc_id: int = 1):
        self.dc_id = dc_id
        self.auth_key = b"k" * 256


class FakeDownloadSender:
    def __init__(self, payload: bytes, requested: list[int], cdn_redirect: bool = False):
        self.auth_key = b"k" * 256
        self.payload = payload
        self.requested = requested
        self.cdn_redirect = cdn_redirect
        self.disconnected = False

    async def connect(self, conn):
        return None

    async def disconnect(self):
        self.disconnected = True

    async def send(self, request):
        if isinstance(request, GetFileRequest):
            self.requested.append(request.offset)
            if self.cdn_redirect:
                raise upload.FileCdnRedirect(
                    dc_id=2,
                    file_token=b"tok",
                    encryption_key=b"\x01" * 32,
                    encryption_iv=b"\x02" * 16,
                    file_hashes=[],
                )
            delay = 0.015 if (request.offset // request.limit) % 2 == 0 else 0.002
            await asyncio.sleep(delay)
            chunk = self.payload[request.offset : request.offset + request.limit]
            return upload.File(type=SimpleNamespace(), mtime=0, bytes=chunk)
        return None


class FakeParallelDownloadClient:
    """Telethon-like client stub supporting _borrow_exported_sender and _call."""

    def __init__(self, payload: bytes, home_dc: int = 1, cdn_redirect: bool = False):
        self.payload = payload
        self.session = FakeSession(home_dc)
        self.cdn_redirect = cdn_redirect
        self.requested_offsets: list[int] = []
        self.returned_senders: list[object] = []
        self.extra_senders: list[FakeDownloadSender] = []
        self.fallback_calls: list[tuple] = []
        self._log = MagicMock()
        self._init_request = None

    def _connection(self, ip, port, dc_id, loggers=None, proxy=None, local_addr=None):
        return (ip, port, dc_id)

    async def _get_dc(self, dc_id: int):
        return FakeDC(dc_id)

    async def _borrow_exported_sender(self, dc_id: int):
        return FakeDownloadSender(self.payload, self.requested_offsets, self.cdn_redirect)

    async def _return_exported_sender(self, sender):
        self.returned_senders.append(sender)

    async def _call(self, sender, request, ordered=False):
        return await sender.send(request)

    def make_extra_sender(self, auth_key, loggers=None):
        s = FakeDownloadSender(self.payload, self.requested_offsets, self.cdn_redirect)
        self.extra_senders.append(s)
        return s

    async def download_media(self, msg, file=None):
        self.fallback_calls.append((msg, file))
        Path(file).write_bytes(self.payload)
        return str(file)


class FakeUploadSender:
    def __init__(self, parts: dict[tuple[int, int], bytes]):
        self.auth_key = b"k" * 256
        self.parts = parts
        self.disconnected = False

    async def connect(self, conn):
        return None

    async def disconnect(self):
        self.disconnected = True

    async def send(self, request):
        if isinstance(request, SaveBigFilePartRequest):
            delay = 0.012 if request.file_part % 2 == 0 else 0.002
            await asyncio.sleep(delay)
            self.parts[(request.file_id, request.file_part)] = request.bytes
            return True
        return None


class FakeParallelUploadClient:
    """Telethon-like client stub capturing SaveBigFilePartRequest & send_file."""

    def __init__(self, home_dc: int = 2):
        self.session = FakeSession(home_dc)
        self.parts: dict[tuple[int, int], bytes] = {}
        self.extra_senders: list[FakeUploadSender] = []
        self.sent_calls: list[tuple] = []
        self._log = MagicMock()
        self._init_request = None

    def _connection(self, ip, port, dc_id, loggers=None, proxy=None, local_addr=None):
        return (ip, port, dc_id)

    async def _get_dc(self, dc_id: int):
        return FakeDC(dc_id)

    async def _borrow_exported_sender(self, dc_id: int):
        return FakeUploadSender(self.parts)

    async def _return_exported_sender(self, sender):
        return None

    async def _call(self, sender, request, ordered=False):
        return await sender.send(request)

    def make_extra_sender(self, auth_key, loggers=None):
        s = FakeUploadSender(self.parts)
        self.extra_senders.append(s)
        return s

    async def send_file(self, target, file, caption="", **kwargs):
        self.sent_calls.append((target, file, caption, kwargs))
        return SimpleNamespace(id=999)


def _make_doc(size: int, mime_type: str = "video/mp4", dc_id: int = 2) -> Document:
    return Document(
        id=123456789,
        access_hash=987654321,
        file_reference=b"ref",
        date=None,
        mime_type=mime_type,
        size=size,
        dc_id=dc_id,
        attributes=[
            DocumentAttributeVideo(duration=125, w=1280, h=720, supports_streaming=True),
            DocumentAttributeFilename(file_name="long_clip.mp4"),
        ],
    )


class FastTransferTests(unittest.TestCase):
    def test_ensure_fast_aes_and_libcrypto_roundtrip(self):
        backend = fast_transfer.ensure_fast_aes()
        self.assertIn(backend, {"cryptg", "libcrypto", "pyaes"})

        lib = fast_transfer._load_libcrypto()
        if lib is None:
            self.skipTest("OpenSSL libcrypto not found on host")

        key = os.urandom(32)
        iv = os.urandom(32)
        iv_copy = bytes(iv)
        plaintext = os.urandom(64 * 1024)

        enc = fast_transfer._libcrypto_encrypt_ige(lib, plaintext, key, iv)
        dec = fast_transfer._libcrypto_decrypt_ige(lib, enc, key, iv)
        self.assertEqual(dec, plaintext)
        self.assertEqual(iv, iv_copy)

        try:
            import cryptg

            self.assertEqual(enc, cryptg.encrypt_ige(plaintext, key, iv))
            self.assertEqual(dec, cryptg.decrypt_ige(enc, key, iv))
        except ImportError:
            pass

    def test_parallel_download_document_out_of_order_reassembly(self):
        payload = os.urandom(fast_transfer.PART_SIZE_BYTES * 5 + 777)
        doc = _make_doc(len(payload), dc_id=2)
        client = FakeParallelDownloadClient(payload, home_dc=1)

        with tempfile.TemporaryDirectory() as td, patch.object(
            fast_transfer, "MTProtoSender", side_effect=client.make_extra_sender
        ):
            target = Path(td) / "clip.mp4"
            out = asyncio.run(
                fast_transfer.parallel_download_document(client, doc, target, workers=4)
            )
            self.assertEqual(out, str(target))
            self.assertTrue(target.exists())
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse(target.with_name(".clip.mp4.part").exists())
            self.assertEqual(
                sorted(client.requested_offsets),
                [i * fast_transfer.PART_SIZE_BYTES for i in range(6)],
            )
            self.assertEqual(len(client.returned_senders), 1)
            self.assertTrue(all(s.disconnected for s in client.extra_senders))

    def test_fast_download_media_falls_back_on_cdn_redirect_and_mock(self):
        payload = os.urandom(fast_transfer.PART_SIZE_BYTES * 5 + 123)
        doc = _make_doc(len(payload), dc_id=2)
        msg = SimpleNamespace(id=42, document=doc, media=SimpleNamespace(document=doc))

        cdn_client = FakeParallelDownloadClient(payload, home_dc=1, cdn_redirect=True)
        with tempfile.TemporaryDirectory() as td, patch.object(
            fast_transfer, "MTProtoSender", side_effect=cdn_client.make_extra_sender
        ):
            target = Path(td) / "cdn.mp4"
            out = asyncio.run(
                fast_transfer.fast_download_media(cdn_client, msg, target, workers=4)
            )
            self.assertEqual(out, str(target))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(len(cdn_client.fallback_calls), 1)

        mock_client = MagicMock()
        mock_client.download_media = AsyncMock(side_effect=lambda m, file: file)
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "mock.mp4"
            out = asyncio.run(fast_transfer.fast_download_media(mock_client, msg, target))
            self.assertEqual(out, str(target))
            mock_client.download_media.assert_awaited_once()

    def test_parallel_upload_file_and_fast_send_file_preserves_video_attrs(self):
        payload = os.urandom(fast_transfer.PART_SIZE_BYTES * 5 + 321)
        source_doc = _make_doc(len(payload), mime_type="video/mp4")
        client = FakeParallelUploadClient(home_dc=2)

        with tempfile.TemporaryDirectory() as td, patch.object(
            fast_transfer, "MTProtoSender", side_effect=client.make_extra_sender
        ):
            src = Path(td) / "upload_clip.mp4"
            src.write_bytes(payload)

            await_res = asyncio.run(
                fast_transfer.fast_send_file(
                    client,
                    target=777,
                    path=str(src),
                    mtype="video",
                    caption="Fast upload",
                    source_doc=source_doc,
                    workers=4,
                    supports_streaming=True,
                )
            )
            self.assertEqual(await_res.id, 999)
            self.assertEqual(len(client.sent_calls), 1)
            target, uploaded_handle, caption, kwargs = client.sent_calls[0]
            self.assertEqual(target, 777)
            self.assertEqual(caption, "Fast upload")
            self.assertIsInstance(uploaded_handle, InputFileBig)
            self.assertEqual(uploaded_handle.parts, 6)
            self.assertEqual(uploaded_handle.name, "upload_clip.mp4")
            self.assertEqual(kwargs.get("mime_type"), "video/mp4")
            self.assertTrue(
                any(isinstance(a, DocumentAttributeVideo) for a in kwargs.get("attributes", []))
            )

            fid = uploaded_handle.id
            reassembled = b"".join(client.parts[(fid, i)] for i in range(6))
            self.assertEqual(reassembled, payload)
            self.assertTrue(all(s.disconnected for s in client.extra_senders))


if __name__ == "__main__":
    unittest.main()
