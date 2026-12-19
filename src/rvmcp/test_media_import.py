import base64
import hashlib
import io
import json
import shutil
import struct
import subprocess
import tempfile
import threading
import uuid
from contextlib import ExitStack
from datetime import timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests
from django.conf import settings
from django.db import DatabaseError, connection, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone
from feeds.models import Enclosure, Post, Source
from PIL import Image
from starlette.testclient import TestClient

from rvservices.flickr_service import _upsert_flickr_item, mirror_flickr_item
from rvservices.instagram_graph_service import mirror_instagram
from rvservices.results import (
    OperationResult,
    complete_media_replacement,
    fail_media_replacement,
    provider_media_pass,
    stage_provider_media,
)
from rvservices.rss_service import mirror_rss
from rvservices.twitter_service import _write_media_content as write_twitter_media
from rvservices.twitter_service import find_twitter_links, mirror_twitter
from rvsite.management.commands.update_content import Command as UpdateContent
from rvsite.models import RVDomain, RVItem, RVLink, RVMedia, RVService

from .capabilities import update_media as replace_media
from .destruction import confirm_delete, preview_delete
from .jobs import run_one_job
from .media_import import _has_durable_files as has_durable_files
from .media_import import (
    append_media_upload,
    begin_media_upload,
    commit_media_upload,
    finalize_item_media,
    purge_expired_media_uploads,
)
from .models import MCPClient, MCPMediaChunk, MCPMediaUpload
from .services import MCPServiceError, create_item, update_item
from .tests import MCPTestMixin


