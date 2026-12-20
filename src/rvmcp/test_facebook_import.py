import base64
import hashlib
import io
import json
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from rvservices.facebook_service import find_facebook_links
from rvsite.models import ARCHIVE_MEDIA_PENDING, RVDomain, RVItem, RVLink, RVMedia, RVService

from .facebook_import import (
    MAXIMUM_ENTRY_DEPTH,
    _nesting_depth,
    attachment_key,
    import_facebook_posts,
    media_path,
    pending_files,
    receive_media_chunk,
    repair_text,
    submit_facebook_archive,
)
from .housekeeping import purge_expired_mcp_state
from .jobs import run_one_job
from .models import ArchiveMediaUpload, MCPClient, MCPJob
from .services import MCPServiceError, create_item

NAME = "Pat Example"
ROOT = "your_facebook_activity/posts/media"
ALL_OPTIONS = {
    "text_only": True,
    "reposts_without_commentary": True,
    "reposts_with_commentary": True,
    "cross_posts": True,
}


def mojibake(text):
    """Encode text the way Facebook's export does: UTF-8 bytes as Latin-1 code points."""
    return text.encode("utf-8").decode("latin-1")


def media(path, description="", created=1_400_000_000, upload_ip="203.0.113.9"):
    return {"media": {
        "uri": f"{ROOT}/{path}",
        "creation_timestamp": created,
        "description": description,
        "media_metadata": {"photo_metadata": {"exif_data": [{"upload_ip": upload_ip}]}},
    }}


def entry(timestamp, title, text=None, rows=(), **extra):
    value = {"timestamp": timestamp, "title": f"{NAME} {title}" if title else "", "data": []}
    if text is not None:
        value["data"].append({"post": mojibake(text)})
    if rows:
        value["attachments"] = [{"data": list(rows)}]
    value.update(extra)
    return value


def link(url):
    return {"external_context": {"url": url}}


def archive():
    """One or more posts in each category, as (timestamp → category) pairs below."""
    return [
        # post_with_media: two entries Facebook split from one post, sharing a file.
        entry(1001, "added 2 new photos.", "Day out", [media("Mobile/a.jpg"), media("Mobile/b.jpg")]),
        entry(1001, "added 2 new photos.", "Day out", [media("Mobile/b.jpg"), media("Mobile/c.jpg")]),
        # post_with_media without text: its media's shared description becomes the caption.
        entry(1002, "", None, [media("Photos/d.jpg", "Introducing Hunter")]),
        # post_with_media with a place.
        entry(1003, "added a new photo.", "Gig", [media("Mobile/e.jpg"), {"place": {"name": "Arena"}}]),
        # memory_with_commentary, quoting the original caption.
        entry(1004, "shared a memory.", "8 years?", [
            {"text": "8 Years Ago"}, media("Photos/f.jpg", "One-Two", created=1_454_786_127),
        ]),
        # memory_without_commentary.
        entry(1005, "shared a memory.", None, [media("Photos/g.jpg", "Old one")]),
        # share_with_commentary and share_without_commentary.
        entry(1006, "shared a post.", "So true", [link("")]),
        entry(1007, "shared a reel.", None, [link("")]),
        # link_share_with_commentary and link_share_without_commentary.
        entry(1008, "shared a link.", "Read this", [link("https://example.com/story")]),
        entry(1009, "shared a link.", None, [link("https://example.com/other")]),
        # cross_post_with_media and cross_post_text_only.
        entry(1010, "Shared from Instagram", "Hoedown", [media("Photos/h.jpg")]),
        entry(1011, "posted something via Twitter.", "A tweet"),
        # text_only_post.
        entry(1012, "updated his status.", "Hello"),
        # other_profile_or_group: profile, timeline and group.
        entry(1013, "wrote on Sam Other's profile.", "Happy birthday"),
        entry(1014, "added a new video to Sam Other’s timeline.", "For you", [media("videos/v.mp4")]),
        entry(1015, "shared a post to the group: Pets.", "Lost cat", [link("")]),
        # empty: nothing, and a check-in only.
        entry(1016, "posted something via Instapaper."),
        entry(1017, "was at Arena.", None, [{"place": {"name": "Arena"}}]),
    ]


CATEGORY_COUNTS = {
    "post_with_media": 3,
    "memory_with_commentary": 1,
    "memory_without_commentary": 1,
    "share_with_commentary": 1,
    "share_without_commentary": 1,
    "link_share_with_commentary": 1,
    "link_share_without_commentary": 1,
    "cross_post_with_media": 1,
    "cross_post_text_only": 1,
    "text_only_post": 1,
    "other_profile_or_group": 3,
    "empty": 2,
}
ALWAYS = {"post_with_media", "memory_with_commentary"}
NEVER = {"share_without_commentary", "other_profile_or_group", "empty"}


def jpeg(color="red", size=(32, 24)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


class FacebookTestMixin:
    def setUp(self):
        super().setUp()
        self.owner = get_user_model().objects.create_superuser(username="owner", password="pw")
        self.domain = RVDomain.objects.create(name="archive.example", owner=self.owner)
        self.service = RVService.objects.create(name="Facebook", domain=self.domain, type=RVService.Type.FACEBOOK)
        self.storage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(
            DATA_STORE=self.storage,
            MCP_GENERATED_ROOT=self.storage / "managed",
            ALLOWED_HOSTS=["testserver", "archive.example", "other.example"],
        ))

    def item(self, timestamp):
        return RVItem.objects.get(service=self.service, item_id=str(timestamp))


