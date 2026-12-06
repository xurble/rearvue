import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from rvsite.models import RVDomain, RVItem, RVService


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
