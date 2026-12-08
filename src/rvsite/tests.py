import os
import re
import stat
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from rearvue.utils import admin_page, get_public_url, page, validate_public_http_url, write_media_content
from bs4 import BeautifulSoup

from rvsite.models import RVDomain, RVItem, RVLink, RVMedia, RVService


class PublicUrlTests(SimpleTestCase):
    def test_validate_public_http_url_rejects_non_global_address_ranges(self):
        self.assertIsNone(validate_public_http_url("http://100.64.0.1/resource"))
        self.assertIsNone(validate_public_http_url("http://100.100.100.100/resource"))
        self.assertIsNone(validate_public_http_url("http://[fec0::1]/resource"))

    @patch("rearvue.utils.socket.getaddrinfo")
    def test_validate_public_http_url_rejects_dns_resolving_to_cgnat(self, getaddrinfo):
        getaddrinfo.return_value = [
            (2, 1, 6, "", ("100.64.0.1", 443)),
        ]

        self.assertIsNone(validate_public_http_url("https://example.com/resource"))

    @patch("rearvue.utils._resolve_public_addresses", return_value=("93.184.216.34",))
    @patch("rearvue.utils._request_pinned_public_url")
    def test_get_public_url_validates_redirect_target(self, request_url, _resolve):
        request_url.return_value = SimpleNamespace(
            status_code=302,
            headers={"Location": "http://127.0.0.1/private"},
        )

        with self.assertRaisesMessage(ValueError, "Redirect led"):
            get_public_url("https://example.com/start")

    @patch("rearvue.utils._resolve_public_addresses", return_value=("93.184.216.34",))
    @patch("rearvue.utils._request_pinned_public_url")
    def test_get_public_url_returns_non_redirect_response(self, request_url, _resolve):
        response = SimpleNamespace(status_code=200, headers={})
        request_url.return_value = response

        self.assertIs(get_public_url("https://example.com/image.jpg"), response)
        request_url.assert_called_once_with(
            "https://example.com/image.jpg",
            timeout=30,
            headers=None,
            stream=False,
        )

    @patch("rearvue.utils.requests.Session")
    @patch(
        "rearvue.utils._resolve_public_addresses",
        side_effect=[("93.184.216.34",), ()],
    )
    def test_get_public_url_rejects_dns_rebinding_before_connect(
        self, _resolve, session
    ):
        with self.assertRaisesMessage(ValueError, "exclusively to public"):
            get_public_url("https://example.com/private")

        session.assert_not_called()

    @patch("rearvue.utils.requests.Session")
    @patch("rearvue.utils._resolve_public_addresses", return_value=("93.184.216.34",))
    def test_get_public_url_connects_to_validated_ip_with_original_tls_host(
        self, _resolve, session
    ):
        response_close = Mock()
        response = SimpleNamespace(status_code=200, headers={}, close=response_close)
        session.return_value.get.return_value = response

        returned = get_public_url("https://example.com/image.jpg")

        requested_url = session.return_value.get.call_args.args[0]
        requested_options = session.return_value.get.call_args.kwargs
        self.assertEqual(requested_url, "https://93.184.216.34/image.jpg")
        self.assertEqual(requested_options["headers"]["Host"], "example.com")
        adapter = session.return_value.mount.call_args.args[1]
        self.assertEqual(adapter.server_hostname, "example.com")
        self.assertFalse(session.return_value.trust_env)
        returned.close()
        response_close.assert_called_once()
        session.return_value.close.assert_called_once()


class WriteMediaContentTests(SimpleTestCase):
    def test_written_media_is_readable_by_the_web_server(self):
        # nginx serves /media as a different user, so other-read is required.
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_STORE=directory):
            target = write_media_content("media/example.org/2026/11/18/rss_1_o.jpeg", b"image-bytes")

            self.assertEqual(Path(target).read_bytes(), b"image-bytes")
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o644)
            self.assertEqual(list(Path(target).parent.glob(".media-*")), [])


