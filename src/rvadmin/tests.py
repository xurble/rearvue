import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from rvsite.models import RVDomain, RVItem, RVService


# Render pages regardless of the local settings_server: accept the test host and
# serve static files unhashed (tests don't run collectstatic).
PAGE_RENDER_SETTINGS = {
    "ALLOWED_HOSTS": ["example.com"],
    "STORAGES": {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
}


@override_settings(**PAGE_RENDER_SETTINGS)
class ModerationViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username="admin", password="pw")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.admin)
        self.other_domain = RVDomain.objects.create(name="other.example", owner=self.admin)
        self.flickr = RVService.objects.create(name="Flickr", type="flickr", domain=self.domain)
        self.rss = RVService.objects.create(name="Blog", type="rss", domain=self.domain)
        self.foreign = RVService.objects.create(name="Foreign", type="rss", domain=self.other_domain)
        self.client.force_login(self.admin)
        self.url = reverse("moderate")

    def make_item(self, service, item_id, **kwargs):
        now = timezone.now()
        return RVItem.objects.create(
            service=service,
            domain=service.domain,
            item_id=item_id,
            title=f"Post {item_id}",
            date_created=datetime.date.today(),
            datetime_created=now,
            **kwargs,
        )

    def get(self, params=None):
        return self.client.get(self.url, params or {}, HTTP_HOST=self.domain.name)

    def post(self, data, query=""):
        return self.client.post(f"{self.url}{query}", data, HTTP_HOST=self.domain.name)

    def listed_ids(self, response):
        return {item.id for item in response.context["page_obj"].object_list}

    def test_lists_unmoderated_items_by_default(self):
        pending = self.make_item(self.flickr, "1")
        self.make_item(self.flickr, "2", moderated=True)

        response = self.get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.listed_ids(response), {pending.id})

    def test_filters_by_service(self):
        flickr_item = self.make_item(self.flickr, "1")
        self.make_item(self.rss, "2")

        response = self.get({"service": self.flickr.id})

        self.assertEqual(self.listed_ids(response), {flickr_item.id})

    def test_status_all_includes_moderated(self):
        a = self.make_item(self.flickr, "1")
        b = self.make_item(self.flickr, "2", moderated=True)

        response = self.get({"status": "all"})

        self.assertEqual(self.listed_ids(response), {a.id, b.id})

    def test_service_from_another_domain_is_404(self):
        self.assertEqual(self.get({"service": self.foreign.id}).status_code, 404)
        self.assertEqual(self.get({"service": "nope"}).status_code, 404)

    def test_paginates(self):
        for i in range(30):
            self.make_item(self.flickr, str(i))

        first = self.get()
        second = self.get({"page": 2})

        self.assertEqual(len(first.context["page_obj"].object_list), 25)
        self.assertEqual(len(second.context["page_obj"].object_list), 5)

    def test_save_sets_moderated_and_public_from_decision(self):
        keep = self.make_item(self.flickr, "1", public=False)
        hide = self.make_item(self.flickr, "2", public=True)
        untouched = self.make_item(self.flickr, "3")

        response = self.post(
            {f"decision_{keep.id}": "public", f"decision_{hide.id}": "hidden"},
            query=f"?service={self.flickr.id}",
        )

        self.assertRedirects(
            response, f"{self.url}?service={self.flickr.id}", fetch_redirect_response=False
        )
        for item in (keep, hide, untouched):
            item.refresh_from_db()
        self.assertTrue(keep.moderated)
        self.assertTrue(keep.public)
        self.assertTrue(hide.moderated)
        self.assertFalse(hide.public)
        self.assertFalse(untouched.moderated)
        self.assertEqual(keep.revision, 2)

    def test_save_ignores_items_from_other_domains_and_bad_values(self):
        foreign_item = self.make_item(self.foreign, "1")
        item = self.make_item(self.flickr, "2")

        self.post({
            f"decision_{foreign_item.id}": "hidden",
            f"decision_{item.id}": "maybe",
            "decision_abc": "public",
        })

        foreign_item.refresh_from_db()
        item.refresh_from_db()
        self.assertFalse(foreign_item.moderated)
        self.assertTrue(foreign_item.public)
        self.assertFalse(item.moderated)

    def test_requires_superuser(self):
        user = get_user_model().objects.create_user(username="plain", password="pw")
        self.client.force_login(user)

        self.assertEqual(self.get().status_code, 403)

    def make_held_fixture(self):
        held_service = RVService.objects.create(
            name="Held", type="rss", domain=self.domain, hide_unmoderated=True
        )
        return {
            "held_pending": self.make_item(held_service, "h1"),
            "held_pending_private": self.make_item(held_service, "h2", public=False),
            "held_moderated": self.make_item(held_service, "h3", moderated=True),
            "normal_pending": self.make_item(self.flickr, "n1"),
            "normal_moderated": self.make_item(self.flickr, "n2", moderated=True),
            "service": held_service,
        }

    def test_status_held_lists_only_unmoderated_posts_of_hide_unmoderated_services(self):
        items = self.make_held_fixture()

        response = self.get({"status": "held"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["status"], "held")
        self.assertEqual(
            self.listed_ids(response),
            {items["held_pending"].id, items["held_pending_private"].id},
        )
        self.assertContains(
            response, '<option value="held" selected>Held for moderation</option>', html=True
        )

    def test_status_held_combines_with_service_filter(self):
        items = self.make_held_fixture()

        held = self.get({"status": "held", "service": items["service"].id})
        other_service = self.get({"status": "held", "service": self.flickr.id})

        self.assertEqual(
            self.listed_ids(held),
            {items["held_pending"].id, items["held_pending_private"].id},
        )
        self.assertEqual(self.listed_ids(other_service), set())

    def test_status_held_paginates(self):
        held_service = RVService.objects.create(
            name="Held", type="rss", domain=self.domain, hide_unmoderated=True
        )
        for i in range(30):
            self.make_item(held_service, str(i))
        self.make_item(self.flickr, "normal")

        second = self.get({"status": "held", "page": 2})

        self.assertEqual(second.context["page_obj"].paginator.count, 30)
        self.assertEqual(len(second.context["page_obj"].object_list), 5)
        self.assertIn("status=held", second.context["filter_query"])

    def test_status_held_survives_saving_decisions(self):
        items = self.make_held_fixture()
        query = f"?status=held&service={items['service'].id}"

        response = self.post({f"decision_{items['held_pending'].id}": "public"}, query=query)

        self.assertRedirects(response, f"{self.url}{query}", fetch_redirect_response=False)
        self.assertEqual(
            self.listed_ids(self.get({"status": "held", "service": items["service"].id})),
            {items["held_pending_private"].id},
        )

    def test_status_all_still_includes_held_posts(self):
        items = self.make_held_fixture()

        response = self.get({"status": "all"})

        self.assertEqual(
            self.listed_ids(response),
            {item.id for key, item in items.items() if key != "service"},
        )

    def test_invalid_status_falls_back_to_unmoderated(self):
        items = self.make_held_fixture()

        response = self.get({"status": "bogus"})

        self.assertEqual(response.context["status"], "unmoderated")
        self.assertEqual(
            self.listed_ids(response),
            {
                items["held_pending"].id,
                items["held_pending_private"].id,
                items["normal_pending"].id,
            },
        )
