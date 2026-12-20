from datetime import UTC, datetime
from io import BytesIO
from tempfile import TemporaryDirectory

from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .admin import BrandingImageField
from .models import RVDomain, RVManualSource, RVRelatedLink, RVService


@override_settings(ALLOWED_HOSTS=["example.com", "alias.example.com", "other.example.com"])
class PublicPresentationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username="owner", first_name="Archive Owner")
        cls.domain = RVDomain.objects.create(
            name="example.com", alt_domain="https://alias.example.com", owner=cls.owner,
            display_name="First archive", blurb="About the first archive",
            min_year=2023, max_year=2023,
        )
        cls.other = RVDomain.objects.create(
            name="other.example.com", owner=cls.owner, display_name="Other archive",
        )

    def service(self, name, provider, **changes):
        return RVService.objects.create(
            name=name, domain=self.domain, type=provider,
            last_checked=datetime(2024, 1, 1, tzinfo=UTC), **changes,
        )

    def page(self, host="example.com", path="/"):
        response = self.client.get(path, HTTP_HOST=host)
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.content, "html.parser")

    @staticmethod
    def section(soup, title):
        heading = soup.find("h2", string=title)
        return heading.find_next_sibling("ul").find_all("a") if heading else []

    def test_profiles_are_derived_from_public_identity_even_when_inactive(self):
        self.service("Twitter", "twitter", config={"username": "archivist"}, live=False)
        self.service("Instagram", "instagram", config={"username": "photo.owner"})
        self.service("Flickr", "flickr", config={"username": "photo-owner", "user_id": "123@N01"})
        soup = self.page()
        links = self.section(soup, "Sources")
        self.assertEqual({link["href"] for link in links}, {
            "https://twitter.com/archivist",
            "https://www.instagram.com/photo.owner/",
            "https://www.flickr.com/photos/123@N01/",
        })
        self.assertEqual({link.i["class"][-1] for link in links}, {
            "fa-twitter", "fa-instagram", "fa-flickr",
        })

    def test_flickr_requires_a_valid_nsid_or_an_explicit_public_url(self):
        self.service("No NSID", "flickr", config={"username": "not-a-path-alias"})
        self.service("Invalid NSID", "flickr", config={"username": "display-name", "user_id": "invalid"})
        self.service("Wrong type", "flickr", config={"username": "display-name", "user_id": 123})
        self.service(
            "Manual Flickr profile", "flickr", config={"username": "display-name"},
            source_url="https://www.flickr.com/photos/known-public-alias/",
            source_label="Photos", source_icon="flickr",
        )
        soup = self.page()
        links = self.section(soup, "Sources")
        self.assertEqual([link["href"] for link in links], [
            "https://www.flickr.com/photos/known-public-alias/",
        ])
        self.assertEqual(links[0].get_text(strip=True), "Photos")
        self.assertEqual(links[0].i["class"][-1], "fa-flickr")

    def test_only_explicit_or_derived_public_links_render(self):
        self.service(
            "Private RSS", "rss",
            config={"feed_url": "https://sensitive.example.com/feed?token=secret",
                    "username": "unknown"},
            credentials={"access_token": "private-token"},
            state={"url": "https://internal.example.com/"},
        )
        self.service("Unknown", "new-provider", config={"url": "https://unknown.example.com/"})
        self.service("No profile", "instagram", config={})
        self.service("Malformed", "twitter", config=["unexpected"])
        self.service("Invalid", "twitter", config={"username": "https://invalid.example.com"})
        self.service("Hidden", "twitter", config={"username": "hidden"}, source_hidden=True)
        self.service(
            "Custom", "rss", config={"feed_url": "https://another-secret.example/feed"},
            source_url="https://public.example.com/", source_label="<b>Public</b>",
            source_icon="github", source_rel_me=True,
        )
        self.service(
            "Override", "twitter", config={"username": "original"},
            source_url="https://overridden.example.com/", source_label="Custom label",
            source_icon="none", source_rel_me=True,
        )
        RVManualSource.objects.create(
            domain=self.domain, label="Manual <script>", url="https://manual.example.com/",
            icon="mastodon", rel_me=True,
        )
        soup = self.page()
        links = self.section(soup, "Sources")
        self.assertEqual({link["href"] for link in links}, {
            "https://public.example.com/", "https://overridden.example.com/", "https://manual.example.com/",
        })
        by_label = {link.get_text(strip=True): link for link in links}
        self.assertEqual(by_label["<b>Public</b>"]["rel"], ["me"])
        self.assertEqual(by_label["<b>Public</b>"].i["class"][-1], "fa-github")
        self.assertIsNone(by_label["Custom label"].i)
        self.assertIsNone(by_label["Manual <script>"].script)
        self.assertNotIn("private-token", str(soup))
        self.assertNotIn("token=secret", str(soup))
        self.assertNotIn("internal.example.com", str(soup))

    def test_domains_and_alias_use_own_presentation_across_pages(self):
        self.service("Twitter", "twitter", config={"username": "first"})
        RVService.objects.create(
            name="Instagram", domain=self.other, type="instagram",
            last_checked=datetime(2024, 1, 1, tzinfo=UTC), config={"username": "second"},
        )
        RVRelatedLink.objects.create(
            domain=self.domain, label="Later", url="https://later.example.com/", position=20,
        )
        RVRelatedLink.objects.create(
            domain=self.domain, label="First", url="https://first.example.com/", position=10, rel_me=True,
        )
        RVRelatedLink.objects.create(
            domain=self.other, label="Other", url="https://other.example.com/site",
        )
        self.domain.header_image = "branding/first-header.png"
        self.domain.favicon = "branding/first-icon.png"
        self.domain.save()
        self.other.header_image = "branding/other-header.png"
        self.other.favicon = "branding/other-icon.png"
        self.other.save()

        for host, path in [("example.com", "/"), ("alias.example.com", "/"), ("example.com", "/rv/2023/")]:
            with self.subTest(host=host, path=path):
                soup = self.page(host, path)
                self.assertEqual(soup.title.get_text(), "First archive")
                self.assertEqual(soup.select_one("header p").get_text(), "About the first archive")
                self.assertEqual(self.section(soup, "Sources")[0]["href"], "https://twitter.com/first")
                links = self.section(soup, "Links")
                self.assertEqual([link.get_text() for link in links], ["First", "Later"])
                self.assertEqual(links[0]["rel"], ["me"])
                self.assertEqual(soup.select_one(".header-image")["src"], "/media/branding/first-header.png")
                for relation in ("shortcut icon", "apple-touch-icon"):
                    self.assertEqual(soup.find("link", rel=relation)["href"], "/media/branding/first-icon.png")
                self.assertNotIn("other-header", str(soup))
                self.assertIn("Archive Owner", str(soup))
                self.assertIn("https://github.com/xurble/rearvue", str(soup))
        soup = self.page("other.example.com")
        self.assertEqual(self.section(soup, "Sources")[0]["href"], "https://www.instagram.com/second/")
        self.assertEqual(self.section(soup, "Links")[0].get_text(), "Other")
        self.assertEqual(soup.select_one(".header-image")["src"], "/media/branding/other-header.png")
        self.assertEqual(soup.find("link", rel="apple-touch-icon")["href"], "/media/branding/other-icon.png")
        self.assertNotIn("twitter.com/first", str(soup))

    def test_unconfigured_site_uses_generic_branding_and_omits_empty_sections(self):
        soup = self.page()
        self.assertFalse(self.section(soup, "Sources"))
        self.assertFalse(self.section(soup, "Links"))
        self.assertIsNone(soup.find("h2", string="Sources"))
        self.assertIsNone(soup.find("h2", string="Links"))
        self.assertIsNone(soup.select_one(".header-image"))
        self.assertEqual(soup.find("link", rel="shortcut icon")["href"], "/static/images/icon.png")
        self.assertEqual(soup.find("link", rel="apple-touch-icon")["href"], "/static/images/icon.png")
        for personal_link in ("mastodon.social", "blog.xurble.org", "poplar.farm", "header.jpg"):
            self.assertNotIn(personal_link, str(soup))

    def test_public_urls_are_validated_and_unsafe_stored_values_are_ignored(self):
        for unsafe_url in (
            "javascript:alert(1)", "//example.com", "https://user:secret@example.com/",
            "https://example.com/\\evil", "file:///tmp/image",
        ):
            with self.subTest(url=unsafe_url):
                for model in (RVManualSource, RVRelatedLink):
                    link = model(domain=self.domain, label="Unsafe", url=unsafe_url)
                    with self.assertRaises(ValidationError):
                        link.full_clean()
                    link.save()
                service = self.service("Unsafe source", "rss", source_url=unsafe_url)
                with self.assertRaises(ValidationError):
                    service.full_clean()
        soup = self.page()
        self.assertIsNone(soup.find("h2", string="Sources"))
        self.assertIsNone(soup.find("h2", string="Links"))


