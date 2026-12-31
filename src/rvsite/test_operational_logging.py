import json
import logging
from datetime import UTC, date, datetime
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone
from feeds.models import Enclosure, Post, Source
from flickrapi.exceptions import FlickrError
from PIL import Image

from rearvue.testing import FakeMediaResponse
from rvservices.flickr_service import mirror_flickr, mirror_flickr_item, update_flickr
from rvservices.instagram_graph_service import _download_binary, mirror_instagram
from rvservices.results import OperationResult, log_safe_exception
from rvservices.rss_service import fix_rss_item, mirror_rss
from rvservices.twitter_service import (
    find_twitter_links,
    fix_twitter_item,
    import_archive,
    mirror_twitter,
)
from rvsite.models import RVDomain, RVItem, RVLink, RVMedia, RVService


class ServiceFailureLoggingTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(username="operations-owner")
        self.domain = RVDomain.objects.create(
            name="operations.example.com", owner=owner
        )

    def create_service(self, service_type, **changes):
        values = {
            "name": f"{service_type} service",
            "domain": self.domain,
            "type": service_type,
            "last_checked": datetime(2015, 1, 1, tzinfo=UTC),
        }
        values.update(changes)
        return RVService.objects.create(**values)

    def create_item(self, service, **changes):
        values = {
            "service": service,
            "domain": self.domain,
            "item_id": "provider-item-1",
            "date_created": date(2026, 8, 30),
            "datetime_created": datetime(2026, 8, 30, 12, tzinfo=UTC),
        }
        values.update(changes)
        return RVItem.objects.create(**values)

    def test_missing_archive_item_is_created_with_explicit_upsert(self):
        service = self.create_service("twitter")
        archive = [
            {
                "tweet": {
                    "id": "new-tweet",
                    "full_text": "A new archive item",
                    "created_at": "Sun Aug 30 12:00:00 +0000 2026",
                    "entities": {"user_mentions": [], "urls": []},
                }
            }
        ]

        result = import_archive(service, archive)

        self.assertEqual(result, OperationResult(processed=1))
        self.assertTrue(
            RVItem.objects.filter(service=service, item_id="new-tweet").exists()
        )

    def test_legacy_twitter_import_preserves_existing_tweet(self):
        service = self.create_service("twitter")
        item = self.create_item(service, caption="edited", mirror_state=2)
        tweet = {
            "id": item.item_id,
            "full_text": "archive caption",
            "created_at": "Sun Aug 30 12:00:00 +0000 2026",
            "entities": {"user_mentions": [], "urls": []},
        }
        revision = item.revision
        import_archive(service, [{"tweet": tweet}])
        item.refresh_from_db()
        self.assertEqual((item.caption, item.mirror_state, item.revision), ("edited", 2, revision))

    def test_failed_legacy_twitter_import_leaves_no_placeholder(self):
        service = self.create_service("twitter")
        tweet = {
            "id": "incomplete",
            "full_text": "missing entities",
            "created_at": "Sun Aug 30 12:00:00 +0000 2026",
        }
        with self.assertLogs("rvservices.twitter_service", level="ERROR"):
            result = import_archive(service, [{"tweet": tweet}])
        self.assertEqual(result, OperationResult(failed=1))
        self.assertFalse(RVItem.objects.filter(service=service, item_id=tweet["id"]).exists())

    def test_database_error_is_recorded_as_failure_not_missing_row(self):
        service = self.create_service("twitter")
        archive = [
            {
                "tweet": {
                    "id": "new-tweet",
                    "full_text": "A new archive item",
                    "created_at": "Sun Aug 30 12:00:00 +0000 2026",
                    "entities": {"user_mentions": [], "urls": []},
                }
            }
        ]

        with (
            patch(
                "rvservices.twitter_service.RVItem.objects.get_or_create",
                side_effect=DatabaseError("database unavailable"),
            ),
            self.assertLogs("rvservices.twitter_service", level="ERROR") as logs,
        ):
            result = import_archive(service, archive)

        self.assertEqual(result, OperationResult(failed=1))
        self.assertIn("error_type=DatabaseError", " ".join(logs.output))
        self.assertFalse(RVItem.objects.filter(item_id="new-tweet").exists())

    @patch(
        "rvservices.twitter_service.utils.final_destination",
        return_value="https://x.com/someone/status/1319463552722358273",
    )
    @patch("rvservices.twitter_service.utils.preview_link")
    def test_quote_tweet_tco_link_is_resolved_and_skipped(
        self, preview_link, final_destination
    ):
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            caption="This. <a href='https://t.co/5omGmNSusb'>t.co/5omGmNSusb</a>",
            raw_data=json.dumps(
                {"entities": {"urls": [{"expanded_url": "https://t.co/5omGmNSusb"}]}}
            ),
            mirror_state=1,
        )

        result = find_twitter_links(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(processed=1))
        final_destination.assert_called_once_with("https://t.co/5omGmNSusb")
        preview_link.assert_not_called()
        self.assertEqual(item.mirror_state, 2)

    @patch("rvservices.twitter_service.utils.final_destination")
    @patch(
        "rvservices.twitter_service.utils.preview_link",
        side_effect=lambda url, item: (RVLink(url=url, item=item), ""),
    )
    def test_tweet_links_on_x_and_twitter_are_skipped_without_resolving(
        self, preview_link, final_destination
    ):
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "entities": {
                        "urls": [
                            {"expanded_url": "https://x.com/a/status/1"},
                            {"expanded_url": "http://mobile.twitter.com/b/status/2"},
                            {"expanded_url": "https://example.com/article"},
                        ]
                    }
                }
            ),
            mirror_state=1,
        )

        result = find_twitter_links(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(processed=1))
        final_destination.assert_not_called()
        preview_link.assert_called_once_with("https://example.com/article", item)
        self.assertEqual(
            list(item.rvlink_set.values_list("url", flat=True)),
            ["https://example.com/article"],
        )
        self.assertEqual(item.mirror_state, 2)

    @patch(
        "rvservices.twitter_service.utils.final_destination",
        side_effect=lambda url: url,
    )
    @patch(
        "rvservices.twitter_service.utils.preview_link",
        side_effect=lambda url, item: (RVLink(url=url, item=item), ""),
    )
    def test_archive_url_discovery_stops_at_html_delimiters(
        self, preview_link, final_destination
    ):
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            caption="Visit https://example.com/path<br>after",
            raw_data=json.dumps({"entities": {"urls": []}}),
            mirror_state=1,
        )

        result = find_twitter_links(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(processed=1))
        final_destination.assert_called_once_with("https://example.com/path")
        preview_link.assert_called_once_with("https://example.com/path", item)
        self.assertEqual(
            item.caption,
            'Visit <a href="https://example.com/path">example.com/path</a><br>after',
        )
        self.assertEqual(item.mirror_state, 2)

    def test_malformed_twitter_payload_preserves_state_and_redacts_raw_data(self):
        service = self.create_service("twitter")
        secret = "auth_token=top-secret"
        item = self.create_item(service, raw_data=f"not json {secret}", mirror_state=0)

        with self.assertLogs("rvservices.twitter_service", level="ERROR") as logs:
            result = mirror_twitter(specific_item=item)

        item.refresh_from_db()
        output = " ".join(logs.output)
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)
        self.assertIn("error_type=JSONDecodeError", output)
        self.assertNotIn(secret, output)

    @patch("rvservices.instagram_graph_service.utils.get_public_url")
    def test_provider_timeout_preserves_instagram_state_without_token_leak(
        self, get_public_url
    ):
        get_public_url.side_effect = requests.Timeout(
            "https://graph.instagram.com/media?access_token=top-secret"
        )
        service = self.create_service(
            "instagram",
            credentials={"access_token": "top-secret"},
            config={"user_id": "123"},
        )
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "id": "provider-item-1",
                    "media_type": "IMAGE",
                    "media_url": "https://cdn.example.com/photo.jpg",
                }
            ),
            mirror_state=0,
        )

        with self.assertLogs(
            "rvservices.instagram_graph_service", level="ERROR"
        ) as logs:
            result = mirror_instagram(specific_item=item)

        item.refresh_from_db()
        output = " ".join(logs.output)
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)
        self.assertIn("error_type=Timeout", output)
        self.assertNotIn("top-secret", output)
        self.assertFalse(item.rvmedia_set.exists())

    @override_settings(MIRROR_MAX_MEDIA_BYTES=4)
    @patch("rvservices.instagram_graph_service.utils.get_public_url")
    def test_instagram_download_uses_redirect_safe_bounded_stream(self, get_public_url):
        response = Mock(headers={})
        response.iter_content.return_value = [b"123", b"45"]
        get_public_url.return_value = response

        with self.assertRaisesMessage(ValueError, "configured limit"):
            _download_binary("https://cdn.example.com/photo.jpg")

        get_public_url.assert_called_once_with(
            "https://cdn.example.com/photo.jpg",
            timeout=120,
            stream=True,
        )
        response.close.assert_called_once()

    @patch("rvservices.twitter_service.utils.get_public_url")
    def test_media_decode_failure_preserves_twitter_state(self, get_public_url):
        response = FakeMediaResponse(b"not an image")
        get_public_url.return_value = response
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "entities": {
                        "media": [
                            {
                                "type": "photo",
                                "media_url_https": "https://cdn.example.com/photo.jpg",
                            }
                        ]
                    }
                }
            ),
            mirror_state=0,
        )

        with (
            TemporaryDirectory() as data_store,
            override_settings(DATA_STORE=data_store),
            self.assertLogs("rvservices.twitter_service", level="ERROR") as logs,
        ):
            # Staged files are removed once the staged rows' deletion commits.
            with self.captureOnCommitCallbacks(execute=True):
                result = mirror_twitter(specific_item=item)
            remaining_files = [path for path in Path(data_store).rglob("*") if path.is_file()]

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)
        self.assertIn("error_type=UnidentifiedImageError", " ".join(logs.output))
        self.assertFalse(item.rvmedia_set.exists())
        self.assertEqual(remaining_files, [])

    @patch("rvservices.twitter_service.utils.get_public_url")
    def test_media_write_failure_preserves_twitter_state(self, get_public_url):
        response = FakeMediaResponse(b"image bytes")
        get_public_url.return_value = response
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "entities": {
                        "media": [
                            {
                                "type": "photo",
                                "media_url_https": "https://cdn.example.com/photo.jpg",
                            }
                        ]
                    }
                }
            ),
            mirror_state=0,
        )

        with (
            patch("builtins.open", side_effect=OSError(28, "disk full")),
            self.assertLogs("rvservices.twitter_service", level="ERROR") as logs,
        ):
            result = mirror_twitter(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)
        self.assertIn("error_type=OSError errno=28", " ".join(logs.output))
        self.assertFalse(item.rvmedia_set.exists())

    @patch(
        "rvservices.twitter_service.utils.get_public_url",
        side_effect=requests.Timeout("provider timeout"),
    )
    def test_failed_twitter_repair_preserves_existing_media_and_retries(
        self, _get_public_url
    ):
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "entities": {
                        "media": [
                            {
                                "type": "photo",
                                "media_url_https": "https://cdn.example.com/photo.jpg",
                            }
                        ]
                    }
                }
            ),
            mirror_state=2,
        )
        existing = RVMedia.objects.create(
            item=item,
            media_type=1,
            original_media="media/existing-original.jpg",
            primary_media="media/existing-primary.jpg",
            thumbnail="media/existing-thumbnail.jpg",
        )

        success, _message = fix_twitter_item(item.id)

        item.refresh_from_db()
        self.assertFalse(success)
        self.assertEqual(item.mirror_state, 0)
        self.assertQuerySetEqual(item.rvmedia_set.all(), [existing])

    def test_twitter_payload_without_media_advances_without_touching_existing_media(self):
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps({"full_text": "no media here", "entities": {"urls": []}}),
            mirror_state=0,
        )
        existing = RVMedia.objects.create(
            item=item,
            media_type=1,
            original_media="media/existing-original.jpg",
        )

        with patch("rvservices.twitter_service._mirror_twitter_media") as mirror_media:
            result = mirror_twitter(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(processed=1))
        self.assertEqual(item.mirror_state, 1)
        mirror_media.assert_not_called()
        self.assertTrue(RVMedia.objects.filter(id=existing.id).exists())

    def test_successful_twitter_repair_atomically_replaces_existing_media(self):
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "entities": {
                        "media": [
                            {
                                "type": "photo",
                                "media_url_https": "https://cdn.example.com/photo.jpg",
                            }
                        ]
                    }
                }
            ),
            mirror_state=2,
        )
        existing = RVMedia.objects.create(
            item=item,
            media_type=1,
            original_media="media/existing-original.jpg",
        )

        def create_replacement(target_item, _media_data):
            RVMedia.objects.create(
                item=target_item,
                media_type=1,
                original_media="media/replacement-original.jpg",
            )

        with patch(
            "rvservices.twitter_service._mirror_twitter_media",
            side_effect=create_replacement,
        ):
            result = mirror_twitter(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(processed=1))
        self.assertEqual(item.mirror_state, 1)
        self.assertFalse(RVMedia.objects.filter(id=existing.id).exists())
        self.assertEqual(
            item.rvmedia_set.get().original_media,
            "media/replacement-original.jpg",
        )

    @patch(
        "rvservices.rss_service.utils.get_public_url",
        side_effect=requests.Timeout("provider timeout"),
    )
    def test_failed_rss_repair_preserves_existing_media_and_retries(
        self, _get_public_url
    ):
        service = self.create_service("rss")
        source = Source.objects.create(feed_url="https://example.com/feed.xml")
        post = Post.objects.create(
            source=source,
            title="RSS item",
            body="",
            found=timezone.now(),
            created=timezone.now(),
            guid="rss-repair-item",
            index=1,
        )
        Enclosure.objects.create(
            post=post,
            href="https://cdn.example.com/photo.jpg",
            type="image/jpeg",
        )
        item = self.create_item(
            service,
            raw_data=str(post.id),
            mirror_state=2,
        )
        existing = RVMedia.objects.create(
            item=item,
            media_type=1,
            original_media="media/existing-original.jpg",
            primary_media="media/existing-primary.jpg",
            thumbnail="media/existing-thumbnail.jpg",
        )

        success, _message = fix_rss_item(item.id)

        item.refresh_from_db()
        self.assertFalse(success)
        self.assertEqual(item.mirror_state, 0)
        self.assertQuerySetEqual(item.rvmedia_set.all(), [existing])

    @patch("rvservices.rss_service.utils.get_public_url")
    def test_rss_image_mirror_resizes_while_source_is_open(self, get_public_url):
        image_bytes = BytesIO()
        Image.new("RGB", (4, 2)).save(image_bytes, format="JPEG")
        get_public_url.return_value = FakeMediaResponse(image_bytes.getvalue())
        service = self.create_service("rss")
        source = Source.objects.create(feed_url="https://example.com/feed.xml")
        post = Post.objects.create(
            source=source,
            title="RSS image item",
            body="",
            found=timezone.now(),
            created=timezone.now(),
            guid="rss-image-item",
            index=1,
        )
        Enclosure.objects.create(
            post=post,
            href="https://cdn.example.com/photo.jpg",
            type="image/jpeg",
        )
        item = self.create_item(
            service,
            raw_data=str(post.id),
            mirror_state=0,
        )

        with TemporaryDirectory() as data_store, override_settings(
            DATA_STORE=data_store
        ):
            result = mirror_rss(specific_item=item)
            item.refresh_from_db()
            media = item.rvmedia_set.get()
            thumbnail_exists = Path(data_store, media.thumbnail).is_file()

        self.assertEqual(result, OperationResult(processed=1))
        self.assertEqual(item.mirror_state, 1)
        self.assertTrue(thumbnail_exists)

    def test_missing_rss_post_does_not_starve_later_items(self):
        service = self.create_service("rss")
        source = Source.objects.create(feed_url="https://example.com/feed.xml")
        post = Post.objects.create(
            source=source,
            title="RSS item",
            body="",
            found=timezone.now(),
            created=timezone.now(),
            guid="valid-rss-item",
            index=1,
        )
        valid_item = self.create_item(
            service,
            item_id="valid-rss-item",
            raw_data=str(post.id),
            mirror_state=0,
        )
        stale_item = self.create_item(
            service,
            item_id="stale-rss-item",
            raw_data=str(post.id + 10_000),
            mirror_state=0,
        )

        result = mirror_rss()

        valid_item.refresh_from_db()
        stale_item.refresh_from_db()
        self.assertEqual(result, OperationResult(processed=1, failed=1))
        self.assertEqual(valid_item.mirror_state, 1)
        self.assertEqual(stale_item.mirror_state, 0)

    @patch(
        "rvservices.twitter_service.Image.open",
        side_effect=Image.DecompressionBombError("oversized image"),
    )
    @patch("rvservices.twitter_service.utils.get_public_url")
    def test_decompression_bomb_is_an_operational_item_failure(
        self, get_public_url, _image_open
    ):
        get_public_url.return_value = FakeMediaResponse(b"image bytes")
        service = self.create_service("twitter")
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "entities": {
                        "media": [
                            {
                                "type": "photo",
                                "media_url_https": "https://cdn.example.com/photo.jpg",
                            }
                        ]
                    }
                }
            ),
            mirror_state=0,
        )

        with (
            TemporaryDirectory() as data_store,
            override_settings(DATA_STORE=data_store),
        ):
            result = mirror_twitter(specific_item=item)

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)

    @patch("rvservices.flickr_service._flickr_client")
    def test_flickr_provider_error_does_not_advance_checkpoint(self, client_factory):
        service = self.create_service(
            "flickr",
            config={"user_id": "provider-user"},
            state={"max_update_id": "100"},
        )
        original_checked = service.last_checked
        client = Mock()
        client.people.getPhotos.side_effect = requests.Timeout(
            "Authorization: Bearer top-secret"
        )
        client_factory.return_value = client

        with self.assertLogs("rvservices.flickr_service", level="ERROR") as logs:
            result = update_flickr()

        service.refresh_from_db()
        output = " ".join(logs.output)
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(service.state, {"max_update_id": "100"})
        self.assertEqual(service.last_checked, original_checked)
        self.assertIn("error_type=Timeout", output)
        self.assertNotIn("top-secret", output)

    @patch("rvservices.flickr_service._flickr_client")
    def test_flickr_media_provider_error_remains_item_scoped(self, client_factory):
        service = self.create_service(
            "flickr",
            config={"user_id": "provider-user"},
        )
        item = self.create_item(
            service,
            raw_data=json.dumps(
                {
                    "media": "video",
                    "url_m": "https://cdn.example.com/preview.jpg",
                }
            ),
            mirror_state=0,
        )
        client = Mock()
        client.photos.getSizes.side_effect = FlickrError("provider error")
        client_factory.return_value = client

        result = mirror_flickr()

        item.refresh_from_db()
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)
        self.assertFalse(item.rvmedia_set.exists())

    @patch("rvservices.flickr_service._flickr_client", return_value=Mock())
    def test_flickr_mirrors_extensionless_original_as_jpg(self, _client_factory):
        original_url = "https://cdn.example.com/original"
        primary_url = "https://cdn.example.com/large.jpg"
        image = BytesIO()
        Image.new("RGB", (4, 2)).save(image, format="JPEG")
        content = image.getvalue()
        responses = {
            original_url: FakeMediaResponse(content),
            primary_url: FakeMediaResponse(content),
        }
        service = self.create_service("flickr", config={"user_id": "provider-user"})
        item = self.create_item(
            service,
            raw_data=json.dumps({"media": "photo", "url_o": original_url, "url_l": primary_url}),
            mirror_state=0,
        )

        with (
            patch(
                "rvservices.flickr_service.utils.get_public_url",
                side_effect=lambda url, **_options: responses[url],
            ),
            TemporaryDirectory() as data_store,
            override_settings(DATA_STORE=data_store),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                result = mirror_flickr_item(item)
            item.refresh_from_db()
            media = item.rvmedia_set.get()
            self.assertEqual(result, OperationResult(processed=1))
            self.assertEqual(item.mirror_state, 1)
            self.assertTrue(media.original_media.endswith("_o.jpg"))
            self.assertEqual((Path(data_store) / media.original_media).read_bytes(), content)
            self.assertTrue((Path(data_store) / media.primary_media).is_file())
            self.assertTrue((Path(data_store) / media.thumbnail).is_file())

    def oversized_mirror(self, module, mirror, responses):
        """Run ``mirror`` with ``responses`` served by URL under a 16-byte limit."""
        with (
            patch(
                f"rvservices.{module}.utils.get_public_url",
                side_effect=lambda url, **_options: responses[url],
            ),
            TemporaryDirectory() as data_store,
            override_settings(DATA_STORE=data_store, MIRROR_MAX_MEDIA_BYTES=16),
            self.assertLogs(f"rvservices.{module}", level="ERROR") as logs,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                result = mirror()
            remaining_files = [path for path in Path(data_store).rglob("*") if path.is_file()]
        self.assertIn("error_type=MediaTooLargeError", " ".join(logs.output))
        self.assertEqual(remaining_files, [])
        return result

    def assert_mirror_failed(self, item, result):
        item.refresh_from_db()
        self.assertEqual(result, OperationResult(failed=1))
        self.assertEqual(item.mirror_state, 0)
        self.assertFalse(item.rvmedia_set.exists())

    def test_oversized_twitter_downloads_fail_the_item(self):
        photo = "https://cdn.example.com/photo.jpg"
        twitpic = "https://twitpic.example.com/page"
        video = "https://cdn.example.com/video.mp4"
        poster = "https://cdn.example.com/poster.jpg"
        video_media = {
            "type": "video",
            "media_url_https": poster,
            "video_info": {
                "variants": [{"content_type": "video/mp4", "url": video, "bitrate": 1}]
            },
        }
        big = b"x" * 17
        cases = {
            "declared photo": (
                {"type": "photo", "media_url_https": photo},
                {photo: FakeMediaResponse(big, headers={"Content-Length": "17"})},
            ),
            "twitpic page": (
                {"type": "photo", "media_url_https": twitpic},
                {twitpic: FakeMediaResponse(chunks=[b"<html>", b"x" * 11, b"never read"])},
            ),
            "undeclared video": (
                video_media,
                {video: FakeMediaResponse(chunks=[b"x" * 10, b"x" * 7, b"never read"])},
            ),
            "video poster": (
                video_media,
                {
                    video: FakeMediaResponse(b"video bytes"),
                    poster: FakeMediaResponse(chunks=[b"x" * 16, b"x", b"never read"]),
                },
            ),
        }
        service = self.create_service("twitter")
        for index, (name, (media, responses)) in enumerate(cases.items()):
            with self.subTest(name):
                item = self.create_item(
                    service,
                    item_id=f"oversized-tweet-{index}",
                    raw_data=json.dumps({"entities": {"media": [media]}}),
                    mirror_state=0,
                )

                result = self.oversized_mirror(
                    "twitter_service",
                    lambda: mirror_twitter(specific_item=item),
                    responses,
                )

                self.assert_mirror_failed(item, result)
                for response in responses.values():
                    self.assertLessEqual(response.chunks_read, 2)
                    self.assertTrue(response.closed)

    def test_oversized_rss_enclosure_fails_the_item(self):
        service = self.create_service("rss")
        source = Source.objects.create(feed_url="https://example.com/feed.xml")
        cases = {
            "declared": FakeMediaResponse(b"x" * 17, headers={"Content-Length": "17"}),
            "undeclared": FakeMediaResponse(chunks=[b"x" * 10, b"x" * 7, b"never read"]),
            "understated": FakeMediaResponse(
                chunks=[b"x" * 10, b"x" * 7, b"never read"], headers={"Content-Length": "4"}
            ),
        }
        for index, (name, response) in enumerate(cases.items()):
            with self.subTest(name):
                post = Post.objects.create(
                    source=source,
                    title="RSS podcast",
                    body="",
                    found=timezone.now(),
                    created=timezone.now(),
                    guid=f"oversized-rss-{index}",
                    index=index,
                )
                enclosure = f"https://cdn.example.com/episode-{index}.mp4"
                Enclosure.objects.create(post=post, href=enclosure, type="video/mp4")
                item = self.create_item(
                    service,
                    item_id=f"oversized-rss-{index}",
                    raw_data=str(post.id),
                    mirror_state=0,
                )

                result = self.oversized_mirror(
                    "rss_service",
                    lambda: mirror_rss(specific_item=item),
                    {enclosure: response},
                )

                self.assert_mirror_failed(item, result)
                self.assertLessEqual(response.chunks_read, 2)
                self.assertTrue(response.closed)

    @patch("rvservices.flickr_service._flickr_client", return_value=Mock())
    def test_oversized_flickr_downloads_fail_the_item(self, _client_factory):
        original = "https://cdn.example.com/original.jpg"
        large = "https://cdn.example.com/large.jpg"
        cases = {
            "declared original": {
                original: FakeMediaResponse(b"x" * 17, headers={"Content-Length": "17"}),
            },
            "undeclared primary": {
                original: FakeMediaResponse(b"original"),
                large: FakeMediaResponse(chunks=[b"x" * 10, b"x" * 7, b"never read"]),
            },
        }
        service = self.create_service("flickr", config={"user_id": "provider-user"})
        for index, (name, responses) in enumerate(cases.items()):
            with self.subTest(name):
                item = self.create_item(
                    service,
                    item_id=f"oversized-flickr-{index}",
                    raw_data=json.dumps({"media": "photo", "url_o": original, "url_l": large}),
                    mirror_state=0,
                )

                result = self.oversized_mirror(
                    "flickr_service", lambda: mirror_flickr_item(item), responses
                )

                self.assert_mirror_failed(item, result)
                for response in responses.values():
                    self.assertLessEqual(response.chunks_read, 2)
                    self.assertTrue(response.closed)

    def test_safe_exception_logging_omits_all_sensitive_exception_values(self):
        exception = ValueError(
            "auth_token=one auth_secret=two Authorization=Bearer-three "
            "https://example.com/oauth/callback?code=four&state=five "
            "raw_data=six"
        )

        with self.assertLogs("rvservices.redaction-test", level="ERROR") as logs:
            log_safe_exception(
                logging.getLogger("rvservices.redaction-test"),
                "Provider operation failed service_id=%s item_id=%s",
                10,
                20,
                exc=exception,
            )

        output = " ".join(logs.output)
        self.assertIn("service_id=10 item_id=20 error_type=ValueError", output)
        for secret in ("one", "two", "three", "four", "five", "six"):
            self.assertNotIn(secret, output)


class UpdateContentCommandTests(TestCase):
    @patch(
        "rvservices.twitter_service.find_twitter_links",
        return_value=OperationResult(processed=2),
    )
    @patch(
        "rvservices.twitter_service.mirror_twitter",
        return_value=OperationResult(processed=1, failed=1),
    )
    def test_failed_phase_continues_then_exits_unsuccessfully(
        self, _mirror, find_links
    ):
        output = StringIO()

        with self.assertRaises(CommandError):
            call_command(
                "update_content",
                skip_rss=True,
                skip_instagram=True,
                skip_flickr=True,
                skip_cleanup=True,
                stdout=output,
            )

        find_links.assert_called_once_with()
        command_output = output.getvalue()
        self.assertIn("twitter-mirror=1", command_output)
        self.assertIn("twitter-links completed: processed=2", command_output)
        self.assertNotIn("Content update completed;", command_output)

    @patch(
        "rvservices.twitter_service.find_twitter_links",
        return_value=OperationResult(processed=2),
    )
    @patch(
        "rvservices.twitter_service.mirror_twitter",
        return_value=OperationResult(processed=1),
    )
    def test_successful_run_has_success_summary(self, _mirror, _find_links):
        output = StringIO()

        call_command(
            "update_content",
            skip_rss=True,
            skip_instagram=True,
            skip_flickr=True,
            skip_cleanup=True,
            stdout=output,
        )

        self.assertIn(
            "Content update completed; failed phases/counts: none",
            output.getvalue(),
        )