@override_settings(ALLOWED_HOSTS=["testserver", "archive.example", "private.example"])
class MediaImportTransportTests(MCPTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        from rearvue.asgi import RearVueASGIApplication, django_application

        from .server import build_application

        self.service.type = RVService.Type.RSS
        self.service.save(update_fields=["type"])
        self.storage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_STORE=self.storage, MCP_GENERATED_ROOT=self.storage / "managed"))
        application = RearVueASGIApplication(django_application, build_application())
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
            self.assertEqual(body.get("error", {}).get("code"), error, body)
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

    def test_completed_flickr_repair_follows_provider_privacy(self):
        self.service.type = RVService.Type.FLICKR
        self.service.save(update_fields=["type"])
        item = self.call("create_item", item=self.payload("flickr-1"))["item"]
        png = self.image()
        media = self.upload(self.begin(item["id"], png, attachment_key="photo"), png)
        completed = self.finalize(item, [media])["item"]
        original = f"/archive-media/{media['id']}/original/"
        poster = f"/archive-media/{media['id']}/thumbnail/"
        self.assertEqual(self.archive(original).content, png)
        self.assertEqual(self.archive(poster).status_code, 200)

        _upsert_flickr_item(self.service, {"username": "owner"}, {
            "id": item["item_id"], "title": "Private Flickr photo",
            "description": {"_content": "Updated caption"}, "ispublic": 0,
        }, int(timezone.now().timestamp()))

        current = self.call("get_item", item_id=item["id"], include_media=True)["item"]
        self.assertFalse(current["public"])
        self.assertEqual(current["title"], "Private Flickr photo")
        self.assertEqual(current["mirror_state"], completed["mirror_state"])
        self.assertTrue(current["mcp_media_completed"])
        self.assertEqual(current["media"][0]["revision"], media["revision"])
        self.assertEqual(self.archive(original).status_code, 404)
        self.assertEqual(self.archive(poster).status_code, 404)

    def test_archive_media_resolves_primary_name_before_an_alias_collision(self):
        self.domain.alt_domain = "https://private.example/"
        self.domain.save(update_fields=["alt_domain"])
        self.client.domains.add(self.other_domain)
        png = self.image()

        for service, host in ((self.service, "archive.example"), (self.other_service, "private.example")):
            item = self.call("create_item", item=self.payload(service_id=service.id))["item"]
            media = self.upload(self.begin(item["id"], png, attachment_key="photo"), png)
            self.finalize(item, [media])
            url = f"/archive-media/{media['id']}/original/"
            self.assertEqual(self.archive(url, host=host).content, png)
            other_host = "private.example" if host == "archive.example" else "archive.example"
            self.assertEqual(self.archive(url, host=other_host).status_code, 404)

    def test_begin_uses_live_attachment_after_deletion_or_replacement(self):
        item = self.call("create_item", item=self.payload())["item"]
        original, replacement = self.image(), self.image("blue")
        target = {"attachment_key": "photo"}
        upload = self.begin(item["id"], original, **target)
        initial = self.upload(upload, original)
        changed = self.call("update_media", media_id=initial["id"], patch={
            "expected_revision": initial["revision"],
            "content_base64": base64.b64encode(replacement).decode(),
        })["media"]
        self.begin(item["id"], original, error="identity_conflict", **target)
        self.assertEqual(self.begin(item["id"], replacement, **target)["media"], changed)

        replacement_upload = self.begin(
            item["id"], original, media_id=changed["id"], expected_revision=changed["revision"]
        )
        revised = self.upload(replacement_upload, original)
        changed_again = self.call("update_media", media_id=revised["id"], patch={
            "expected_revision": revised["revision"],
            "content_base64": base64.b64encode(replacement).decode(),
        })["media"]
        self.begin(
            item["id"], original, media_id=changed["id"], expected_revision=changed["revision"],
            error="revision_conflict",
        )
        self.assertEqual(
            self.call("commit_media_upload", upload_id=replacement_upload["upload_id"])["media"],
            revised,
        )

        preview = self.call(
            "preview_delete", domain_id=self.domain.id, resource="media", ids=[changed_again["id"]]
        )["preview"]
        self.call("confirm_delete", preview_id=preview["id"], confirmation_token=preview["confirmation_token"])
        restart = self.begin(item["id"], original, **target)
        self.assertIsNone(restart["media"])
        self.assertNotEqual(restart["upload_id"], upload["upload_id"])
        recreated = self.upload(restart, original)
        self.assertNotEqual(recreated["id"], initial["id"])
        self.assertEqual(RVMedia.objects.filter(item_id=item["id"]).count(), 1)
        self.assertEqual(self.call("commit_media_upload", upload_id=upload["upload_id"])["media"], initial)

    @override_settings(MCP_MAX_ACTIVE_MEDIA_UPLOADS=1)
    def test_terminal_target_conflict_releases_the_upload_quota(self):
        item = self.call("create_item", item=self.payload())["item"]
        original, replacement, concurrent = self.image(), self.image("blue"), self.image("red")
        media = self.upload(self.begin(item["id"], original, attachment_key="photo"), original)
        active = self.begin(item["id"], replacement, media_id=media["id"], expected_revision=media["revision"])
        self.append(active, 0, replacement)
        edited = self.call("update_media", media_id=media["id"], patch={
            "expected_revision": media["revision"],
            "content_base64": base64.b64encode(concurrent).decode(),
        })["media"]
        self.call("commit_media_upload", upload_id=active["upload_id"], error="revision_conflict")
        self.assertFalse(MCPMediaUpload.objects.filter(pk=active["upload_id"]).exists())
        self.assertFalse(MCPMediaChunk.objects.filter(upload_id=active["upload_id"]).exists())
        resumed = self.begin(item["id"], replacement, media_id=media["id"], expected_revision=edited["revision"])
        self.assertEqual(self.upload(resumed, replacement)["id"], media["id"])

    def test_archive_media_follows_the_public_visibility_rule_for_held_posts(self):
        self.service.hide_unmoderated = True
        self.service.save(update_fields=["hide_unmoderated"])
        png = self.image()
        urls, items = {}, {}
        for key, fields in (
            ("held", {"public": True, "moderated": False}),
            ("approved", {"public": True, "moderated": True}),
            ("private", {"public": False, "moderated": True}),
        ):
            item = self.call("create_item", item=self.payload(f"visibility-{key}", **fields))["item"]
            media = self.upload(self.begin(item["id"], png, attachment_key="photo"), png)
            self.finalize(item, [media])
            urls[key] = [f"/archive-media/{media['id']}/{variant}/" for variant in ("original", "thumbnail")]
            items[key] = item["id"]
        self.assertEqual(list(RVItem.objects.held_for_moderation().values_list("pk", flat=True)), [items["held"]])

        for url in urls["approved"]:
            self.assertEqual(self.archive(url).status_code, 200)
        self.assertEqual(self.archive(urls["approved"][0]).content, png)
        for key in ("held", "private"):
            for url in urls[key]:
                response = self.archive(url)
                self.assertEqual((response.status_code, response.content), (404, self.archive(urls["private"][0]).content))

        archive_owner = Client()
        archive_owner.force_login(self.domain.owner)
        for url in urls["held"]:
            self.assertEqual(archive_owner.get(url, HTTP_HOST="archive.example").status_code, 200)
        owner_response = archive_owner.get(urls["held"][0], HTTP_HOST="archive.example")
        self.assertEqual(b"".join(owner_response.streaming_content), png)

    @staticmethod
    def fake_mp4():
        # Passes the MP4 signature check; FFmpeg is mocked, so the payload is never decoded.
        return struct.pack(">I4s", 16, b"ftyp") + b"isom\0\0\0\0" + struct.pack(">I4s", 8, b"mdat")

    def generated_files(self):
        return sorted(path for path in (self.storage / "managed").rglob("*") if path.is_file())

    def staged(self, item_id, content, **target):
        upload = self.begin(item_id, content, **target)
        self.append(upload, 0, content)
        return upload

    def test_begin_reports_completed_media_only_when_its_files_are_present(self):
        item = self.call("create_item", item=self.payload())["item"]
        png, blue = self.image(), self.image("blue")
        media = self.upload(self.begin(item["id"], png, attachment_key="photo"), png)
        (self.storage / RVMedia.objects.get(pk=media["id"]).thumbnail).unlink()

        # The attachment key resumes as an upload that repairs the same media record.
        repair = self.begin(item["id"], png, attachment_key="photo")
        self.assertIsNotNone(repair["upload_id"])
        self.assertIsNone(repair["media"])
        repaired = self.upload(repair, png)
        self.assertEqual((repaired["id"], repaired["revision"]), (media["id"], media["revision"] + 1))
        self.assertEqual(self.begin(item["id"], png, attachment_key="photo")["media"], repaired)

        replaced = self.upload(
            self.begin(item["id"], blue, media_id=media["id"], expected_revision=repaired["revision"]), blue
        )
        (self.storage / RVMedia.objects.get(pk=media["id"]).original_media).unlink()
        # Repeating the replacement reports the current revision instead of a completed result.
        conflict = self.begin(
            item["id"], blue, media_id=media["id"], expected_revision=repaired["revision"], error="media_incomplete"
        )
        self.assertEqual(
            conflict["error"]["details"], {"media_id": media["id"], "current_revision": replaced["revision"]}
        )
        fixed = self.upload(
            self.begin(item["id"], blue, media_id=media["id"], expected_revision=replaced["revision"]), blue
        )
        self.assertEqual(fixed["id"], media["id"])
        self.assertTrue(self.finalize(item, [fixed])["item"]["mcp_media_completed"])

    @override_settings(MCP_MAX_ACTIVE_MEDIA_UPLOADS=1)
    def test_begin_releases_an_upload_whose_target_changed_after_the_client_lost_it(self):
        item = self.call("create_item", item=self.payload())["item"]
        original, replacement, concurrent = self.image(), self.image("blue"), self.image("red")
        media = self.upload(self.begin(item["id"], original, attachment_key="photo"), original)
        lost = self.staged(item["id"], replacement, media_id=media["id"], expected_revision=media["revision"])
        edited = self.call("update_media", media_id=media["id"], patch={
            "expected_revision": media["revision"],
            "content_base64": base64.b64encode(concurrent).decode(),
        })["media"]

        self.begin(
            item["id"], replacement, media_id=media["id"], expected_revision=media["revision"],
            error="revision_conflict",
        )
        self.assertFalse(MCPMediaUpload.objects.filter(pk=lost["upload_id"]).exists())
        self.assertFalse(MCPMediaChunk.objects.filter(upload_id=lost["upload_id"]).exists())
        resumed = self.begin(item["id"], replacement, media_id=media["id"], expected_revision=edited["revision"])
        self.assertEqual(self.upload(resumed, replacement)["id"], media["id"])

    @override_settings(MCP_MAX_ACTIVE_MEDIA_UPLOADS=1)
    def test_commit_releases_uploads_that_fail_media_validation(self):
        item = self.call("create_item", item=self.payload())["item"]
        unsupported = b"plain text, not a supported media signature"
        upload = self.staged(item["id"], unsupported, attachment_key="text")
        self.call("commit_media_upload", upload_id=upload["upload_id"], error="unsupported_media")
        self.assertFalse(MCPMediaUpload.objects.filter(pk=upload["upload_id"]).exists())

        video = self.fake_mp4()
        upload = self.staged(item["id"], video, attachment_key="audio-only")
        no_video_stream = subprocess.CalledProcessError(1, ["ffmpeg"])
        with patch("rvmcp.capabilities.subprocess.run", side_effect=no_video_stream):
            self.call("commit_media_upload", upload_id=upload["upload_id"], error="invalid_media")
        self.assertFalse(MCPMediaUpload.objects.filter(pk=upload["upload_id"]).exists())
        self.assertFalse(RVMedia.objects.filter(item_id=item["id"]).exists())
        self.assertEqual(self.generated_files(), [])

        png = self.image()
        upload = self.staged(item["id"], png, attachment_key="too-large")
        with override_settings(MCP_MAX_IMAGE_PIXELS=10):
            self.call("commit_media_upload", upload_id=upload["upload_id"], error="limit_exceeded")
        self.assertFalse(MCPMediaUpload.objects.filter(pk=upload["upload_id"]).exists())

        self.assertEqual(self.upload(self.begin(item["id"], png, attachment_key="photo"), png)["media_type"], 1)

    @override_settings(MCP_MAX_ACTIVE_MEDIA_UPLOADS=1)
    def test_commit_keeps_the_upload_when_the_server_refuses_its_storage_root(self):
        item = self.call("create_item", item=self.payload())["item"]
        png = self.image()
        upload = self.staged(item["id"], png, attachment_key="photo")
        chunks = list(MCPMediaChunk.objects.filter(upload_id=upload["upload_id"]).values_list("offset", "data"))
        public_root = self.storage / "media" / "mcp"
        with override_settings(MCP_GENERATED_ROOT=public_root):
            body = self.call("commit_media_upload", upload_id=upload["upload_id"], error="unsafe_path")
        self.assertFalse(body["error"]["retryable"])
        self.assertTrue(MCPMediaUpload.objects.filter(pk=upload["upload_id"], response__isnull=True).exists())
        self.assertEqual(
            list(MCPMediaChunk.objects.filter(upload_id=upload["upload_id"]).values_list("offset", "data")), chunks
        )
        self.assertFalse(RVMedia.objects.filter(item_id=item["id"]).exists())
        self.assertEqual([path for path in self.storage.rglob("*") if path.is_file()], [])

        # Once the operator corrects the setting, the same upload commits without a new transfer.
        media = self.call("commit_media_upload", upload_id=upload["upload_id"])["media"]
        self.assertEqual((self.storage / RVMedia.objects.get(pk=media["id"]).original_media).read_bytes(), png)

    def test_video_poster_failures_keep_or_release_the_upload(self):
        item = self.call("create_item", item=self.payload())["item"]
        video = self.fake_mp4()
        upload = self.staged(item["id"], video, attachment_key="video")
        for failure, code in (
            (FileNotFoundError("ffmpeg"), "poster_unavailable"),
            (subprocess.TimeoutExpired(["ffmpeg"], 15), "poster_failed"),
        ):
            with patch("rvmcp.capabilities.subprocess.run", side_effect=failure):
                body = self.call("commit_media_upload", upload_id=upload["upload_id"], error=code)
            self.assertTrue(body["error"]["retryable"])
            self.assertTrue(MCPMediaUpload.objects.filter(pk=upload["upload_id"]).exists())
            self.assertFalse(RVMedia.objects.filter(item_id=item["id"]).exists())
            self.assertEqual(self.generated_files(), [])

        poster = io.BytesIO()
        Image.new("RGB", (16, 9), "blue").save(poster, "JPEG")
        with patch("rvmcp.capabilities.subprocess.run", return_value=SimpleNamespace(stdout=poster.getvalue())):
            media = self.call("commit_media_upload", upload_id=upload["upload_id"])["media"]
        self.assertEqual(media["media_type"], 2)
        stored = RVMedia.objects.get(pk=media["id"])
        self.assertEqual((self.storage / stored.thumbnail).read_bytes(), poster.getvalue())

        other = self.staged(item["id"], video, attachment_key="no-video-stream")
        with patch("rvmcp.capabilities.subprocess.run", side_effect=subprocess.CalledProcessError(1, ["ffmpeg"])):
            body = self.call("commit_media_upload", upload_id=other["upload_id"], error="invalid_media")
        self.assertFalse(body["error"]["retryable"])
        self.assertFalse(MCPMediaUpload.objects.filter(pk=other["upload_id"]).exists())
        self.assertEqual(RVMedia.objects.filter(item_id=item["id"]).count(), 1)

    @override_settings(ALLOWED_HOSTS=["testserver", "archive.example", "feed.example"])
    def test_rss_emits_served_media_urls_with_the_public_origin_and_preserves_legacy_paths(self):
        self.domain.alt_domain = "http://feed.example/"
        self.domain.save(update_fields=["alt_domain"])
        png = self.image()
        item = self.call("create_item", item=self.payload("feed-import"))["item"]
        media = self.upload(self.begin(item["id"], png, attachment_key="photo"), png)
        self.finalize(item, [media])
        legacy = create_item(self.client, self.payload("feed-legacy"))
        RVMedia.objects.create(item=legacy, media_type=1, original_media="media/archive.example/legacy.jpg")
        private = self.call("create_item", item=self.payload("feed-private", public=False))["item"]
        private_media = self.upload(self.begin(private["id"], png, attachment_key="photo"), png)
        self.finalize(private, [private_media])

        feed_path = self.storage / "media" / self.domain.name / "rss.xml"
        feed_path.parent.mkdir(parents=True)
        UpdateContent()._generate_domain_feed(self.domain)
        document = ElementTree.parse(feed_path)
        urls = {entry.attrib["url"] for entry in document.findall(".//{http://search.yahoo.com/mrss/}content")}
        original_url = f"http://feed.example/archive-media/{media['id']}/original/"
        self.assertEqual(urls, {original_url, "http://feed.example/media/archive.example/legacy.jpg"})
        endpoint = urlsplit(original_url)
        self.assertEqual(self.archive(endpoint.path, host=endpoint.netloc).content, png)


