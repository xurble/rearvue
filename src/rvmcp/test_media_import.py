import base64
import hashlib
import io
import shutil
import struct
import subprocess
import tempfile
from datetime import timedelta
from itertools import count
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from starlette.testclient import TestClient

from rvservices.rss_service import mirror_rss
from rvsite.models import RVItem, RVMedia, RVService

from .jobs import run_one_job
from .media_import import purge_expired_media_uploads
from .models import MCPClient, MCPMediaChunk, MCPMediaUpload
from .services import create_item
from .tests import MCPTestMixin


@override_settings(ALLOWED_HOSTS=["testserver", "archive.example", "private.example"])
class MediaImportTransportTests(MCPTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        from rearvue.asgi import RearVueASGIApplication, django_application

        from .server import create_mcp_application

        self.service.type = RVService.Type.RSS
        self.service.save(update_fields=["type"])
        self.storage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_STORE=self.storage, MCP_GENERATED_ROOT=self.storage / "managed"))
        application = RearVueASGIApplication(django_application, create_mcp_application())
        self.transport = self.enterContext(TestClient(application))
        self.next_call_id = count(1)
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        }

    def call(self, name, *, error=None, headers=None, **arguments):
        response = self.transport.post(
            "/mcp",
            headers=self.headers if headers is None else headers,
            json={
                "jsonrpc": "2.0", "id": next(self.next_call_id), "method": "tools/call",
                "params": {"name": f"rearvue_v1_{name}", "arguments": arguments},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertIn("structuredContent", result, result)
        body = result["structuredContent"]
        if error:
            self.assertEqual(body["error"]["code"], error, body)
        else:
            self.assertTrue(body["ok"], body)
        return body

    def begin(self, item_id, content, **kwargs):
        kwargs.setdefault("size", len(content))
        kwargs.setdefault("sha256", hashlib.sha256(content).hexdigest())
        return self.call("begin_media_upload", item_id=item_id, **kwargs)

    def append(self, upload, offset, content, **kwargs):
        return self.call(
            "append_media_upload", upload_id=upload["upload_id"], offset=offset,
            content_base64=base64.b64encode(content).decode(), **kwargs,
        )

    def upload(self, upload, content):
        for offset in range(upload["received_bytes"], len(content), upload["chunk_bytes"]):
            self.append(upload, offset, content[offset : offset + upload["chunk_bytes"]])
        return self.call("commit_media_upload", upload_id=upload["upload_id"])["media"]

    def finalize(self, item, media, **kwargs):
        return self.call(
            "finalize_item_media", item_id=item["id"], expected_revision=item["revision"],
            media=[{"id": row["id"], "revision": row["revision"]} for row in media],
            idempotency_key=f"finish-{item['id']}", **kwargs,
        )

    def archive(self, url, *, method="GET", host="archive.example", **headers):
        return self.transport.request(method, url, headers={"Host": host, **headers})

    @staticmethod
    def image(color="green"):
        buffer = io.BytesIO()
        Image.new("RGB", (24, 16), color).save(buffer, "PNG")
        return buffer.getvalue()

    def video_originals(self):
        staging = Path(self.enterContext(tempfile.TemporaryDirectory()))
        video_path = staging / "original.mp4"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
                "-i", "color=blue:size=160x90:rate=10:duration=1",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-movflags", "+faststart", "-shortest", str(video_path),
            ],
            check=True, timeout=20,
        )
        small = video_path.read_bytes()
        free_box_size = 9_550_980 - len(small)
        large = small + struct.pack(">I4s", free_box_size, b"free") + bytes(free_box_size - 8)
        video_path.write_bytes(large)
        audio_streams = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            timeout=10,
        )
        self.assertEqual(audio_streams.strip(), b"aac")
        return small, large

    @skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required for the MP4 test")
    def test_repairs_two_rss_placeholders_and_imports_a_large_original_through_mcp(self):
        small, large = self.video_originals()
        limits = self.call("discover")["limits"]
        self.assertGreater(limits["maximum_media_bytes"], len(large))
        self.assertLess(limits["maximum_inline_media_bytes"], len(large))
        self.assertLess(4 * ((limits["maximum_media_chunk_bytes"] + 2) // 3), limits["maximum_request_body_bytes"])

        transfers = []
        for day in (2, 3):
            existing = create_item(self.client, self.payload(
                f"rss-{day}", title=f"RSS video {day}", datetime_created=f"2025-01-0{day}T03:04:05+00:00",
            ))
            placeholder = RVMedia.objects.create(item=existing, media_type=2)
            transfers.append((existing.id, small, {"media_id": placeholder.id, "expected_revision": placeholder.revision}))

        missing_post = self.payload("rss-4", title="Missing RSS video", datetime_created="2025-01-04T03:04:05+00:00")
        imported = self.call("upsert_item", item=missing_post)
        self.assertTrue(imported["created"])
        self.assertEqual(imported["item"]["mirror_state"], 0)
        transfers.append((imported["item"]["id"], large, {"attachment_key": "tiktok-video"}))

        finished_items = []
        for day, (item_id, original, target) in enumerate(transfers, start=2):
            item = self.call("get_item", item_id=item_id, include_media=True)["item"]
            if item["media"]:
                self.finalize(item, item["media"], error="media_incomplete")
            upload = self.begin(item_id, original, **target)
            self.call("commit_media_upload", upload_id=upload["upload_id"], error="upload_incomplete")
            chunk = original[:upload["chunk_bytes"]]
            first = self.append(upload, 0, chunk)
            self.assertEqual(first, self.append(upload, 0, chunk))
            resumed = self.begin(item_id, original, **target)
            self.assertEqual(resumed, first)
            media = self.upload(resumed, original)
            self.assertEqual(self.call("commit_media_upload", upload_id=upload["upload_id"])["media"], media)
            if "media_id" in target:
                self.assertEqual(media["id"], target["media_id"])
            completed = self.finalize(item, [media])["item"]
            self.assertEqual(self.finalize(item, [media])["item"], completed)
            self.assertEqual(completed["mirror_state"], 2)
            self.assertTrue(completed["mcp_media_completed"])
            self.assertEqual(completed["datetime_created"], item["datetime_created"])
            self.assertEqual(completed["caption"], item["caption"])
            original_url = f"/archive-media/{media['id']}/original/"
            poster_url = f"/archive-media/{media['id']}/thumbnail/"
            self.assertIn(poster_url, self.archive("/rv/2025/").text)
            for url in (f"/rv/2025/1/{day}/", f"/rv/2025/1/{day}/{completed['slug']}/"):
                page = self.archive(url)
                self.assertEqual(page.status_code, 200)
                self.assertIn(original_url, page.text)
                self.assertIn(poster_url, page.text)
            playback = self.archive(original_url)
            self.assertEqual(playback.content, original)
            self.assertEqual(playback.headers["Content-Type"], "video/mp4")
            self.assertEqual(playback.headers["Cache-Control"], "no-store")
            stored = RVMedia.objects.get(pk=media["id"])
            self.assertEqual((self.storage / stored.original_media).read_bytes(), original)
            self.assertEqual(self.transport.get(media["download_url"], headers=self.headers).content, original)
            poster = self.archive(poster_url)
            self.assertEqual(poster.headers["Content-Type"], "image/jpeg")
            with Image.open(io.BytesIO(poster.content)) as image:
                image.verify()
            head = self.archive(original_url, method="HEAD")
            self.assertEqual(head.headers["Content-Length"], str(len(original)))
            self.assertEqual(head.content, b"")
            seek = self.archive(original_url, Range="bytes=20-99")
            self.assertEqual(seek.status_code, 206)
            self.assertEqual(seek.headers["Content-Range"], f"bytes 20-99/{len(original)}")
            self.assertEqual(seek.content, original[20:100])
            self.assertEqual(self.archive(original_url, Range="bytes=-10").content, original[-10:])
            self.assertEqual(self.archive(original_url, Range="bytes=999999999-").status_code, 416)
            self.assertEqual(self.archive(original_url, host="private.example").status_code, 404)
            finished_items.append((completed, media, original_url, poster_url))

        self.assertFalse(self.call("upsert_item", item=missing_post)["created"])
        MCPMediaUpload.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        purge_expired_media_uploads()
        self.assertFalse(MCPMediaUpload.objects.exists())
        self.assertFalse(MCPMediaChunk.objects.exists())
        for (_, original, target), (completed, media, _, _) in zip(transfers, finished_items, strict=True):
            retry = self.begin(completed["id"], original, **target)
            self.assertIsNone(retry["upload_id"])
            self.assertEqual(retry["media"]["id"], media["id"])
            self.assertEqual(RVMedia.objects.filter(item_id=completed["id"]).count(), 1)

        completed, media, original_url, poster_url = finished_items[-1]
        job = self.call(
            "submit_processing", domain_id=self.domain.id, operation="media_mirror",
            selector={"item_ids": [completed["id"]]},
        )
        self.assertTrue(run_one_job("media-import-test"))
        result = self.call("get_job", job_id=job["job"]["id"])["job"]["result"]
        self.assertEqual((result["skipped"], result["failed"]), (1, 0))
        self.assertEqual(self.call("get_media", media_id=media["id"])["media"], media)

        self.call("update_item", item_id=completed["id"], patch={
            "expected_revision": completed["revision"], "public": False,
        })
        self.assertEqual(self.archive(original_url).status_code, 404)
        self.assertEqual(self.archive(poster_url).status_code, 404)
        self.assertNotIn(original_url, self.archive("/rv/2025/1/4/").text)
        archive_owner = Client()
        archive_owner.force_login(self.domain.owner)
        owner_response = archive_owner.get(original_url, HTTP_HOST="archive.example")
        self.assertEqual(b"".join(owner_response.streaming_content), large)

    def test_failed_or_stale_replacement_preserves_media_and_finalization_can_retry(self):
        item = self.call("create_item", item=self.payload(public=False))["item"]
        original, blue = self.image(), self.image("blue")
        media = self.call("create_media", media={
            "item_id": item["id"], "content_base64": base64.b64encode(original).decode(),
        })["media"]
        replacement = {"media_id": media["id"], "expected_revision": media["revision"]}
        self.begin(item["id"], blue, error="limit_exceeded", size=settings.MCP_MAX_MEDIA_BYTES + 1, **replacement)
        self.begin(item["id"], blue, error="revision_conflict", media_id=media["id"], expected_revision=1)

        wrong = self.begin(item["id"], blue, sha256="0" * 64, **replacement)
        self.append(wrong, 0, blue[:-1], error="validation_error")
        self.append(wrong, 0, blue)
        self.append(wrong, 0, bytes(len(blue)), error="idempotency_conflict")
        self.call("commit_media_upload", upload_id=wrong["upload_id"], error="checksum_mismatch")
        self.assertFalse(MCPMediaUpload.objects.filter(pk=wrong["upload_id"]).exists())

        upload = self.begin(item["id"], blue, **replacement)
        foreign_client = MCPClient(name="another-owner", scopes=["domain:owner"])
        foreign_token = foreign_client.rotate_token()
        foreign_client.save()
        foreign_client.domains.add(self.domain)
        self.append(upload, 0, blue, error="not_found", headers={
            **self.headers, "Authorization": f"Bearer {foreign_token}",
        })
        self.client.domains.remove(self.domain)
        self.append(upload, 0, blue, error="not_found")
        self.call("commit_media_upload", upload_id=upload["upload_id"], error="not_found")
        self.client.domains.add(self.domain)
        self.append(upload, 0, blue)

        stored = RVMedia.objects.get(pk=media["id"])
        previous_files = set(self.storage.rglob("*.*"))
        with patch("rvmcp.capabilities._media_poster", side_effect=OSError("disk temporarily unavailable")):
            self.call("commit_media_upload", upload_id=upload["upload_id"], error="internal_error")
        self.assertEqual(set(self.storage.rglob("*.*")), previous_files)
        self.assertEqual((self.storage / stored.original_media).read_bytes(), original)
        self.assertEqual(self.call("get_media", media_id=media["id"])["media"], media)

        concurrent = self.call("update_media", media_id=media["id"], patch={
            "expected_revision": media["revision"],
            "content_base64": base64.b64encode(self.image("red")).decode(),
        })["media"]
        self.call("commit_media_upload", upload_id=upload["upload_id"], error="revision_conflict")
        self.finalize(item, [media], error="revision_conflict")
        stored.refresh_from_db()
        poster = self.storage / stored.thumbnail
        backup = poster.read_bytes()
        poster.unlink()
        self.finalize(item, [concurrent], error="media_incomplete")
        self.assertEqual(self.archive(f"/archive-media/{media['id']}/original/").status_code, 404)
        poster.write_bytes(backup)
        completed = self.finalize(item, [concurrent])["item"]
        self.assertFalse(completed["public"])
        self.assertEqual(completed["mirror_state"], 2)

    def test_expiry_quota_and_stale_provider_selection(self):
        item = create_item(self.client, self.payload())
        stale_candidate = RVItem.objects.get(pk=item.pk)
        png = self.image()
        with override_settings(MCP_MAX_ACTIVE_MEDIA_UPLOADS=1):
            first = self.begin(item.id, png, attachment_key="abandoned")
            self.begin(item.id, png, attachment_key="second", error="limit_exceeded")
            MCPMediaUpload.objects.filter(pk=first["upload_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
            self.append(first, 0, png, error="upload_expired")
            upload = self.begin(item.id, png, attachment_key="second")
        committed = self.upload(upload, png)
        self.assertFalse(MCPMediaUpload.objects.filter(pk=first["upload_id"]).exists())
        with patch("rvservices.rss_service.Post.objects.get") as provider_fetch:
            self.assertEqual(mirror_rss(specific_item=stale_candidate).failed, 0)
            provider_fetch.assert_not_called()
        self.assertTrue(RVMedia.objects.filter(pk=committed["id"]).exists())
