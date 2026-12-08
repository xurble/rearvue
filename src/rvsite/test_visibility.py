import itertools
import tempfile
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from rvsite.models import RVDomain, RVItem, RVMedia, RVService

# Render pages regardless of the local settings_server: accept the test host and
# serve static files unhashed (tests don't run collectstatic).
PAGE_RENDER_SETTINGS = {
    "ALLOWED_HOSTS": ["example.com"],
    "STORAGES": {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
}


class VisibilityFixtureMixin:
    def create_service(self, name, hide_unmoderated):
        return RVService.objects.create(
            name=name,
            domain=self.domain,
            type=RVService.Type.RSS,
            last_checked=datetime(2015, 1, 1, tzinfo=UTC),
            hide_unmoderated=hide_unmoderated,
        )

    def create_item(self, service, title, created=date(2026, 9, 12), **changes):
        values = {
            "service": service,
            "domain": self.domain,
            "item_id": title,
            "title": title,
            "date_created": created,
            "datetime_created": datetime(created.year, created.month, created.day, 12, tzinfo=UTC),
            "mirror_state": 1,
        }
        values.update(changes)
        return RVItem.objects.create(**values)


class PubliclyVisibleQuerySetTests(VisibilityFixtureMixin, TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user(username="visibility-owner")
        self.domain = RVDomain.objects.create(name="example.com", owner=owner)
        self.services = {
            False: self.create_service("Open", hide_unmoderated=False),
            True: self.create_service("Held", hide_unmoderated=True),
        }
        self.items = {}
        for hide, moderated, public in itertools.product((False, True), repeat=3):
            self.items[(hide, moderated, public)] = self.create_item(
                self.services[hide],
                f"hide={hide} moderated={moderated} public={public}",
                moderated=moderated,
                public=public,
            )

    def test_publicly_visible_matrix(self):
        visible = set(RVItem.objects.publicly_visible().values_list("id", flat=True))

        for (hide, moderated, public), item in self.items.items():
            with self.subTest(hide_unmoderated=hide, moderated=moderated, public=public):
                expected = public and (moderated or not hide)
                self.assertEqual(item.id in visible, expected)

    def test_held_for_moderation_matrix(self):
        held = set(RVItem.objects.held_for_moderation().values_list("id", flat=True))

        for (hide, moderated, public), item in self.items.items():
            with self.subTest(hide_unmoderated=hide, moderated=moderated, public=public):
                self.assertEqual(item.id in held, hide and not moderated)

    def test_toggling_hide_unmoderated_applies_to_existing_items_without_rewriting_them(self):
        item = self.items[(False, False, True)]
        service = self.services[False]
        revision = item.revision

        service.hide_unmoderated = True
        service.save()
        self.assertFalse(RVItem.objects.publicly_visible().filter(pk=item.pk).exists())

        service.hide_unmoderated = False
        service.save()
        self.assertTrue(RVItem.objects.publicly_visible().filter(pk=item.pk).exists())

        item.refresh_from_db()
        self.assertEqual(item.revision, revision)
        self.assertTrue(item.public)
        self.assertFalse(item.moderated)

    def test_publicly_visible_is_a_single_query(self):
        with self.assertNumQueries(1):
            items = list(RVItem.objects.publicly_visible().filter(domain=self.domain))
        self.assertEqual(len(items), 3)


@override_settings(**PAGE_RENDER_SETTINGS)
class PublicSurfaceVisibilityTests(VisibilityFixtureMixin, TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="surface-owner")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.owner)
        self.open_service = self.create_service("Open", hide_unmoderated=False)
        self.held_service = self.create_service("Held", hide_unmoderated=True)

        self.held_pending = self.create_item(self.held_service, "Held pending")
        self.held_approved = self.create_item(self.held_service, "Held approved", moderated=True)
        self.held_rejected = self.create_item(
            self.held_service, "Held rejected", moderated=True, public=False
        )
        self.open_pending = self.create_item(self.open_service, "Open pending")

    def get(self, url):
        return self.client.get(url, HTTP_HOST=self.domain.name)

    def assert_lists_only_visible(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Held approved")
        self.assertContains(response, "Open pending")
        self.assertNotContains(response, "Held pending")
        self.assertNotContains(response, "Held rejected")

    def test_index_hides_items_held_for_moderation(self):
        self.assert_lists_only_visible(self.get(reverse("index")))

    def test_month_page_hides_items_held_for_moderation(self):
        self.assert_lists_only_visible(self.get(reverse("show_month", args=[2026, 9])))

    def test_on_this_day_hides_items_held_for_moderation(self):
        last_year = date(2025, 9, 12)
        held_last_year = self.create_item(self.held_service, "Held last year", created=last_year)
        open_last_year = self.create_item(self.open_service, "Open last year", created=last_year)
        for item in (held_last_year, open_last_year):
            RVMedia.objects.create(item=item, media_type=1, thumbnail=f"media/{item.id}_t.jpg")

        response = self.get(reverse("show_day", args=[2026, 9, 12]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["other_items"]), [open_last_year])
        self.assertEqual(
            {item.id for item in response.context["items"]},
            {self.held_approved.id, self.open_pending.id},
        )

    def test_item_page_is_404_for_item_held_for_moderation(self):
        response = self.get(reverse("show_item", args=[2026, 9, 12, self.held_pending.slug]))

        self.assertEqual(response.status_code, 404)

    def test_item_page_shows_approved_item_from_moderated_service(self):
        response = self.get(reverse("show_item", args=[2026, 9, 12, self.held_approved.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["item"], self.held_approved)

    def test_owner_can_still_open_held_item(self):
        self.client.force_login(self.owner)

        response = self.get(reverse("show_item", args=[2026, 9, 12, self.held_pending.slug]))

        self.assertEqual(response.status_code, 200)

    def test_turning_hide_unmoderated_off_shows_existing_items_again(self):
        self.held_service.hide_unmoderated = False
        self.held_service.save()

        response = self.get(reverse("index"))

        self.assertContains(response, "Held pending")
        self.assertNotContains(response, "Held rejected")

    def test_rss_feed_hides_items_held_for_moderation(self):
        with tempfile.TemporaryDirectory() as data_store, override_settings(DATA_STORE=data_store):
            feed_path = Path(data_store) / "media" / self.domain.name / "rss.xml"
            feed_path.parent.mkdir(parents=True)

            call_command(
                "update_content",
                skip_rss=True,
                skip_twitter=True,
                skip_instagram=True,
                skip_flickr=True,
                stdout=StringIO(),
            )

            feed = ET.fromstring(feed_path.read_text(encoding="utf-8"))

        titles = {title.text for title in feed.iterfind("channel/item/title")}
        self.assertEqual(titles, {"Held approved", "Open pending"})