class ProviderPassLockTests(MCPTestMixin, TransactionTestCase):
    """Provider passes hold no transaction during network I/O but still yield to MCP."""

    def setUp(self):
        super().setUp()
        self.storage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_STORE=self.storage, MCP_GENERATED_ROOT=self.storage / "managed"))
        self.png = MediaImportTransportTests.image()
        tweet = {"entities": {"media": [{"type": "photo", "media_url_https": "https://cdn.example/photo.jpg"}]}}
        self.item = create_item(self.client, self.payload("tweet-1", raw_data=tweet))

    def provider_files(self):
        return sorted(path for path in (self.storage / "media").rglob("*") if path.is_file())

    def during_fetch(self, *writes):
        """Return a fake fetch whose first call runs ``writes`` in another thread and waits."""
        outcomes = []

        def worker():
            try:
                for write in writes:
                    write()
                    outcomes.append("ok")
            except Exception as exc:  # noqa: BLE001 - the outcome is the assertion.
                outcomes.append(f"{type(exc).__name__}: {exc}")
            finally:
                connection.close()

        calls = count()

        def fetch(*_args, **_kwargs):
            if next(calls) == 0:
                thread = threading.Thread(target=worker)
                thread.start()
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
            return SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        return fetch, outcomes

    def unrelated_write(self):
        RVDomain.objects.filter(pk=self.other_domain.pk).update(display_name="written during a provider fetch")

    def test_mcp_replacement_during_a_provider_download_is_kept(self):
        previous = RVMedia.objects.create(item=self.item, media_type=1, original_media="media/legacy/previous.jpg")

        def replace_previous():
            replace_media(self.client, previous.id, {
                "expected_revision": previous.revision,
                "content_base64": base64.b64encode(self.png).decode(),
            })

        fetch, outcomes = self.during_fetch(self.unrelated_write, replace_previous)
        with patch("rvservices.twitter_service.utils.get_public_url", side_effect=fetch):
            result = mirror_twitter(specific_item=self.item)

        self.assertEqual(outcomes, ["ok", "ok"])
        self.assertEqual(result, OperationResult())
        self.item.refresh_from_db()
        self.assertEqual(self.item.mirror_state, 0)
        media = RVMedia.objects.get(item=self.item)
        self.assertEqual(media.pk, previous.pk)
        self.assertTrue(media.mcp_content_sha256)
        self.assertEqual(self.provider_files(), [])

    def test_a_concurrent_provider_pass_keeps_the_media_it_published(self):
        def concurrent_pass():
            result = mirror_twitter(specific_item=RVItem.objects.get(pk=self.item.pk))
            if result != OperationResult(processed=1):
                raise AssertionError(result)

        fetch, outcomes = self.during_fetch(self.unrelated_write, concurrent_pass)
        with (
            patch("rvservices.twitter_service.utils.get_public_url", side_effect=fetch),
            self.assertLogs("rvservices.twitter_service", level="ERROR"),
        ):
            # The concurrent pass published over this pass's staged row, so this one fails
            # without touching what the other pass published.
            result = mirror_twitter(specific_item=self.item)

        self.assertEqual(outcomes, ["ok", "ok"])
        self.assertEqual(result, OperationResult(failed=1))
        self.item.refresh_from_db()
        self.assertEqual(self.item.mirror_state, 1)
        published = RVMedia.objects.get(item=self.item)
        self.assertEqual(
            self.provider_files(),
            sorted(self.storage / path for path in (published.original_media, published.thumbnail)),
        )

    def test_link_discovery_keeps_an_mcp_edit_made_during_its_preview(self):
        RVItem.objects.filter(pk=self.item.pk).update(
            mirror_state=1, raw_data='{"entities": {"urls": [{"expanded_url": "https://example.com/a"}]}}'
        )
        self.item.refresh_from_db()

        def edit_caption():
            update_item(self.client, self.item.id, {"expected_revision": self.item.revision, "caption": "edited"})

        fetch, outcomes = self.during_fetch(self.unrelated_write, edit_caption)

        def preview(url, item):
            fetch()
            return RVLink(url=url, item=item), ""

        with patch("rvservices.twitter_service.utils.preview_link", side_effect=preview):
            self.assertEqual(find_twitter_links(specific_item=self.item), OperationResult())
            self.assertEqual(outcomes, ["ok", "ok"])
            self.item.refresh_from_db()
            self.assertEqual((self.item.caption, self.item.mirror_state), ("edited", 1))
            self.assertFalse(self.item.rvlink_set.exists())

            self.assertEqual(find_twitter_links(specific_item=self.item), OperationResult(processed=1))
        self.item.refresh_from_db()
        self.assertEqual((self.item.caption, self.item.mirror_state), ("edited", 2))
        self.assertEqual(list(self.item.rvlink_set.values_list("url", flat=True)), ["https://example.com/a"])

    def test_a_database_error_after_staging_removes_the_staged_rows_and_files(self):
        def failing_decode(*_args, **_kwargs):
            # Django marks an enclosing transaction for rollback when a query fails inside it.
            if connection.in_atomic_block:
                transaction.set_rollback(True)
            raise DatabaseError("disk I/O error")

        response = SimpleNamespace(content=self.png, raise_for_status=lambda: None)
        with (
            patch("rvservices.twitter_service.utils.get_public_url", return_value=response),
            patch("rvservices.twitter_service.Image.open", side_effect=failing_decode),
        ):
            self.assertEqual(mirror_twitter(specific_item=self.item), OperationResult(failed=1))

        self.assertFalse(RVMedia.objects.filter(item=self.item).exists())
        self.assertEqual(self.provider_files(), [])

    def test_staged_media_is_discarded_when_the_publish_commit_fails(self):
        fetched = []

        def fetch(*_args, **_kwargs):
            fetched.append(True)
            return SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        database = connections["default"]
        real_commit = database.commit
        failed_commits = []

        def commit():
            # Staging writes run in autocommit, so the first commit after the download is
            # the publish transaction.
            if fetched and not failed_commits:
                failed_commits.append(True)
                raise DatabaseError("commit failed")
            real_commit()

        with (
            patch("rvservices.twitter_service.utils.get_public_url", side_effect=fetch),
            patch.object(database, "commit", side_effect=commit),
            self.assertLogs("rvservices.twitter_service", level="ERROR"),
        ):
            self.assertEqual(mirror_twitter(specific_item=self.item), OperationResult(failed=1))

        self.assertEqual(failed_commits, [True])
        self.item.refresh_from_db()
        self.assertEqual(self.item.mirror_state, 0)
        self.assertFalse(RVMedia.objects.filter(item=self.item).exists())
        self.assertEqual(self.provider_files(), [])

    def finalize_current_media(self):
        """Finalize the item with the manifest an MCP client would read from it now."""
        item = RVItem.objects.get(pk=self.item.pk)
        manifest = [
            {"id": media_id, "revision": revision}
            for media_id, revision in item.rvmedia_set.order_by("id").values_list("id", "revision")
        ]
        self.finalized_manifest = manifest
        return finalize_item_media(self.client, item.id, item.revision, manifest, f"finish-{uuid.uuid4()}")

    def in_another_connection(self, write):
        """Run ``write`` on another thread, and so another database connection, and wait."""
        outcomes = []

        def worker():
            try:
                write()
                outcomes.append("ok")
            except MCPServiceError as error:
                outcomes.append(error.as_result()["error"])
            except Exception as exc:  # noqa: BLE001 - the outcome is the assertion.
                outcomes.append(f"{type(exc).__name__}: {exc}")
            finally:
                connection.close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        return outcomes

    def rss_item(self, *hrefs):
        source = Source.objects.create(feed_url="https://feed.example/rss.xml")
        post = Post.objects.create(
            source=source, title="RSS post", body="", found=timezone.now(), created=timezone.now(),
            guid="rss-post", index=1,
        )
        for href in hrefs:
            Enclosure.objects.create(post=post, href=href, type="image/png")
        RVItem.objects.filter(pk=self.item.pk).update(raw_data=str(post.id))
        self.item.refresh_from_db()

    def legacy_media(self):
        """A durable provider row already on the item before the pass runs."""
        paths = {field: f"media/legacy/previous-{field}.png" for field in ("original_media", "primary_media", "thumbnail")}
        for path in paths.values():
            (self.storage / path).parent.mkdir(parents=True, exist_ok=True)
            (self.storage / path).write_bytes(self.png)
        return RVMedia.objects.create(item=self.item, media_type=1, **paths)

    def assert_finalized_with(self, media):
        self.item.refresh_from_db()
        self.assertTrue(self.item.mcp_media_completed)
        self.assertEqual(self.item.mirror_state, 2)
        self.assertEqual(list(self.item.rvmedia_set.order_by("id")), media)
        for row in media:
            for path in (row.original_media, row.primary_media, row.thumbnail):
                self.assertTrue((self.storage / path).is_file(), path)

    def test_finalize_after_the_last_staged_row_keeps_the_finalized_media(self):
        finalized = []
        real_complete = complete_media_replacement

        def complete(claim, **kwargs):
            # The pass has staged and written everything; MCP finalizes before it publishes.
            finalized.extend(self.in_another_connection(self.finalize_current_media))
            return real_complete(claim, **kwargs)

        response = SimpleNamespace(content=self.png, raise_for_status=lambda: None)
        with (
            patch("rvservices.twitter_service.utils.get_public_url", return_value=response),
            patch("rvservices.twitter_service.complete_media_replacement", side_effect=complete),
            self.assertLogs("rvservices.results", level="INFO") as logs,
        ):
            result = mirror_twitter(specific_item=self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertEqual(result, OperationResult())
        self.assertIn("superseded", "\n".join(logs.output))
        staged = list(RVMedia.objects.filter(item=self.item))
        self.assertEqual(len(staged), 1)
        self.assert_finalized_with(staged)

    def test_finalize_between_staged_rows_keeps_the_finalized_media(self):
        self.rss_item("https://cdn.example/one.png", "https://cdn.example/two.png")
        finalized = []
        calls = count()

        def fetch(*_args, **_kwargs):
            # RSS fetches each enclosure before staging its row: the first row is complete.
            if next(calls) == 1:
                finalized.extend(self.in_another_connection(self.finalize_current_media))
            return SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        with (
            patch("rvservices.rss_service.utils.get_public_url", side_effect=fetch),
            self.assertLogs("rvservices.results", level="INFO") as logs,
        ):
            result = mirror_rss(specific_item=self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertEqual(result, OperationResult())
        self.assertIn("superseded", "\n".join(logs.output))
        first = list(RVMedia.objects.filter(item=self.item))
        self.assertEqual(len(first), 1)
        self.assert_finalized_with(first)
        # The pass staged nothing after the finalize, so it left no files behind either.
        self.assertEqual(
            self.provider_files(),
            sorted({self.storage / first[0].original_media, self.storage / first[0].thumbnail}),
        )

    def test_finalize_before_anything_is_staged_stops_the_pass(self):
        previous = self.legacy_media()
        self.rss_item("https://cdn.example/one.png")
        finalized = []

        def fetch(*_args, **_kwargs):
            finalized.extend(self.in_another_connection(self.finalize_current_media))
            return SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        with (
            patch("rvservices.rss_service.utils.get_public_url", side_effect=fetch),
            self.assertLogs("rvservices.results", level="INFO") as logs,
        ):
            result = mirror_rss(specific_item=self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertEqual(result, OperationResult())
        self.assertIn("superseded", "\n".join(logs.output))
        self.assert_finalized_with([previous])
        self.assertEqual(
            self.provider_files(),
            sorted(self.storage / f"media/legacy/previous-{field}.png" for field in ("original_media", "primary_media", "thumbnail")),
        )

    def test_a_pass_that_fails_after_a_finalize_keeps_the_finalized_media(self):
        self.rss_item("https://cdn.example/one.png", "https://cdn.example/two.png")
        finalized = []
        calls = count()

        def fetch(*_args, **_kwargs):
            if next(calls) == 1:
                finalized.extend(self.in_another_connection(self.finalize_current_media))
                raise requests.ConnectionError("provider went away")
            return SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        with (
            patch("rvservices.rss_service.utils.get_public_url", side_effect=fetch),
            self.assertLogs("rvservices.rss_service", level="ERROR"),
        ):
            result = mirror_rss(specific_item=self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertEqual(result, OperationResult(failed=1))
        first = list(RVMedia.objects.filter(item=self.item))
        self.assertEqual(len(first), 1)
        self.assert_finalized_with(first)

    def test_finalize_while_a_row_is_still_staging_is_refused_as_retryable(self):
        finalized = []

        def fetch(*_args, **_kwargs):
            # Twitter stages the row before downloading into it, so it has no files yet.
            if not finalized:
                finalized.extend(self.in_another_connection(self.finalize_current_media))
            return SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        with patch("rvservices.twitter_service.utils.get_public_url", side_effect=fetch):
            result = mirror_twitter(specific_item=self.item)

        self.assertEqual(len(finalized), 1)
        self.assertEqual((finalized[0]["code"], finalized[0]["retryable"]), ("media_incomplete", True))
        self.assertEqual(result, OperationResult(processed=1))
        self.item.refresh_from_db()
        self.assertEqual((self.item.mcp_media_completed, self.item.mirror_state), (False, 1))
        self.assertEqual(RVMedia.objects.filter(item=self.item).count(), 1)

    def finalize_before_staging(self, module, *, at_call):
        """Patch ``module``'s staging so a finalize commits just before staging call ``at_call``."""
        finalized = []
        calls = count()

        def stage(item):
            if next(calls) == at_call:
                finalized.extend(self.in_another_connection(self.finalize_current_media))
            return stage_provider_media(item)

        return patch(f"{module}.stage_provider_media", side_effect=stage), finalized

    def test_a_flickr_pass_superseded_before_staging_reports_an_empty_result(self):
        previous = self.legacy_media()
        raw_data = {"media": "photo", "url_o": "https://cdn.example/o.png", "url_l": "https://cdn.example/l.png"}
        RVItem.objects.filter(pk=self.item.pk).update(raw_data=json.dumps(raw_data))
        self.item.refresh_from_db()
        staging, finalized = self.finalize_before_staging("rvservices.flickr_service", at_call=0)
        response = SimpleNamespace(content=self.png, raise_for_status=lambda: None)

        with (
            patch("rvservices.flickr_service._flickr_client", return_value=SimpleNamespace()),
            patch("rvservices.flickr_service.utils.get_public_url", return_value=response),
            staging,
            self.assertLogs("rvservices.results", level="INFO") as logs,
        ):
            result = mirror_flickr_item(self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertIsInstance(result, OperationResult)
        self.assertEqual(result, OperationResult())
        self.assertIn("superseded", "\n".join(logs.output))
        self.assert_finalized_with([previous])

    def test_finalize_between_instagram_carousel_children_keeps_the_finalized_child(self):
        children = [{"media_type": "IMAGE", "media_url": f"https://cdn.example/{name}.jpg"} for name in ("one", "two")]
        raw_data = {"media_type": "CAROUSEL_ALBUM", "children": {"data": children}}
        RVItem.objects.filter(pk=self.item.pk).update(raw_data=json.dumps(raw_data))
        self.item.refresh_from_db()
        staging, finalized = self.finalize_before_staging("rvservices.instagram_graph_service", at_call=1)

        with (
            patch("rvservices.instagram_graph_service._download_binary", return_value=self.png),
            staging,
            self.assertLogs("rvservices.results", level="INFO") as logs,
        ):
            result = mirror_instagram(specific_item=self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertEqual(result, OperationResult())
        self.assertIn("superseded", "\n".join(logs.output))
        first = list(RVMedia.objects.filter(item=self.item))
        self.assertEqual(len(first), 1)
        self.assert_finalized_with(first)
        self.assertEqual(self.finalized_manifest, [{"id": first[0].id, "revision": first[0].revision}])

    def test_a_row_finalized_as_soon_as_it_is_complete_is_not_written_again(self):
        video = {
            "type": "video",
            "media_url_https": "https://cdn.example/poster.png",
            "video_info": {"variants": [{"content_type": "video/mp4", "url": "https://cdn.example/v.mp4", "bitrate": 1}]},
        }
        RVItem.objects.filter(pk=self.item.pk).update(raw_data=json.dumps({"extended_entities": {"media": [video]}}))
        self.item.refresh_from_db()
        finalized = []
        writes = count()

        def write(path, content):
            written = write_twitter_media(path, content)
            if next(writes) == 1:
                # The poster is written: the row now passes finalization.
                finalized.extend(self.in_another_connection(self.finalize_current_media))
            return written

        response = SimpleNamespace(content=self.png, raise_for_status=lambda: None)
        with (
            patch("rvservices.twitter_service.utils.get_public_url", return_value=response),
            patch("rvservices.twitter_service._write_media_content", side_effect=write),
            self.assertLogs("rvservices.results", level="INFO"),
        ):
            result = mirror_twitter(specific_item=self.item)

        self.assertEqual(finalized, ["ok"])
        self.assertEqual(result, OperationResult())
        row = RVMedia.objects.get(item=self.item)
        self.assertEqual(self.finalized_manifest, [{"id": row.id, "revision": row.revision}])
        self.assert_finalized_with([row])

    def assert_no_write_once_finalizable(self, raw_data, mirror, *patches):
        """Mirror the item and fail if a writer saves a row whose stored state already finalizes.

        A finalize may accept a row as soon as it passes validation, so any later save would
        move its revision past the finalized manifest or undo an MCP replacement.
        """
        RVItem.objects.filter(pk=self.item.pk).update(raw_data=json.dumps(raw_data))
        self.item.refresh_from_db()
        late_writes = []
        real_save = RVMedia.save

        def save(media, *args, **kwargs):
            if not media._state.adding:
                stored = RVMedia.objects.filter(pk=media.pk).first()
                if stored is not None and has_durable_files(stored):
                    late_writes.append((media.pk, kwargs.get("update_fields")))
            return real_save(media, *args, **kwargs)

        with ExitStack() as stack:
            for active in (*patches, patch.object(RVMedia, "save", save)):
                stack.enter_context(active)
            result = mirror()

        self.assertEqual(result, OperationResult(processed=1))
        rows = list(RVMedia.objects.filter(item=self.item))
        # The guard means something only if the pass did produce finalizable rows.
        self.assertTrue(rows)
        self.assertTrue(all(has_durable_files(row) for row in rows))
        self.assertEqual(late_writes, [])

    def fake_fetch(self, module):
        response = SimpleNamespace(content=self.png, raise_for_status=lambda: None)
        return patch(f"{module}.utils.get_public_url", return_value=response)

    def test_twitter_writers_leave_a_finalizable_row_alone(self):
        poster = "https://cdn.example/poster.png"
        variants = [{"content_type": "video/mp4", "url": "https://cdn.example/v.mp4", "bitrate": 1}]
        for media in (
            {"type": "photo", "media_url_https": "https://cdn.example/photo.png"},
            {"type": "video", "media_url_https": poster, "video_info": {"variants": variants}},
        ):
            with self.subTest(media["type"]):
                RVMedia.objects.filter(item=self.item).delete()
                RVItem.objects.filter(pk=self.item.pk).update(mirror_state=0)
                self.assert_no_write_once_finalizable(
                    {"extended_entities": {"media": [media]}},
                    lambda: mirror_twitter(specific_item=self.item),
                    self.fake_fetch("rvservices.twitter_service"),
                )

    def test_rss_image_writer_leaves_a_finalizable_row_alone(self):
        self.rss_item("https://cdn.example/one.png")
        self.assert_no_write_once_finalizable(
            int(self.item.raw_data), lambda: mirror_rss(specific_item=self.item), self.fake_fetch("rvservices.rss_service"),
        )

    def test_rss_video_enclosures_store_their_media_type(self):
        # mirror_rss passes only image/* and video/* enclosures on, so only video/* types
        # reach the non-image branch; a medium of "image" marks an autoplaying video.
        self.rss_item()
        post_id = int(self.item.raw_data)
        for medium, media_type in ((None, 2), ("video", 2), ("image", 3)):
            with self.subTest(medium=medium):
                Enclosure.objects.filter(post_id=post_id).delete()
                Enclosure.objects.create(post_id=post_id, href="https://cdn.example/clip.mp4", type="video/mp4", medium=medium)
                RVMedia.objects.filter(item=self.item).delete()
                RVItem.objects.filter(pk=self.item.pk).update(mirror_state=0)

                with self.fake_fetch("rvservices.rss_service"):
                    self.assertEqual(mirror_rss(specific_item=self.item), OperationResult(processed=1))

                # Re-read from the database: only the stored value proves the write happened.
                self.assertEqual(list(RVMedia.objects.filter(item=self.item).values_list("media_type", flat=True)), [media_type])

    def test_flickr_writers_leave_a_finalizable_row_alone(self):
        sizes = {"sizes": {"size": [{"label": "Video Original", "source": "https://cdn.example/v.mp4"}]}}
        client = SimpleNamespace(photos=SimpleNamespace(getSizes=lambda **_kwargs: sizes))
        for kind in ("photo", "video"):
            with self.subTest(kind):
                RVMedia.objects.filter(item=self.item).delete()
                RVItem.objects.filter(pk=self.item.pk).update(mirror_state=0)
                self.assert_no_write_once_finalizable(
                    {"media": kind, "url_o": "https://cdn.example/o.png", "url_l": "https://cdn.example/l.png"},
                    lambda: mirror_flickr_item(self.item),
                    patch("rvservices.flickr_service._flickr_client", return_value=client),
                    self.fake_fetch("rvservices.flickr_service"),
                )

    def test_instagram_writers_leave_a_finalizable_row_alone(self):
        children = [
            {"media_type": "IMAGE", "media_url": "https://cdn.example/one.jpg"},
            {"media_type": "VIDEO", "media_url": "https://cdn.example/two.mp4", "thumbnail_url": "https://cdn.example/two.jpg"},
        ]
        self.assert_no_write_once_finalizable(
            {"media_type": "CAROUSEL_ALBUM", "children": {"data": children}},
            lambda: mirror_instagram(specific_item=self.item),
            patch("rvservices.instagram_graph_service._download_binary", return_value=self.png),
        )

    def test_a_completed_item_still_loses_the_files_of_staged_rows_that_are_gone(self):
        def write(media, **paths):
            for path in paths.values():
                (self.storage / path).parent.mkdir(parents=True, exist_ok=True)
                (self.storage / path).write_bytes(self.png)
            for field, path in paths.items():
                setattr(media, field, path)
            media.media_type = 1
            media.save(update_fields=["media_type", *paths])

        with provider_media_pass(self.item) as claim:
            gone = stage_provider_media(self.item)
            write(gone, original_media="media/staged/gone.png")
            kept = stage_provider_media(self.item)
            write(kept, **{field: f"media/staged/kept-{field}.png" for field in ("original_media", "primary_media", "thumbnail")})
            # Another pass's publish replaced the item's media and deleted this pass's row.
            RVMedia.objects.filter(pk=gone.pk).delete()
            self.assertEqual(self.in_another_connection(self.finalize_current_media), ["ok"])
            with self.assertLogs("rvservices.results", level="INFO"):
                self.assertFalse(complete_media_replacement(claim))

        self.assertFalse((self.storage / "media/staged/gone.png").exists())
        self.assert_finalized_with([RVMedia.objects.get(pk=kept.pk)])

    def empty_provider_record(self):
        """A durable row, plus an empty one such as a crashed provider pass leaves."""
        previous = self.legacy_media()
        empty = RVMedia.objects.create(item=self.item)
        with self.assertRaises(MCPServiceError) as raised:
            self.finalize_current_media()
        error = raised.exception.as_result()["error"]
        self.assertEqual(
            (error["code"], error["retryable"], error["details"]),
            ("media_incomplete", True, {"media_id": empty.id}),
        )
        return previous, empty

    def test_an_empty_provider_record_can_be_replaced_by_upload_before_finalizing(self):
        previous, empty = self.empty_provider_record()
        sha256 = hashlib.sha256(self.png).hexdigest()
        upload = begin_media_upload(
            self.client, self.item.id, len(self.png), sha256, media_id=empty.id, expected_revision=empty.revision,
        )
        append_media_upload(self.client, upload["upload_id"], 0, base64.b64encode(self.png).decode())
        commit_media_upload(self.client, upload["upload_id"])

        self.finalize_current_media()
        empty.refresh_from_db()
        self.assertEqual(empty.mcp_content_sha256, sha256)
        self.item.refresh_from_db()
        self.assertTrue(self.item.mcp_media_completed)
        self.assertEqual(list(self.item.rvmedia_set.order_by("id")), [previous, empty])

    def test_an_empty_provider_record_can_be_deleted_before_finalizing(self):
        previous, empty = self.empty_provider_record()
        preview = preview_delete(self.client, self.domain.id, "media", [empty.id])
        confirm_delete(self.client, preview["id"], preview["confirmation_token"])

        self.finalize_current_media()
        self.assert_finalized_with([previous])

    def test_staged_files_are_removed_when_a_caller_transaction_rolls_back(self):
        with transaction.atomic():
            with provider_media_pass(self.item) as claim:
                staged = RVMedia.objects.create(item=self.item, original_media="media/staged/original.jpg")
                path = self.storage / staged.original_media
                path.parent.mkdir(parents=True)
                path.write_bytes(self.png)
                transaction.set_rollback(True)
                fail_media_replacement(claim)
        self.assertFalse(path.exists())
        self.assertFalse(RVMedia.objects.filter(pk=staged.pk).exists())
