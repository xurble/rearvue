import os
import re
import stat
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from rearvue.testing import FakeMediaResponse
from rearvue.utils import (
    MediaTooLargeError,
    _resolve_domain,
    admin_page,
    download_public_media,
    get_extension,
    get_public_url,
    page,
    validate_public_http_url,
    write_media_content,
)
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


class GetExtensionTests(SimpleTestCase):
    def test_extension_comes_from_the_last_path_segment(self):
        self.assertEqual(get_extension("https://example.com/media/photo.jpg"), "jpg")
        self.assertEqual(get_extension("https://example.com/media/photo.jpg?name=orig#top"), "jpg")

    def test_path_without_extension_gives_empty_string(self):
        for url in (
            "https://pbs.example.com/media/XYZ",
            "https://pbs.example.com/media/XYZ?format=jpg",
            "https://example.com",
            "https://cdn.example.com/v1.2/media/XYZ",
        ):
            with self.subTest(url=url):
                self.assertEqual(get_extension(url), "")
@override_settings(MIRROR_MAX_MEDIA_BYTES=8)
class DownloadPublicMediaTests(SimpleTestCase):
    def download(self, response, **options):
        with patch("rearvue.utils.get_public_url", return_value=response) as fetch:
            try:
                return download_public_media("https://cdn.example.com/media.mp4", **options)
            finally:
                fetch.assert_called_once_with(
                    "https://cdn.example.com/media.mp4",
                    timeout=options.get("timeout", 30),
                    stream=True,
                )

    def test_body_within_the_limit_is_returned(self):
        response = FakeMediaResponse(chunks=[b"1234", b"5678"], headers={"Content-Length": "8"})

        self.assertEqual(self.download(response), b"12345678")
        self.assertTrue(response.closed)

    def test_declared_length_over_the_limit_is_rejected_before_reading(self):
        response = FakeMediaResponse(chunks=[b"123456789"], headers={"Content-Length": "9"})

        with self.assertRaises(MediaTooLargeError):
            self.download(response)
        self.assertEqual(response.chunks_read, 0)
        self.assertTrue(response.closed)

    def test_undeclared_body_is_abandoned_once_it_passes_the_limit(self):
        response = FakeMediaResponse(chunks=[b"12345", b"6789", b"never read"])

        with self.assertRaises(MediaTooLargeError):
            self.download(response)
        self.assertEqual(response.chunks_read, 2)
        self.assertTrue(response.closed)

    def test_body_longer_than_its_declared_length_is_abandoned(self):
        response = FakeMediaResponse(
            chunks=[b"12345", b"6789", b"never read"], headers={"Content-Length": "4"}
        )

        with self.assertRaises(MediaTooLargeError):
            self.download(response)
        self.assertEqual(response.chunks_read, 2)

    def test_invalid_declared_length_is_rejected(self):
        for declared in ("-1", "many"):
            with self.subTest(declared=declared):
                response = FakeMediaResponse(b"1", headers={"Content-Length": declared})

                with self.assertRaisesMessage(ValueError, "invalid content length"):
                    self.download(response)
                self.assertTrue(response.closed)

    def test_http_error_closes_the_response(self):
        response = FakeMediaResponse(b"missing", status_code=404)

        with self.assertRaises(requests.HTTPError):
            self.download(response)
        self.assertTrue(response.closed)

    def test_explicit_limit_and_timeout_override_the_defaults(self):
        response = FakeMediaResponse(b"123456789")

        self.assertEqual(self.download(response, max_bytes=9, timeout=120), b"123456789")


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
            self.assertEqual(len(static_urls), 6, html)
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


class ArchiveDateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        owner = get_user_model().objects.create_user(username="archive-owner")
        RVDomain.objects.create(name="example.com", owner=owner)

    def test_nonexistent_dates_return_404(self):
        self.client.raise_request_exception = False
        for path in (
            "/rv/0/",
            "/rv/99999/",
            "/rv/4294967296/",
            "/rv/2024/0/",
            "/rv/2024/13/",
            "/rv/2024/13/1/",
            "/rv/2024/2/31/",
            "/rv/2023/2/29/",
        ):
            with self.subTest(path=path):
                response = self.client.get(path, HTTP_HOST="example.com")
                self.assertEqual(response.status_code, 404)

    def test_valid_date_pages_render(self):
        for path in ("/rv/2024/", "/rv/2024/2/", "/rv/2024/2/29/"):
            with self.subTest(path=path):
                response = self.client.get(path, HTTP_HOST="example.com")
                self.assertEqual(response.status_code, 200)

    def test_item_url_with_invalid_month_and_unknown_slug_returns_404(self):
        self.client.raise_request_exception = False
        for path in ("/rv/2024/13/1/some-slug/", "/rv/2024/99/1/some-slug/"):
            with self.subTest(path=path):
                response = self.client.get(path, HTTP_HOST="example.com")
                self.assertEqual(response.status_code, 404)

    def test_item_url_with_invalid_month_redirects_to_the_item(self):
        domain = RVDomain.objects.get(name="example.com")
        service = RVService.objects.create(
            name="Example feed",
            domain=domain,
            type=RVService.Type.RSS,
            last_checked=datetime(2026, 8, 30, tzinfo=UTC),
        )
        item = RVItem(
            service=service,
            domain=domain,
            item_id="example-item",
            date_created=date(2026, 8, 30),
            datetime_created=datetime(2026, 8, 30, 12, tzinfo=UTC),
        )
        item.save()
        self.client.force_login(domain.owner)

        response = self.client.get(f"/rv/2026/13/30/{item.get_slug()}/", HTTP_HOST="example.com")

        self.assertRedirects(
            response,
            f"/rv/2026/8/30/{item.get_slug()}/",
            status_code=301,
            fetch_redirect_response=False,
        )

    def test_boundary_months_render_only_available_navigation(self):
        first = self.client.get("/rv/1/1/", HTTP_HOST="example.com")
        self.assertContains(first, "/rv/1/2/")
        self.assertNotContains(first, "Earlier")

        last = self.client.get("/rv/9999/12/", HTTP_HOST="example.com")
        self.assertContains(last, "/rv/9999/11/")
        self.assertNotContains(last, "Later")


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


class ResolveDomainTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="resolver")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.user)
        self.other = RVDomain.objects.create(
            name="other.example", alt_domain="https://notexample.com", owner=self.user
        )

    def test_exact_name_matches(self):
        self.assertEqual(_resolve_domain("example.com"), self.domain)

    def test_name_match_ignores_case(self):
        self.assertEqual(_resolve_domain("Example.COM"), self.domain)

    def test_alt_domain_substring_does_not_match(self):
        self.domain.delete()

        self.assertIsNone(_resolve_domain("example.com"))
        self.assertIsNone(_resolve_domain("notexample"))
        self.assertIsNone(_resolve_domain("https"))

    def test_empty_host_resolves_to_no_domain(self):
        self.assertIsNone(_resolve_domain(""))
        self.assertIsNone(_resolve_domain(None))

    def test_alt_domain_with_scheme_matches_its_host(self):
        self.assertEqual(_resolve_domain("notexample.com"), self.other)
        self.assertEqual(_resolve_domain("NotExample.com"), self.other)

    def test_bare_host_alt_domain_matches(self):
        self.other.alt_domain = " Archive.Example/ "
        self.other.save(update_fields=["alt_domain"])

        self.assertEqual(_resolve_domain("archive.example"), self.other)
        self.assertIsNone(_resolve_domain("notexample.com"))

    def test_alt_domain_port_must_match(self):
        self.other.alt_domain = "http://notexample.com:8000/"
        self.other.save(update_fields=["alt_domain"])

        self.assertEqual(_resolve_domain("notexample.com:8000"), self.other)
        self.assertIsNone(_resolve_domain("notexample.com"))

    def test_page_serves_alt_domain_host_and_rejects_a_substring(self):
        decorated = page(lambda request: request.domain)
        factory = RequestFactory()

        self.assertEqual(decorated(factory.get("/", HTTP_HOST="notexample.com")), self.other)
        self.assertEqual(decorated(factory.get("/", HTTP_HOST="otexample.com")).status_code, 404)
        self.assertEqual(decorated(factory.get("/", HTTP_HOST="")).status_code, 404)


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

    def media(self, holder):
        return holder.select(".media-item")

    def test_multiple_media_render_in_sequence_without_carousel(self):
        self.add_media(1, "one.jpg")
        self.add_media(1, "two.jpg")

        holder = self.render()

        self.assertIsNone(holder.select_one(".carousel"))
        self.assertEqual(
            [m["src"] for m in self.media(holder)],
            ["/media/one.jpg_o", "/media/two.jpg_o"],
        )

    def test_videos_come_before_images_in_stored_order(self):
        self.add_media(1, "photo1.jpg")
        self.add_media(2, "clip1.mp4")
        self.add_media(1, "photo2.jpg")
        self.add_media(3, "loop.mp4")
        self.add_media(2, "clip2.mp4")

        srcs = [m["src"] for m in self.media(self.render())]

        self.assertEqual(
            srcs,
            [
                "/media/clip1.mp4_o",
                "/media/loop.mp4_o",
                "/media/clip2.mp4_o",
                "/media/photo1.jpg_o",
                "/media/photo2.jpg_o",
            ],
        )

    def test_media_list_orders_by_primary_key_not_insertion_order(self):
        def add(pk, media_type):
            RVMedia.objects.create(pk=pk, item=self.item, media_type=media_type)

        add(30, 1)
        add(40, 2)
        add(10, 1)
        add(20, 3)

        self.assertEqual([m.pk for m in self.item.media_list], [20, 40, 10, 30])

    def test_videos_render_as_playable_video_with_sound(self):
        self.add_media(1, "photo.jpg")
        self.add_media(2, "clip.mp4")

        holder = self.render()
        video, image = self.media(holder)

        self.assertEqual(image.name, "img")
        self.assertEqual(video.name, "video")
        self.assertEqual(video["src"], "/media/clip.mp4_o")
        self.assertEqual(video["poster"], "/media/clip.mp4_t.jpg")
        self.assertTrue(video.has_attr("controls"))
        self.assertFalse(video.has_attr("muted"))
        self.assertFalse(holder.select("img[src$='.mp4_o']"))

    def test_single_video_renders_with_controls(self):
        self.add_media(2, "clip.mp4")

        holder = self.render()

        self.assertIsNone(holder.select_one(".carousel"))
        self.assertTrue(holder.select_one("video").has_attr("controls"))