MANIFEST_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
}


class HashedStaticFilesTests(SimpleTestCase):
    """Run the production static pipeline: collectstatic must succeed (every
    url() in our CSS resolves) and base.html must emit hashed, existing files."""

    def test_collectstatic_and_base_template_use_hashed_existing_files(self):
        with tempfile.TemporaryDirectory() as static_root, override_settings(
            STATIC_ROOT=static_root, STORAGES=MANIFEST_STORAGES
        ):
            # override_settings resets the cached staticfiles storage itself.
            call_command("collectstatic", interactive=False, verbosity=0)
            html = render_to_string("base.html", {"domain": SimpleNamespace(display_name="x")})

            static_urls = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
            self.assertEqual(len(static_urls), 7, html)
            for url in static_urls:
                name = url.removeprefix("/static/")
                self.assertRegex(name, r"\.[0-9a-f]{12}\.", f"not hashed: {url}")
                self.assertTrue((Path(static_root) / name).is_file(), f"missing: {url}")


class DomainOriginTests(SimpleTestCase):
    @override_settings(DEFAULT_DOMAIN_PROTOCOL="https")
    def test_public_origin_falls_back_to_domain_name(self):
        domain = RVDomain(name="example.com", alt_domain="")

        self.assertEqual(domain.public_origin, "https://example.com")

    @override_settings(DEFAULT_DOMAIN_PROTOCOL="https")
    def test_public_origin_preserves_explicit_origin(self):
        domain = RVDomain(name="example.com", alt_domain="http://archive.example.com/")

        self.assertEqual(domain.public_origin, "http://archive.example.com")


class ItemLinkTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(username="owner")
        domain = RVDomain.objects.create(name="example.com", owner=owner)
        service = RVService.objects.create(
            name="Example feed",
            domain=domain,
            type=RVService.Type.RSS,
            last_checked=datetime(2026, 8, 30, tzinfo=UTC),
        )
        self.item = RVItem(
            service=service,
            domain=domain,
            item_id="example-item",
            date_created=date(2026, 8, 30),
            datetime_created=datetime(2026, 8, 30, 12, tzinfo=UTC),
        )
        self.item.save()

    def test_original_links_excludes_context_links(self):
        original_link = RVLink.objects.create(
            item=self.item,
            url="https://example.com/original",
            is_context=False,
        )
        RVLink.objects.create(
            item=self.item,
            url="https://example.com/context",
            is_context=True,
        )

        self.assertQuerySetEqual(self.item.original_links, [original_link])

    def test_misspelled_original_links_alias_is_not_supported(self):
        self.assertFalse(hasattr(self.item, "orginal_links"))


class ItemPersistenceTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(username="item-owner")
        self.domain = RVDomain.objects.create(name="items.example.com", owner=owner)
        self.service = RVService.objects.create(
            name="Example feed",
            domain=self.domain,
            type=RVService.Type.RSS,
            last_checked=datetime(2026, 8, 30, tzinfo=UTC),
        )

    def create_item(self, **changes):
        values = {
            "service": self.service,
            "domain": self.domain,
            "item_id": "manager-created-item",
            "date_created": date(2026, 8, 30),
            "datetime_created": datetime(2026, 8, 30, 12, tzinfo=UTC),
            "title": "Manager-created title",
        }
        values.update(changes)
        return RVItem.objects.create(**values)

    def test_manager_create_generates_slug_without_duplicate_insert(self):
        item = self.create_item()

        self.assertEqual(item.slug, "manager-created-title")
        self.assertEqual(RVItem.objects.count(), 1)
        self.assertEqual(RVItem.objects.get().slug, item.slug)

    def test_update_preserves_slug_and_row(self):
        item = self.create_item()
        original_slug = item.slug

        item.title = "Updated title"
        item.save()

        self.assertEqual(RVItem.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.title, "Updated title")
        self.assertEqual(item.slug, original_slug)


class AccessDecoratorTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="owner")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.user)

    def test_page_returns_404_for_unknown_host(self):
        decorated = page(lambda request: None)
        request = self.factory.get("/", HTTP_HOST="unknown.example")

        self.assertEqual(decorated(request).status_code, 404)

    def test_admin_page_rejects_non_superuser_owner(self):
        decorated = admin_page(lambda request: None)
        request = self.factory.get("/rvadmin/", HTTP_HOST=self.domain.name)
        request.user = self.user

        self.assertEqual(decorated(request).status_code, 403)


class ItemMediaRenderingTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(username="media-owner")
        domain = RVDomain.objects.create(name="example.com", owner=owner)
        service = RVService.objects.create(
            name="Example photos",
            domain=domain,
            type=RVService.Type.INSTAGRAM,
            last_checked=datetime(2026, 8, 30, tzinfo=UTC),
        )
        self.item = RVItem.objects.create(
            service=service,
            domain=domain,
            item_id="carousel-item",
            date_created=date(2026, 8, 30),
            datetime_created=datetime(2026, 8, 30, 12, tzinfo=UTC),
        )

    def add_media(self, media_type, name):
        return RVMedia.objects.create(
            item=self.item,
            media_type=media_type,
            original_media=f"media/{name}_o",
            primary_media=f"media/{name}_o",
            thumbnail=f"media/{name}_t.jpg",
        )

    def render(self):
        html = render_to_string("rvsite/item_detail.html", {"item": self.item})
        return BeautifulSoup(html, "html.parser").select_one("div.media-holder")

    def slides(self, holder):
        return [slide.find(["img", "video"]) for slide in holder.select(".carousel-inner > .item")]

    def test_carousel_videos_render_as_playable_video_with_sound(self):
        self.add_media(1, "photo.jpg")
        self.add_media(2, "clip.mp4")

        holder = self.render()
        image, video = self.slides(holder)

        self.assertEqual(image.name, "img")
        self.assertEqual(video.name, "video")
        self.assertEqual(video["src"], "/media/clip.mp4_o")
        self.assertEqual(video["poster"], "/media/clip.mp4_t.jpg")
        self.assertTrue(video.has_attr("controls"))
        self.assertFalse(video.has_attr("muted"))
        self.assertFalse(holder.select("img[src$='.mp4_o']"))

    def test_carousel_led_by_video_shows_every_slide(self):
        self.add_media(2, "clip.mp4")
        self.add_media(1, "photo.jpg")

        slides = self.slides(self.render())

        self.assertEqual([slide.name for slide in slides], ["video", "img"])

    def test_carousel_with_video_does_not_auto_advance(self):
        self.add_media(1, "photo.jpg")
        self.add_media(2, "clip.mp4")

        carousel = self.render().select_one(".carousel")

        self.assertEqual(carousel["data-interval"], "false")

    def test_image_only_carousel_keeps_auto_advance(self):
        self.add_media(1, "one.jpg")
        self.add_media(1, "two.jpg")

        carousel = self.render().select_one(".carousel")

        self.assertFalse(carousel.has_attr("data-interval"))

    def test_carousel_controls_target_their_own_item(self):
        self.add_media(1, "one.jpg")
        self.add_media(1, "two.jpg")

        holder = self.render()
        carousel_id = f"carousel-{self.item.id}"

        self.assertEqual(holder.select_one(".carousel")["id"], carousel_id)
        targets = {a["href"] for a in holder.select("a.carousel-control")}
        targets |= {li["data-target"] for li in holder.select(".carousel-indicators li")}
        self.assertEqual(targets, {f"#{carousel_id}"})

    def test_single_video_is_not_a_carousel(self):
        self.add_media(2, "clip.mp4")

        holder = self.render()

        self.assertIsNone(holder.select_one(".carousel"))
        self.assertTrue(holder.select_one("video").has_attr("controls"))