@override_settings(ALLOWED_HOSTS=["example.com"])
class BrandingAdminTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser(username="admin", password="password")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.owner)
        self.client.force_login(self.owner)
        self.change_url = reverse("admin:rvsite_rvdomain_change", args=[self.domain.pk])

    @staticmethod
    def upload(filename="photo.png", file_format="PNG", size=(16, 16), suffix=b""):
        output = BytesIO()
        Image.new("RGB", size, "red").save(output, file_format)
        return SimpleUploadedFile(filename, output.getvalue() + suffix, content_type="image/png")

    def domain_form_data(self):
        return {
            "name": self.domain.name,
            "revision": self.domain.revision,
            "owner": self.owner.pk,
            "display_name": self.domain.display_name,
            "min_year": 0,
            "max_year": 0,
            "manual_sources-TOTAL_FORMS": 0,
            "manual_sources-INITIAL_FORMS": 0,
            "related_links-TOTAL_FORMS": 0,
            "related_links-INITIAL_FORMS": 0,
            "_save": "Save",
        }

    def test_admin_uploads_and_inlines(self):
        with TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            response = self.client.get(self.change_url, HTTP_HOST="example.com")
            self.assertContains(response, 'name="header_image"')
            self.assertContains(response, 'name="favicon"')
            data = self.domain_form_data()
            data.update({
                "header_image": self.upload(suffix=b"<script>alert(1)</script>"),
                "favicon": self.upload("favicon.jpg", "JPEG"),
                "manual_sources-TOTAL_FORMS": 1,
                "manual_sources-0-label": "Manual",
                "manual_sources-0-url": "https://manual.example.com/",
                "manual_sources-0-position": 0,
                "manual_sources-0-icon": "link",
                "related_links-TOTAL_FORMS": 1,
                "related_links-0-label": "Related",
                "related_links-0-url": "https://related.example.com/",
                "related_links-0-position": 2,
                "related_links-0-rel_me": "on",
            })
            response = self.client.post(self.change_url, data, HTTP_HOST="example.com")
            self.assertEqual(response.status_code, 302, response.context["errors"] if response.context else "")
            self.domain.refresh_from_db()
            for image in (self.domain.header_image, self.domain.favicon):
                self.assertTrue(image.name.startswith("branding/"))
                self.assertTrue(image.storage.exists(image.name))
                with image.open("rb") as stored:
                    self.assertNotIn(b"<script>", stored.read())
            self.assertEqual(self.domain.manual_sources.get().label, "Manual")
            self.assertTrue(self.domain.related_links.get().rel_me)
            self.assertEqual(self.domain.related_links.get().position, 2)

            data = self.domain_form_data()
            data.update({
                "header_image-clear": "on", "favicon-clear": "on",
                "manual_sources-TOTAL_FORMS": 1,
                "manual_sources-INITIAL_FORMS": 1,
                "manual_sources-0-id": self.domain.manual_sources.get().pk,
                "manual_sources-0-DELETE": "on",
                "related_links-TOTAL_FORMS": 1,
                "related_links-INITIAL_FORMS": 1,
                "related_links-0-id": self.domain.related_links.get().pk,
                "related_links-0-DELETE": "on",
            })
            response = self.client.post(self.change_url, data, HTTP_HOST="example.com")
            self.assertEqual(response.status_code, 302)
            self.domain.refresh_from_db()
            self.assertFalse(self.domain.header_image)
            self.assertFalse(self.domain.favicon)
            self.assertFalse(self.domain.manual_sources.exists())
            self.assertFalse(self.domain.related_links.exists())

    def test_image_field_rejects_invalid_uploads(self):
        field = BrandingImageField(required=False)
        for image in (
            SimpleUploadedFile("malicious.png", b"<html>bad</html>"),
            self.upload("photo.png", "GIF"),
            self.upload("large.png", size=(4097, 1)),
            SimpleUploadedFile("big.png", b"x" * (5 * 1024 * 1024 + 1)),
        ):
            with self.subTest(image=image.name), self.assertRaises(ValidationError):
                field.clean(image)

    def test_admin_exposes_service_overrides(self):
        service = RVService.objects.create(
            name="Service", domain=self.domain, type="rss", last_checked=datetime(2024, 1, 1, tzinfo=UTC),
        )
        response = self.client.get(
            reverse("admin:rvsite_rvservice_change", args=[service.pk]), HTTP_HOST="example.com",
        )
        for name in ("source_label", "source_url", "source_icon", "source_hidden", "source_rel_me"):
            self.assertContains(response, f'name="{name}"')