class FacebookSelectionTests(FacebookTestMixin, TestCase):
    def test_every_category_follows_the_selection_table_for_each_option(self):
        cases = [
            ({}, ALWAYS),
            ({"text_only": True}, ALWAYS | {"text_only_post"}),
            ({"reposts_without_commentary": True}, ALWAYS | {"memory_without_commentary", "link_share_without_commentary"}),
            ({"reposts_with_commentary": True}, ALWAYS | {"share_with_commentary", "link_share_with_commentary"}),
            ({"cross_posts": True}, ALWAYS | {"cross_post_with_media"}),
            ({"cross_posts": True, "text_only": True}, ALWAYS | {"text_only_post", "cross_post_with_media", "cross_post_text_only"}),
            (ALL_OPTIONS, set(CATEGORY_COUNTS) - NEVER),
        ]
        for options, expected in cases:
            with self.subTest(options=options):
                RVItem.objects.filter(service=self.service).delete()
                result = import_facebook_posts(self.service, archive(), options)
                self.assertEqual(set(result["imported"]), expected)
                self.assertEqual(result["imported"], {name: CATEGORY_COUNTS[name] for name in expected})
                self.assertEqual(result["skipped"], {
                    name: count for name, count in CATEGORY_COUNTS.items() if name not in expected
                })
                self.assertEqual(result["post_count"], sum(CATEGORY_COUNTS.values()))
                self.assertEqual(RVItem.objects.filter(service=self.service).count(), result["created_count"])

    def test_never_imports_other_profiles_empty_posts_or_bare_shares(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        imported = set(RVItem.objects.filter(service=self.service).values_list("item_id", flat=True))
        for timestamp in (1007, 1013, 1014, 1015, 1016, 1017):
            self.assertNotIn(str(timestamp), imported)

    def test_split_entries_merge_into_one_item_with_combined_media(self):
        import_facebook_posts(self.service, archive())
        item = self.item(1001)
        raw = json.loads(item.raw_data)
        self.assertEqual([file["path"] for file in raw["attachments"]], [
            "posts/media/Mobile/a.jpg", "posts/media/Mobile/b.jpg", "posts/media/Mobile/c.jpg",
        ])
        self.assertEqual(len(raw["entries"]), 2)
        self.assertEqual(item.mirror_state, ARCHIVE_MEDIA_PENDING)

    def test_different_posts_sharing_a_timestamp_get_distinct_ids(self):
        posts = [entry(2000, "updated his status.", "First"), entry(2000, "updated his status.", "Second")]
        import_facebook_posts(self.service, posts, {"text_only": True})
        ids = sorted(RVItem.objects.filter(service=self.service).values_list("item_id", flat=True))
        self.assertEqual(len(ids), 2)
        self.assertTrue(all(item_id.startswith("2000-") and len(item_id) == 13 for item_id in ids))
        import_facebook_posts(self.service, posts, {"text_only": True})
        self.assertEqual(sorted(RVItem.objects.filter(service=self.service).values_list("item_id", flat=True)), ids)

    def test_reimport_leaves_imported_posts_untouched_and_never_deletes(self):
        import_facebook_posts(self.service, archive(), {"text_only": True})
        status = self.item(1012)
        status.caption = "Edited since"
        status.save(update_fields=["caption"])
        snapshot = {item.pk: (item.revision, item.caption, item.mirror_state, item.raw_data)
                    for item in RVItem.objects.filter(service=self.service)}

        changed = archive()
        changed[-6]["data"] = [{"post": "Different text now"}]
        result = import_facebook_posts(self.service, changed, {})
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["existing_count"], 5)
        for item in RVItem.objects.filter(service=self.service):
            self.assertEqual((item.revision, item.caption, item.mirror_state, item.raw_data), snapshot[item.pk])
        self.assertEqual(self.item(1012).caption, "Edited since")

    def test_posts_without_media_are_released_and_link_shares_wait_for_previews(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        self.assertEqual(self.item(1012).mirror_state, 2)
        share = self.item(1008)
        self.assertEqual(share.mirror_state, 1)
        self.assertEqual(list(share.rvlink_set.values_list("url", "is_context")), [("https://example.com/story", False)])
        self.assertEqual(self.item(1006).rvlink_set.count(), 0)

    def test_invalid_records_are_reported_without_stopping_the_import(self):
        result = import_facebook_posts(self.service, [{"timestamp": "soon"}, "junk", entry(3000, "", "Hi")], {"text_only": True})
        self.assertEqual(result["failed_count"], 2)
        self.assertEqual(result["created_count"], 1)
        with self.assertRaises(MCPServiceError):
            import_facebook_posts(self.service, archive(), {"bogus": True})
        other = RVService.objects.create(name="Tweets", domain=self.domain, type=RVService.Type.TWITTER)
        with self.assertRaises(MCPServiceError):
            import_facebook_posts(other, archive())


class FacebookCaptionTests(FacebookTestMixin, TestCase):
    def test_captions_repair_text_reduce_mentions_and_link_urls(self):
        text = "It’s here \U0001F389 with @[1000:2048:Emma Clarkson]\nsee https://example.com/a?b=1&c=2 <b>now</b>"
        import_facebook_posts(self.service, [entry(4000, "updated his status.", text)], {"text_only": True})
        caption = self.item(4000).caption
        self.assertIn("It’s here \U0001F389 with Emma Clarkson<br>", caption)
        self.assertNotIn("@[", caption)
        self.assertIn('<a href="https://example.com/a?b=1&amp;c=2"', caption)
        self.assertIn("&lt;b&gt;now&lt;/b&gt;", caption)

    def test_memory_quotes_the_original_with_its_date_and_places_are_named(self):
        import_facebook_posts(self.service, archive())
        memory = self.item(1004).caption
        self.assertTrue(memory.startswith("8 years?<br><br><blockquote>One-Two"))
        self.assertIn("<em>Originally posted 6 February 2016</em></blockquote>", memory)
        self.assertEqual(self.item(1003).caption, "Gig<br><br>At Arena")
        self.assertEqual(self.item(1002).caption, "Introducing Hunter")

    def test_raw_data_never_keeps_upload_ip(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        for item in RVItem.objects.filter(service=self.service):
            self.assertNotIn("upload_ip", item.raw_data)
            self.assertNotIn("203.0.113.9", item.raw_data)

    def test_text_repair_leaves_correct_text_alone(self):
        self.assertEqual(repair_text("café"), "café")
        self.assertEqual(repair_text(mojibake("café ’")), "café ’")
        self.assertEqual(media_path("x/posts/media/a/b.jpg"), "posts/media/a/b.jpg")
        self.assertIsNone(media_path("x/posts/media/../b.jpg"))
        self.assertIsNone(media_path("x/myposts/media/b.jpg"))


class FacebookMediaTests(FacebookTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)

    def send(self, item, path, content, options=None, chunk=None):
        """Upload a file in chunks the way the admin page does; return the last reply."""
        key = attachment_key(path)
        chunk = chunk or len(content) or 1
        offset = 0
        while True:
            result = receive_media_chunk(
                self.service, item.pk, key, offset, len(content), content[offset:offset + chunk], options,
            )
            if result["status"] != "staging":
                return result
            offset = result["received"]

    def test_item_is_released_only_when_its_last_file_is_stored(self):
        item = self.item(1001)
        self.assertEqual([file["path"] for file in pending_files(item)], [
            "posts/media/Mobile/a.jpg", "posts/media/Mobile/b.jpg", "posts/media/Mobile/c.jpg",
        ])
        for index, name in enumerate("abc"):
            result = self.send(item, f"posts/media/Mobile/{name}.jpg", jpeg(), chunk=200)
            self.assertEqual(result["status"], "stored")
            self.assertEqual(result["item_status"], "pending" if index < 2 else "released")
        item.refresh_from_db()
        self.assertEqual((item.mirror_state, item.mcp_media_completed), (2, True))
        self.assertEqual(item.rvmedia_set.count(), 3)
        self.assertFalse(ArchiveMediaUpload.objects.filter(item=item).exists())

    def test_interrupted_upload_resumes_from_the_staged_offset(self):
        item = self.item(1003)
        content = jpeg(size=(64, 48))
        key = attachment_key("posts/media/Mobile/e.jpg")
        first = receive_media_chunk(self.service, item.pk, key, 0, len(content), content[:300])
        self.assertEqual(first, {"ok": True, "status": "staging", "received": 300})
        # A replayed or skipped chunk is answered with the offset to send next.
        self.assertEqual(receive_media_chunk(self.service, item.pk, key, 0, len(content), content[:300])["received"], 300)
        self.assertEqual(receive_media_chunk(self.service, item.pk, key, 600, len(content), content[600:900])["received"], 300)
        # Importing again lists the file with what is already staged.
        result = import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        self.assertEqual(result["created_count"], 0)
        self.assertIn(item.pk, [pending.pk for pending in result["pending_items"]])
        self.assertEqual(pending_files(item)[0]["received"], 300)
        final = receive_media_chunk(self.service, item.pk, key, 300, len(content), content[300:])
        self.assertEqual((final["status"], final["item_status"]), ("stored", "released"))
        self.assertEqual(RVMedia.objects.filter(item=item).count(), 1)

    def test_rejected_file_releases_a_post_that_still_qualifies(self):
        item = self.item(1003)
        result = self.send(item, "posts/media/Mobile/e.jpg", b"not an image at all", ALL_OPTIONS)
        self.assertEqual((result["status"], result["error"], result["item_status"]), ("rejected", "unsupported_media", "released"))
        item.refresh_from_db()
        self.assertEqual((item.mirror_state, item.mcp_media_completed), (2, False))
        self.assertFalse(item.rvmedia_set.exists())

    def test_rejected_file_hides_a_never_shown_post_that_no_longer_qualifies(self):
        RVItem.objects.filter(service=self.service).delete()
        import_facebook_posts(self.service, archive(), {})
        item = self.item(1003)
        result = self.send(item, "posts/media/Mobile/e.jpg", b"not an image at all", {})
        self.assertEqual(result["item_status"], "dropped")
        item.refresh_from_db()
        self.assertEqual((item.public, item.mirror_state, item.mcp_media_completed), (False, 2, False))
        self.assertFalse(RVItem.objects.publicly_visible().filter(pk=item.pk).exists())
        again = import_facebook_posts(self.service, archive(), {})
        self.assertEqual(again["created_count"], 0)
        self.assertNotIn(item.pk, [pending.pk for pending in again["pending_items"]])

    def test_oversized_and_empty_files_are_rejected_without_their_bytes(self):
        item = self.item(1004)
        key = attachment_key("posts/media/Photos/f.jpg")
        with override_settings(MCP_MAX_MEDIA_BYTES=10):
            result = receive_media_chunk(self.service, item.pk, key, 0, 11, b"x")
        self.assertEqual((result["status"], result["error"]), ("rejected", "limit_exceeded"))
        self.assertEqual(result["item_status"], "released")
        empty = self.item(1005)
        result = receive_media_chunk(self.service, empty.pk, attachment_key("posts/media/Photos/g.jpg"), 0, 0, b"")
        self.assertEqual((result["status"], result["error"]), ("rejected", "invalid_media"))

    def test_unknown_attachments_and_other_services_are_refused(self):
        item = self.item(1003)
        with self.assertRaises(MCPServiceError) as caught:
            receive_media_chunk(self.service, item.pk, attachment_key("posts/media/elsewhere.jpg"), 0, 3, b"abc")
        self.assertEqual(caught.exception.code, "not_found")
        other = RVService.objects.create(name="Other", domain=self.domain, type=RVService.Type.FACEBOOK)
        with self.assertRaises(MCPServiceError):
            receive_media_chunk(other, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 3, b"abc")
        with override_settings(ARCHIVE_UPLOAD_CHUNK_BYTES=2), self.assertRaises(MCPServiceError) as caught:
            receive_media_chunk(self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 3, b"abc")
        self.assertEqual(caught.exception.code, "limit_exceeded")

    def test_avif_photo_is_stored_as_jpeg_with_a_thumbnail(self):
        buffer = io.BytesIO()
        Image.new("RGB", (40, 30), "blue").save(buffer, "AVIF")
        result = self.send(self.item(1003), "posts/media/Mobile/e.jpg", buffer.getvalue())
        self.assertEqual(result["status"], "stored")
        stored = RVMedia.objects.get(item=self.item(1003))
        self.assertEqual(stored.media_type, 1)
        self.assertTrue(stored.original_media.endswith(".jpg"))
        self.assertTrue(stored.thumbnail.endswith(".jpg"))

    @skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for the MP4 test")
    def test_video_without_an_extension_is_recognised_by_its_content(self):
        posts = [entry(5000, "added a new video.", "Clip", [media("videos/10151471215747845")])]
        import_facebook_posts(self.service, posts)
        staging = Path(self.enterContext(tempfile.TemporaryDirectory())) / "clip.mp4"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:size=64x48:rate=5:duration=1",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(staging)],
            check=True, timeout=20,
        )
        result = self.send(self.item(5000), "posts/media/videos/10151471215747845", staging.read_bytes(), chunk=4096)
        self.assertEqual((result["status"], result["item_status"]), ("stored", "released"))
        stored = RVMedia.objects.get(item=self.item(5000))
        self.assertEqual(stored.media_type, 2)
        self.assertTrue(stored.thumbnail.endswith(".jpg"))

    def test_staging_is_bounded_per_service(self):
        with override_settings(MCP_MAX_ACTIVE_MEDIA_UPLOADS=2):
            for timestamp, path in ((1001, "Mobile/a.jpg"), (1001, "Mobile/b.jpg"), (1003, "Mobile/e.jpg")):
                receive_media_chunk(self.service, self.item(timestamp).pk, attachment_key(f"posts/media/{path}"), 0, 100, b"x")
        self.assertEqual(ArchiveMediaUpload.objects.filter(status=ArchiveMediaUpload.Status.STAGING).count(), 2)
        self.assertFalse(ArchiveMediaUpload.objects.filter(attachment_key=attachment_key("posts/media/Mobile/a.jpg")).exists())

    def test_media_of_unreleased_or_private_posts_is_not_served_anonymously(self):
        item = self.item(1001)
        self.send(item, "posts/media/Mobile/a.jpg", jpeg())
        stored = RVMedia.objects.get(item=item)
        visitor = Client(HTTP_HOST="archive.example")
        url = stored.thumbnail_url
        self.assertEqual(visitor.get(url).status_code, 404)
        self.send(item, "posts/media/Mobile/b.jpg", jpeg())
        self.send(item, "posts/media/Mobile/c.jpg", jpeg())
        self.assertEqual(visitor.get(url).status_code, 200)
        item.public = False
        item.save(update_fields=["public"])
        self.assertEqual(visitor.get(url).status_code, 404)
        self.service.hide_unmoderated = True
        self.service.save(update_fields=["hide_unmoderated"])
        item.public = True
        item.save(update_fields=["public"])
        self.assertEqual(visitor.get(url).status_code, 404)


class FacebookAdminTests(FacebookTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.browser = Client(HTTP_HOST="archive.example")
        self.browser.force_login(self.owner)

    def url(self, name="facebook_connect", service=None):
        from django.urls import reverse

        return reverse(name, args=((service or self.service).id,))

    def post_batch(self, entries, options=None, **headers):
        return self.browser.post(
            self.url("facebook_import"), json.dumps({"entries": entries, "options": options or {}}),
            content_type="application/json", **headers,
        )

    def test_page_offers_the_folder_picker_options_and_mcp_note(self):
        page = self.browser.get(self.url())
        self.assertContains(page, "webkitdirectory")
        for name in ALL_OPTIONS:
            self.assertContains(page, f'name="{name}"')
        self.assertNotContains(page, 'name="text_only" checked')
        self.assertContains(page, "rearvue_v1_submit_facebook_archive")
        with override_settings(MCP_ENABLED=False):
            self.assertNotContains(self.browser.get(self.url()), "rearvue_v1_submit_facebook_archive")

    def test_batch_import_returns_counts_and_the_files_pending_posts_need(self):
        response = self.post_batch(archive())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["created_count"], 4)
        pending = {post["item"]: [file["path"] for file in post["files"]] for post in body["pending"]}
        self.assertEqual(pending[self.item(1003).pk], ["posts/media/Mobile/e.jpg"])
        self.assertEqual(len(pending), 4)

    def test_media_chunks_upload_through_the_view(self):
        self.post_batch(archive())
        item = self.item(1003)
        content = jpeg()
        with override_settings(ARCHIVE_UPLOAD_CHUNK_BYTES=256):
            offset = 0
            while True:
                response = self.browser.post(self.url("facebook_media"), {
                    "item": item.pk, "key": attachment_key("posts/media/Mobile/e.jpg"), "offset": offset,
                    "size": len(content), "options": "{}",
                    "chunk": SimpleUploadedFile("chunk", content[offset:offset + 256]),
                })
                self.assertEqual(response.status_code, 200)
                body = response.json()
                if body["status"] != "staging":
                    break
                offset = body["received"]
        self.assertEqual((body["status"], body["item_status"]), ("stored", "released"))

    def test_requests_are_limited_to_owner_admins_of_the_domain(self):
        self.assertEqual(self.browser.get(self.url("facebook_import")).status_code, 405)
        self.assertEqual(self.post_batch([], HTTP_HOST="archive.example").status_code, 200)
        with override_settings(MCP_MAX_ARCHIVE_BYTES=100):
            self.assertEqual(self.post_batch(archive()).status_code, 413)
        missing_fields = self.browser.post(self.url("facebook_media"), {"chunk": SimpleUploadedFile("chunk", b"x")})
        self.assertEqual(missing_fields.status_code, 400)
        with override_settings(ARCHIVE_UPLOAD_CHUNK_BYTES=10):
            too_big = self.browser.post(self.url("facebook_media"), {"chunk": SimpleUploadedFile("chunk", b"x" * 200_000)})
        self.assertEqual(too_big.status_code, 413)

        twitter = RVService.objects.create(name="Tweets", domain=self.domain, type=RVService.Type.TWITTER)
        self.assertEqual(self.browser.get(self.url(service=twitter)).status_code, 404)
        other_domain = RVDomain.objects.create(name="other.example", owner=self.owner)
        elsewhere = RVService.objects.create(name="FB", domain=other_domain, type=RVService.Type.FACEBOOK)
        self.assertEqual(self.browser.get(self.url(service=elsewhere)).status_code, 404)

        staff = get_user_model().objects.create_user(username="staff", password="pw")
        visitor = Client(HTTP_HOST="archive.example")
        visitor.force_login(staff)
        self.assertEqual(visitor.post(self.url("facebook_import"), "{}", content_type="application/json").status_code, 403)
        anonymous = Client(HTTP_HOST="archive.example")
        self.assertEqual(anonymous.post(self.url("facebook_import"), "{}", content_type="application/json").status_code, 302)
        csrf_checked = Client(HTTP_HOST="archive.example", enforce_csrf_checks=True)
        csrf_checked.force_login(self.owner)
        self.assertEqual(csrf_checked.post(self.url("facebook_import"), "{}", content_type="application/json").status_code, 403)

    def test_every_request_fits_a_one_megabyte_proxy_limit(self):
        from django.conf import settings

        self.assertLess(settings.ARCHIVE_UPLOAD_CHUNK_BYTES + 64 * 1024, 1_000_000)


class FacebookDisplayTests(FacebookTestMixin, TestCase):
    def test_link_previews_are_added_and_dead_links_still_finish(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        share, bare = self.item(1008), self.item(1009)

        def preview(url, item):
            if url.endswith("story"):
                return RVLink(url="https://example.com/story-final", title="Story", description="D", image="", item=item), "ok"
            return None, "gone"

        with patch("rvservices.facebook_service.utils.preview_link", side_effect=preview):
            result = find_facebook_links()
        self.assertEqual((result.processed, result.failed), (2, 0))
        share.refresh_from_db()
        bare.refresh_from_db()
        self.assertEqual((share.mirror_state, bare.mirror_state), (2, 2))
        self.assertEqual(list(share.rvlink_set.values_list("url", "title")), [("https://example.com/story-final", "Story")])
        self.assertEqual(list(bare.rvlink_set.values_list("url", "title")), [("https://example.com/other", "")])

    def test_item_page_and_feed_work_without_a_remote_url(self):
        import_facebook_posts(self.service, archive(), {"text_only": True})
        item = self.item(1012)
        page = Client(HTTP_HOST="archive.example").get(
            f"/rv/{item.date_created.year}/{item.date_created.month}/{item.date_created.day}/{item.slug}/"
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "to Facebook")
        self.assertNotContains(page, 'href=""')
        feed = render_to_string("rss.xml", {"domain": self.domain, "items": [item]})
        self.assertIn(f"<link>https://archive.example/rv/1970/1/1/{item.slug}/</link>", feed)


class FacebookMCPTests(FacebookTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client_record = MCPClient(name="agent", scopes=["domain:owner"])
        self.client_record.rotate_token()
        self.client_record.save()
        self.client_record.domains.add(self.domain)
        self.encoded = base64.b64encode(json.dumps(archive()).encode()).decode()

    def test_submitted_archive_runs_the_shared_importer_as_a_job(self):
        job = submit_facebook_archive(self.client_record, self.domain.id, self.service.id, self.encoded, {"text_only": True})
        self.assertTrue(run_one_job("facebook-worker"))
        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(job.result["created_count"], 5)
        self.assertEqual(job.result["pending_item_count"], 4)
        self.assertNotIn("pending_items", job.result)
        self.assertNotIn("archive_base64", job.payload)
        self.assertTrue(job.payload["options"]["text_only"])
        raw = json.loads(self.item(1003).raw_data)
        self.assertEqual(raw["attachments"], [{"key": attachment_key("posts/media/Mobile/e.jpg"), "path": "posts/media/Mobile/e.jpg"}])

    def test_submission_requires_a_granted_facebook_service_and_valid_input(self):
        twitter = RVService.objects.create(name="Tweets", domain=self.domain, type=RVService.Type.TWITTER)
        other_domain = RVDomain.objects.create(name="other.example", owner=self.owner)
        ungranted = RVService.objects.create(name="FB", domain=other_domain, type=RVService.Type.FACEBOOK)
        cases = [
            (self.domain.id, twitter.id, self.encoded, None, "not_found"),
            (other_domain.id, ungranted.id, self.encoded, None, "not_found"),
            (self.domain.id, self.service.id, "%%%", None, "validation_error"),
            (self.domain.id, self.service.id, base64.b64encode(b"{}").decode(), None, "validation_error"),
            (self.domain.id, self.service.id, self.encoded, {"text_only": "yes"}, "validation_error"),
        ]
        for domain_id, service_id, encoded, options, code in cases:
            with self.subTest(code=code, service=service_id), self.assertRaises(MCPServiceError) as caught:
                submit_facebook_archive(self.client_record, domain_id, service_id, encoded, options)
            self.assertEqual(caught.exception.code, code)
        self.client_record.scopes = []
        self.client_record.save()
        with self.assertRaises(MCPServiceError):
            submit_facebook_archive(self.client_record, self.domain.id, self.service.id, self.encoded)
        self.assertFalse(MCPJob.objects.exists())


def corrupt_png():
    """A PNG whose IDAT chunk checksum is wrong, which Pillow reports with SyntaxError."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(buffer, "PNG")
    content = bytearray(buffer.getvalue())
    idat = content.index(b"IDAT")
    content[idat + 6] ^= 0xFF
    return bytes(content)


class FacebookReviewRegressionTests(FacebookTestMixin, TestCase):
    def test_resume_with_fewer_boxes_still_lists_pending_posts_and_counts_them_existing(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        cross_post = self.item(1010)
        result = import_facebook_posts(self.service, archive(), {})
        self.assertIn(cross_post.pk, [item.pk for item in result["pending_items"]])
        self.assertEqual(result["existing"]["cross_post_with_media"], 1)
        self.assertEqual(result["existing"]["text_only_post"], 1)
        self.assertNotIn("cross_post_with_media", result["skipped"])
        self.assertEqual(result["created_count"], 0)

    def test_corrupt_png_and_truncated_gif_are_rejected_not_errors(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        gif = io.BytesIO()
        Image.new("P", (40, 40)).save(gif, "GIF")
        for timestamp, path, content in (
            (1003, "posts/media/Mobile/e.jpg", corrupt_png()),
            (1010, "posts/media/Photos/h.jpg", gif.getvalue()[:30]),
        ):
            with self.subTest(path=path):
                result = receive_media_chunk(
                    self.service, self.item(timestamp).pk, attachment_key(path), 0, len(content), content, ALL_OPTIONS,
                )
                self.assertEqual((result["status"], result["error"]), ("rejected", "invalid_media"))
                self.assertEqual(result["item_status"], "released")

    def test_out_of_range_media_timestamps_do_not_stop_the_import(self):
        posts = [
            entry(6000 + index, "shared a memory.", "Look", [media(f"Photos/m{index}.jpg", "Then", created=created)])
            for index, created in enumerate((10**20, -(10**12), 2**40, True))
        ]
        result = import_facebook_posts(self.service, posts)
        self.assertEqual((result["created_count"], result["failed_count"]), (4, 0))
        self.assertNotIn("Originally posted", self.item(6000).caption)
        self.assertIn("<blockquote>Then</blockquote>", self.item(6000).caption)

    def test_post_failures_report_the_timestamp(self):
        with override_settings(MCP_MAX_RAW_DATA_BYTES=50):
            result = import_facebook_posts(self.service, [entry(7000, "updated his status.", "Hi")], {"text_only": True})
        self.assertEqual(result["failures"], [{"timestamp": 7000, "code": "limit_exceeded", "message": result["failures"][0]["message"]}])

    def test_expired_staging_and_receipts_of_released_items_are_purged(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        pending, released = self.item(1001), self.item(1012)
        staged = receive_media_chunk(self.service, pending.pk, attachment_key("posts/media/Mobile/a.jpg"), 0, 100, b"x")
        self.assertEqual(staged["status"], "staging")
        ArchiveMediaUpload.objects.create(
            item=released, attachment_key="facebook:stale", size=1,
            status=ArchiveMediaUpload.Status.REJECTED, expires_at=timezone.now(),
        )
        from .facebook_import import purge_archive_uploads

        purge_archive_uploads()
        self.assertEqual(ArchiveMediaUpload.objects.count(), 1)
        purge_archive_uploads(now=timezone.now() + timedelta(days=2))
        self.assertFalse(ArchiveMediaUpload.objects.exists())

    def test_size_change_restarts_a_staged_upload(self):
        import_facebook_posts(self.service, archive())
        item = self.item(1003)
        key = attachment_key("posts/media/Mobile/e.jpg")
        receive_media_chunk(self.service, item.pk, key, 0, 100, b"x" * 10)
        result = receive_media_chunk(self.service, item.pk, key, 10, 200, b"x" * 10)
        self.assertEqual(result["received"], 0)
        self.assertFalse(ArchiveMediaUpload.objects.filter(item=item).exists())
        receive_media_chunk(self.service, item.pk, key, 0, 200, b"x" * 10)
        self.assertEqual(ArchiveMediaUpload.objects.get(item=item).size, 200)

    def test_avif_is_recognised_by_a_compatible_brand(self):
        from .facebook_import import _is_avif

        header = (32).to_bytes(4, "big") + b"ftypmif1" + b"\x00\x00\x00\x00" + b"mif1miafavifMA1B" + b"\x00" * 8
        self.assertTrue(_is_avif(header))
        self.assertFalse(_is_avif((24).to_bytes(4, "big") + b"ftypisom" + b"\x00" * 4 + b"isomavc1" + b"\x00" * 8))

    def test_pending_posts_stay_off_archive_pages_until_released(self):
        import_facebook_posts(self.service, archive(), {"text_only": True})
        visitor = Client(HTTP_HOST="archive.example")
        day = visitor.get("/rv/1970/1/1/")
        self.assertContains(day, "Hello")
        self.assertNotContains(day, "Day out")
        item = self.item(1001)
        for path in ("a", "b", "c"):
            receive_media_chunk(self.service, item.pk, attachment_key(f"posts/media/Mobile/{path}.jpg"), 0, len(jpeg()), jpeg())
        self.assertContains(visitor.get("/rv/1970/1/1/"), "Day out")

    def test_update_content_runs_the_link_pass_unless_skipped(self):
        from django.core.management import call_command

        skips = ["--skip-rss", "--skip-twitter", "--skip-instagram", "--skip-flickr", "--skip-cleanup"]
        with patch("rvservices.facebook_service.find_facebook_links") as links:
            from rvservices.results import OperationResult

            links.return_value = OperationResult()
            call_command("update_content", *skips, stdout=io.StringIO())
            self.assertEqual(links.call_count, 1)
            call_command("update_content", *skips, "--skip-facebook", stdout=io.StringIO())
            self.assertEqual(links.call_count, 1)


class FacebookAdminMediaAuthTests(FacebookTestMixin, TestCase):
    def test_media_endpoint_requires_a_superuser_and_csrf(self):
        from django.urls import reverse

        import_facebook_posts(self.service, archive())
        url = reverse("facebook_media", args=(self.service.id,))
        fields = {
            "item": self.item(1003).pk, "key": attachment_key("posts/media/Mobile/e.jpg"),
            "offset": 0, "size": 3, "options": "{}", "chunk": SimpleUploadedFile("chunk", b"abc"),
        }
        staff = get_user_model().objects.create_user(username="staff", password="pw")
        visitor = Client(HTTP_HOST="archive.example")
        visitor.force_login(staff)
        self.assertEqual(visitor.post(url, fields).status_code, 403)
        fields["chunk"] = SimpleUploadedFile("chunk", b"abc")
        csrf_checked = Client(HTTP_HOST="archive.example", enforce_csrf_checks=True)
        csrf_checked.force_login(self.owner)
        self.assertEqual(csrf_checked.post(url, fields).status_code, 403)
        self.assertFalse(ArchiveMediaUpload.objects.exists())

    def test_rejection_through_the_view_reports_the_dropped_post(self):
        from django.urls import reverse

        import_facebook_posts(self.service, archive())
        browser = Client(HTTP_HOST="archive.example")
        browser.force_login(self.owner)
        response = browser.post(reverse("facebook_media", args=(self.service.id,)), {
            "item": self.item(1003).pk, "key": attachment_key("posts/media/Mobile/e.jpg"),
            "offset": 0, "size": 5, "options": "{}", "chunk": SimpleUploadedFile("chunk", b"junk!"),
        })
        self.assertEqual(response.json(), {"ok": True, "status": "rejected", "error": "unsupported_media", "item_status": "dropped"})


class FacebookMCPMediaRouteTests(FacebookTestMixin, TestCase):
    def test_mcp_client_completes_a_pending_post_with_the_listed_attachment_key(self):
        from .media_import import append_media_upload, begin_media_upload, commit_media_upload, finalize_item_media

        client = MCPClient(name="agent", scopes=["domain:owner"])
        client.rotate_token()
        client.save()
        client.domains.add(self.domain)
        import_facebook_posts(self.service, archive())
        item = self.item(1003)
        attachment = json.loads(item.raw_data)["attachments"][0]
        content = jpeg()
        upload = begin_media_upload(
            client, item.pk, len(content), hashlib.sha256(content).hexdigest(), attachment_key=attachment["key"],
        )
        append_media_upload(client, upload["upload_id"], 0, base64.b64encode(content).decode())
        committed = commit_media_upload(client, upload["upload_id"])["media"]
        item.refresh_from_db()
        finalize_item_media(
            client, item.pk, item.revision, [{"id": committed["id"], "revision": committed["revision"]}], "fb-1",
        )
        item.refresh_from_db()
        self.assertEqual((item.mirror_state, item.mcp_media_completed), (2, True))
        self.assertEqual(pending_files(item), [])


class FacebookReviewRoundTwoTests(FacebookTestMixin, TestCase):
    def test_pending_posts_are_off_the_home_page_item_page_and_feed_until_released(self):
        from rvsite.management.commands.update_content import Command as UpdateContent

        import_facebook_posts(self.service, archive(), {"text_only": True})
        item = self.item(1001)
        day = item.date_created
        item_url = f"/rv/{day.year}/{day.month}/{day.day}/{item.slug}/"
        visitor = Client(HTTP_HOST="archive.example")
        owner = Client(HTTP_HOST="archive.example")
        owner.force_login(self.owner)
        feed_path = self.storage / "media" / self.domain.name / "rss.xml"
        feed_path.parent.mkdir(parents=True, exist_ok=True)

        self.assertNotContains(visitor.get("/"), "Day out")
        self.assertContains(visitor.get("/"), "Hello")
        self.assertEqual(visitor.get(item_url).status_code, 404)
        self.assertEqual(owner.get(item_url).status_code, 200)
        UpdateContent()._generate_domain_feed(self.domain)
        self.assertNotIn("Day out", feed_path.read_text())

        for path in ("a", "b", "c"):
            receive_media_chunk(self.service, item.pk, attachment_key(f"posts/media/Mobile/{path}.jpg"), 0, len(jpeg()), jpeg())
        self.assertContains(visitor.get("/"), "Day out")
        self.assertEqual(visitor.get(item_url).status_code, 200)
        UpdateContent()._generate_domain_feed(self.domain)
        self.assertIn("Day out", feed_path.read_text())

    def test_an_upload_with_fewer_boxes_ticked_never_drops_a_post_selected_at_import(self):
        import_facebook_posts(self.service, archive(), ALL_OPTIONS)
        import_facebook_posts(self.service, archive(), {})
        cross_post = self.item(1010)
        result = receive_media_chunk(
            self.service, cross_post.pk, attachment_key("posts/media/Photos/h.jpg"), 0, 5, b"junk!", {},
        )
        self.assertEqual((result["status"], result["item_status"]), ("rejected", "released"))
        cross_post.refresh_from_db()
        self.assertEqual(cross_post.mirror_state, 2)

    def test_a_post_keeps_its_item_when_the_posts_sharing_its_timestamp_change(self):
        first = entry(8000, "updated his status.", "First", [media("Photos/x1.jpg")])
        second = entry(8000, "updated his status.", "Second", [media("Photos/x2.jpg")])
        self.assertEqual(import_facebook_posts(self.service, [first])["created_count"], 1)
        result = import_facebook_posts(self.service, [first, second])
        self.assertEqual((result["created_count"], result["existing_count"]), (1, 1))
        result = import_facebook_posts(self.service, [second])
        self.assertEqual((result["created_count"], result["existing_count"]), (0, 1))
        self.assertEqual(RVItem.objects.filter(service=self.service, item_id__startswith="8000").count(), 2)

    def test_a_post_edited_on_facebook_keeps_its_item(self):
        import_facebook_posts(self.service, [entry(8100, "updated his status.", "First", [media("Photos/y1.jpg")])])
        edited = entry(8100, "updated his status.", "First, edited", [media("Photos/y1.jpg")])
        result = import_facebook_posts(self.service, [edited])
        self.assertEqual((result["created_count"], result["existing_count"]), (0, 1))
        self.assertIn("First", self.item(8100).caption)
        self.assertNotIn("edited", self.item(8100).caption)

    def test_media_endpoint_rejects_out_of_range_numbers(self):
        from django.urls import reverse

        browser = Client(HTTP_HOST="archive.example")
        browser.force_login(self.owner)
        response = browser.post(reverse("facebook_media", args=(self.service.id,)), {
            "item": 2**70, "key": "facebook:x", "offset": 0, "size": 3, "options": "{}",
            "chunk": SimpleUploadedFile("chunk", b"abc"),
        })
        self.assertEqual(response.status_code, 400)

    def test_mcp_media_upload_rejects_a_corrupt_png_cleanly(self):
        from .media_import import append_media_upload, begin_media_upload, commit_media_upload

        client = MCPClient(name="agent", scopes=["domain:owner"])
        client.rotate_token()
        client.save()
        client.domains.add(self.domain)
        import_facebook_posts(self.service, archive())
        content = corrupt_png()
        upload = begin_media_upload(
            client, self.item(1003).pk, len(content), hashlib.sha256(content).hexdigest(), attachment_key="photo",
        )
        append_media_upload(client, upload["upload_id"], 0, base64.b64encode(content).decode())
        result = commit_media_upload(client, upload["upload_id"])
        self.assertEqual((result["ok"], result["error"]["code"]), (False, "invalid_media"))

    def test_unreadable_exif_keeps_the_image(self):
        from .capabilities import _upright

        image = Image.new("RGB", (4, 2))
        with patch("rvmcp.capabilities.ImageOps.exif_transpose", side_effect=SyntaxError("bad exif")):
            self.assertIs(_upright(image), image)



def corrupt_idat_png():
    """A PNG whose compressed pixel data is damaged but whose checksums are all valid,
    so ``verify()`` passes and only decoding the pixels fails."""
    import struct
    import zlib

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "purple").save(buffer, "PNG")
    content = bytearray(buffer.getvalue())
    start = content.index(b"IDAT") - 4
    length = struct.unpack(">I", content[start:start + 4])[0]
    data = bytearray(content[start + 8:start + 8 + length])
    for index in range(2, len(data)):
        data[index] ^= 0x5A
    crc = struct.pack(">I", zlib.crc32(b"IDAT" + bytes(data)) & 0xFFFFFFFF)
    content[start + 8:start + 12 + length] = bytes(data) + crc
    return bytes(content)


class FacebookReviewRoundThreeTests(FacebookTestMixin, TestCase):
    def test_corrupt_pixel_data_with_valid_checksums_is_rejected(self):
        from .capabilities import _media_poster

        content = corrupt_idat_png()
        with self.assertRaises(MCPServiceError) as raised:
            _media_poster(content, None, 1)
        self.assertEqual(raised.exception.code, "invalid_media")
        import_facebook_posts(self.service, archive(), {"text_only": True})
        item = self.item(1003)
        result = receive_media_chunk(
            self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, len(content), content, {"text_only": True},
        )
        self.assertEqual((result["status"], result["error"]), ("rejected", "invalid_media"))
        self.assertFalse(item.rvmedia_set.exists())

    def test_admin_status_says_a_pending_post_is_waiting_for_media(self):
        import_facebook_posts(self.service, archive())
        item = self.item(1001)
        self.assertFalse(item.is_publicly_visible)
        owner = Client(HTTP_HOST="archive.example")
        owner.force_login(self.owner)
        day = item.date_created
        response = owner.get(f"/rv/{day.year}/{day.month}/{day.day}/{item.slug}/")
        self.assertContains(response, "waiting for its media files")
        self.assertNotContains(response, "shown on the public site")

    def test_moderation_queues_leave_out_posts_waiting_for_media(self):
        self.service.hide_unmoderated = True
        self.service.save(update_fields=["hide_unmoderated"])
        import_facebook_posts(self.service, archive(), {"text_only": True})
        pending, released = self.item(1001), self.item(1012)
        owner = Client(HTTP_HOST="archive.example")
        owner.force_login(self.owner)
        for status in ("unmoderated", "held"):
            with self.subTest(status=status):
                response = owner.get("/rvadmin/moderate/", {"status": status, "same_day": "0"})
                listed = {item.pk for item in response.context["page_obj"]}
                self.assertNotIn(pending.pk, listed)
                self.assertIn(released.pk, listed)

    def test_a_post_edited_while_pending_is_released_not_hidden(self):
        RVItem.objects.filter(service=self.service).delete()
        import_facebook_posts(self.service, archive(), {})
        item = self.item(1003)
        RVItem.objects.filter(pk=item.pk).update(edited=True, caption="My own words")
        result = receive_media_chunk(
            self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 5, b"junk!", {},
        )
        self.assertEqual(result["item_status"], "released")
        item.refresh_from_db()
        self.assertEqual((item.public, item.caption, item.mirror_state), (True, "My own words", 2))


class FacebookCleanupIntegrationTests(FacebookTestMixin, TestCase):
    def test_a_job_whose_archive_was_released_fails_clearly(self):
        client = MCPClient(name="agent", scopes=["domain:owner"])
        client.rotate_token()
        client.save()
        client.domains.add(self.domain)
        encoded = base64.b64encode(json.dumps(archive()).encode()).decode()
        job = submit_facebook_archive(client, self.domain.id, self.service.id, encoded)
        MCPJob.objects.filter(pk=job.pk).update(payload={"service_id": self.service.id, "options": {}})
        job.refresh_from_db()
        from .facebook_import import run_facebook_archive_job

        with self.assertRaises(MCPServiceError) as raised:
            run_facebook_archive_job(job, lambda **_progress: None)
        self.assertEqual(raised.exception.code, "archive_unavailable")

    def test_the_scheduled_cleanup_purges_expired_facebook_staging(self):
        from .housekeeping import purge_expired_mcp_state

        import_facebook_posts(self.service, archive())
        item = self.item(1003)
        receive_media_chunk(self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 100, b"x")
        ArchiveMediaUpload.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        counts = purge_expired_mcp_state()
        self.assertEqual(counts["archive_media_uploads"], 1)
        self.assertFalse(ArchiveMediaUpload.objects.exists())



class FacebookModerationTests(FacebookTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        import_facebook_posts(self.service, archive(), {"text_only": True})
        self.pending, self.released = self.item(1003), self.item(1012)
        self.owner_client = Client(HTTP_HOST="archive.example")
        self.owner_client.force_login(self.owner)

    def listed(self, status, same_day="0"):
        response = self.owner_client.get("/rvadmin/moderate/", {"status": status, "same_day": same_day})
        ids = {item.pk for item in response.context["page_obj"]}
        for _day, day_items in response.context.get("day_groups") or []:
            ids.update(item.pk for item in day_items)
        return ids

    def hand_made_item(self):
        client = MCPClient(name="agent", scopes=["domain:owner"])
        client.rotate_token()
        client.save()
        client.domains.add(self.domain)
        return create_item(client, {
            "service_id": self.service.id,
            "item_id": "by-hand",
            "datetime_created": "2020-01-02T03:04:05+00:00",
            "title": "",
            "caption": "Written by hand",
            "raw_data": {"source": "mcp"},
        })

    def test_pending_posts_are_in_no_moderation_list_or_same_day_group(self):
        RVService.objects.filter(pk=self.service.pk).update(hide_unmoderated=True)
        other_pending = self.item(1001)
        moderated = self.hand_made_item()
        RVItem.objects.filter(pk__in=[other_pending.pk, moderated.pk]).update(moderated=True)
        RVItem.objects.filter(pk__in=[other_pending.pk, moderated.pk, self.released.pk]).update(
            date_created=self.pending.date_created,
        )
        shown_under = {"unmoderated": self.released, "held": self.released, "moderated": moderated, "all": moderated}
        for status, control in shown_under.items():
            for same_day in ("0", "1"):
                with self.subTest(status=status, same_day=same_day):
                    listed = self.listed(status, same_day)
                    self.assertIn(control.pk, listed)
                    self.assertNotIn(self.pending.pk, listed)
                    self.assertNotIn(other_pending.pk, listed)

    def test_a_moderation_save_skips_pending_posts_with_a_warning(self):
        response = self.owner_client.post(
            "/rvadmin/moderate/?status=all",
            {f"decision_{self.pending.pk}": "public", f"decision_{self.released.pk}": "public"},
        )
        self.assertEqual(response.status_code, 302)
        self.pending.refresh_from_db()
        self.released.refresh_from_db()
        self.assertFalse(self.pending.moderated)
        self.assertTrue(self.released.moderated)
        notices = [(message.level_tag, str(message)) for message in get_messages(response.wsgi_request)]
        self.assertIn(("success", "Saved 1 post."), notices)
        self.assertIn("warning", [level for level, _text in notices])
        self.assertIn("Skipped 1 Facebook post", next(text for level, text in notices if level == "warning"))

    def test_hand_made_facebook_items_are_moderated_and_shown_like_any_other(self):
        RVService.objects.filter(pk=self.service.pk).update(hide_unmoderated=True)
        item = self.hand_made_item()
        self.assertEqual(item.mirror_state, 0)
        self.assertFalse(item.is_awaiting_archive_media)
        self.assertIn(item.pk, self.listed("unmoderated"))
        self.assertIn(item.pk, self.listed("held"))
        self.assertFalse(RVItem.objects.publicly_visible().filter(pk=item.pk).exists())

        self.owner_client.post("/rvadmin/moderate/?status=held", {f"decision_{item.pk}": "public"})
        item.refresh_from_db()
        self.assertEqual((item.moderated, item.public), (True, True))
        self.assertTrue(RVItem.objects.publicly_visible().filter(pk=item.pk).exists())
        self.assertTrue(item.is_publicly_visible)
        self.assertIn(item.pk, self.listed("moderated"))

    def test_a_pending_post_whose_record_was_replaced_is_released_to_moderation(self):
        RVItem.objects.filter(pk=self.pending.pk).update(raw_data=json.dumps({"source": "mcp"}))
        self.assertNotIn(self.pending.pk, self.listed("unmoderated"))
        import_facebook_posts(self.service, archive(), {"text_only": True})
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.mirror_state, 2)
        self.assertIn(self.pending.pk, self.listed("unmoderated"))

    def test_a_post_moderated_while_pending_is_released_as_decided(self):
        RVItem.objects.filter(service=self.service).delete()
        import_facebook_posts(self.service, archive(), {})
        item = self.item(1003)
        RVItem.objects.filter(pk=item.pk).update(moderated=True, public=True)
        result = receive_media_chunk(
            self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 5, b"junk!", {},
        )
        self.assertEqual(result["item_status"], "released")
        item.refresh_from_db()
        self.assertTrue(item.public)

    def test_deeply_nested_json_is_a_clean_validation_error(self):
        body = "[" * 100_000
        response = self.owner_client.post(
            reverse("facebook_import", args=(self.service.id,)), body, content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        with self.assertRaises(MCPServiceError) as raised:
            import_facebook_posts(self.service, body.encode())
        self.assertEqual(raised.exception.code, "validation_error")

    def test_an_entry_nested_deeper_than_the_limit_is_an_entry_failure(self):
        # Deep enough to pass the JSON decoder but not the recursive upload_ip scrub.
        deep = '{"timestamp": 1500000000, "title": "", "data": [' + "[" * 3000 + "]" * 3000 + "]}"
        good = json.dumps(entry(1500000001, "updated his status.", "Still here"))
        for depth, ok in ((MAXIMUM_ENTRY_DEPTH, True), (MAXIMUM_ENTRY_DEPTH + 1, False)):
            nested = {"timestamp": 1500000002, "title": "", "data": []}
            cursor = nested["data"]
            for _level in range(depth - 2):
                cursor.append([])
                cursor = cursor[0]
            with self.subTest(depth=depth):
                self.assertEqual(_nesting_depth(nested, MAXIMUM_ENTRY_DEPTH) <= MAXIMUM_ENTRY_DEPTH, ok)

        response = self.owner_client.post(
            reverse("facebook_import", args=(self.service.id,)),
            '{"options": {"text_only": true}, "entries": [' + deep + ", " + good + "]}",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        failures = response.json()["failures"]
        self.assertEqual([(failure["index"], failure["code"]) for failure in failures], [(0, "validation_error")])
        self.assertTrue(RVItem.objects.filter(service=self.service, item_id="1500000001").exists())

        result = import_facebook_posts(self.service, ("[" + deep + ", " + good + "]").encode())
        self.assertEqual([(failure["index"], failure["code"]) for failure in result["failures"]], [(0, "validation_error")])


class FacebookJobPayloadTests(FacebookTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client_record = MCPClient(name="agent", scopes=["domain:owner"])
        self.client_record.rotate_token()
        self.client_record.save()
        self.client_record.domains.add(self.domain)
        self.encoded = base64.b64encode(json.dumps(archive()).encode()).decode()

    @override_settings(MCP_JOB_RETRY_BASE_SECONDS=0)
    def test_the_archive_is_kept_for_a_retry_and_released_on_terminal_failure(self):
        job = submit_facebook_archive(self.client_record, self.domain.id, self.service.id, self.encoded)
        with patch("rvmcp.facebook_import.import_facebook_posts", side_effect=MCPServiceError(
            "unavailable", "Try later.", retryable=True,
        )):
            while run_one_job("facebook-worker"):
                job.refresh_from_db()
                if job.status == MCPJob.Status.QUEUED:
                    self.assertIn("archive_base64", job.payload)
        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.FAILED)
        self.assertNotIn("archive_base64", job.payload)

    def test_scheduled_cleanup_purges_staging_by_the_time_it_is_given(self):
        import_facebook_posts(self.service, archive())
        item = self.item(1003)
        receive_media_chunk(self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 100, b"x")
        purge_expired_mcp_state(now=timezone.now())
        self.assertTrue(ArchiveMediaUpload.objects.exists())
        purge_expired_mcp_state(now=timezone.now() + timedelta(days=30))
        self.assertFalse(ArchiveMediaUpload.objects.exists())

    def test_the_worker_purges_expired_facebook_staging(self):
        from django.core.management import call_command

        import_facebook_posts(self.service, archive())
        item = self.item(1003)
        receive_media_chunk(self.service, item.pk, attachment_key("posts/media/Mobile/e.jpg"), 0, 100, b"x")
        ArchiveMediaUpload.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        call_command("run_mcp_jobs", once=True, stdout=io.StringIO())
        self.assertFalse(ArchiveMediaUpload.objects.exists())
