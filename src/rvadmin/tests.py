import datetime
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from rvsite.models import RVDomain, RVItem, RVLink, RVService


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
        values = {
            "title": f"Post {item_id}",
            "date_created": datetime.date.today(),
            "datetime_created": timezone.now(),
            **kwargs,
        }
        return RVItem.objects.create(
            service=service,
            domain=service.domain,
            item_id=item_id,
            **values,
        )

    def make_item_on(self, service, item_id, day, hour, **kwargs):
        return self.make_item(
            service,
            item_id,
            date_created=day,
            datetime_created=datetime.datetime(
                day.year, day.month, day.day, hour, tzinfo=datetime.timezone.utc
            ),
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

    # Same-day companions -------------------------------------------------

    DAY = datetime.date(2026, 9, 12)
    OTHER_DAY = datetime.date(2026, 9, 10)

    def make_same_day_fixture(self):
        return {
            "target": self.make_item_on(self.flickr, "target", self.DAY, 10),
            "other_service": self.make_item_on(self.rss, "rss-copy", self.DAY, 11),
            "moderated": self.make_item_on(
                self.flickr, "moderated", self.DAY, 9, moderated=True, public=False
            ),
            "other_day": self.make_item_on(self.rss, "other-day", self.OTHER_DAY, 10),
            "foreign": self.make_item_on(self.foreign, "foreign", self.DAY, 12),
        }

    def companion_ids(self, response):
        return {
            item.id
            for _day, day_items in response.context["day_groups"]
            for item in day_items
            if item.is_companion
        }

    def rendered_ids(self, response):
        soup = BeautifulSoup(response.content, "html.parser")
        return {int(div["id"].removeprefix("item-")) for div in soup.select(".moderation-item")}

    def test_same_day_posts_are_shown_by_default_and_marked_outside_filter(self):
        items = self.make_same_day_fixture()

        response = self.get({"service": self.flickr.id})

        self.assertTrue(response.context["same_day"])
        self.assertEqual(self.listed_ids(response), {items["target"].id})
        self.assertEqual(
            self.companion_ids(response), {items["other_service"].id, items["moderated"].id}
        )
        self.assertEqual(
            [(day, [item.id for item in day_items]) for day, day_items in response.context["day_groups"]],
            [(self.DAY, [items["moderated"].id, items["target"].id, items["other_service"].id])],
        )
        soup = BeautifulSoup(response.content, "html.parser")
        companions = {
            int(div["id"].removeprefix("item-"))
            for div in soup.select(".moderation-item.is-companion")
        }
        self.assertEqual(companions, {items["other_service"].id, items["moderated"].id})
        self.assertEqual(response.content.decode().count("Not in current filter"), 2)
        self.assertIn("12 September 2026", soup.select_one("h3.moderation-day").get_text())

    def test_same_day_excludes_other_days_and_other_domains(self):
        items = self.make_same_day_fixture()

        rendered = self.rendered_ids(self.get({"service": self.flickr.id}))

        self.assertNotIn(items["other_day"].id, rendered)
        self.assertNotIn(items["foreign"].id, rendered)

    def test_same_day_groups_days_newest_first(self):
        newer = self.make_item_on(self.flickr, "newer", self.DAY, 10)
        older = self.make_item_on(self.flickr, "older", self.OTHER_DAY, 10)

        response = self.get()

        self.assertEqual(
            [(day, [item.id for item in day_items]) for day, day_items in response.context["day_groups"]],
            [(self.DAY, [newer.id]), (self.OTHER_DAY, [older.id])],
        )

    def test_same_day_off_gives_flat_filtered_list(self):
        items = self.make_same_day_fixture()

        response = self.get({"service": self.flickr.id, "same_day": "0"})

        self.assertFalse(response.context["same_day"])
        self.assertNotIn("day_groups", response.context)
        self.assertEqual(self.rendered_ids(response), {items["target"].id})
        self.assertNotContains(response, "Not in current filter")
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertIsNone(soup.select_one('input[type="checkbox"][name="same_day"][checked]'))

    def test_checked_box_wins_over_hidden_off_value(self):
        # The form always sends same_day=0 and adds same_day=1 when ticked.
        response = self.client.get(
            f"{self.url}?same_day=0&same_day=1", HTTP_HOST=self.domain.name
        )

        self.assertTrue(response.context["same_day"])

    def test_same_day_setting_survives_pagination_links(self):
        for i in range(30):
            self.make_item(self.flickr, str(i))

        off = self.get({"same_day": "0", "status": "unmoderated"})
        on = self.get({"same_day": "1", "status": "unmoderated"})

        self.assertIn("same_day=0", off.context["filter_query"])
        self.assertContains(off, "same_day=0&amp;page=2")
        self.assertNotIn("same_day", on.context["filter_query"])
        page_two = self.client.get(
            f"{self.url}?{off.context['filter_query']}&page=2", HTTP_HOST=self.domain.name
        )
        self.assertFalse(page_two.context["same_day"])
        self.assertEqual(page_two.context["page_obj"].number, 2)

    def test_same_day_setting_survives_post_save_redirect(self):
        item = self.make_item(self.flickr, "1")
        query = "?status=held&same_day=0"

        response = self.post({f"decision_{item.id}": "public"}, query=query)

        self.assertRedirects(response, f"{self.url}{query}", fetch_redirect_response=False)

    def test_companion_controls_reflect_current_state(self):
        items = self.make_same_day_fixture()

        soup = BeautifulSoup(self.get({"service": self.flickr.id}).content, "html.parser")

        def checked(item):
            return [
                radio["value"]
                for radio in soup.select(f'input[name="decision_{item.id}"]')
                if radio.has_attr("checked")
            ]

        self.assertEqual(checked(items["target"]), ["public"])
        self.assertEqual(checked(items["moderated"]), ["hidden"])
        # An unmoderated companion is not pre-selected, so leaving it alone
        # submits nothing for it.
        self.assertEqual(checked(items["other_service"]), [])

    def test_submitting_a_decision_for_a_companion_saves_it(self):
        items = self.make_same_day_fixture()

        self.post(
            {
                f"decision_{items['target'].id}": "public",
                f"decision_{items['other_service'].id}": "hidden",
            },
            query=f"?service={self.flickr.id}",
        )

        for item in items.values():
            item.refresh_from_db()
        self.assertTrue(items["other_service"].moderated)
        self.assertFalse(items["other_service"].public)
        self.assertTrue(items["target"].moderated)
        self.assertFalse(items["other_day"].moderated)
        self.assertFalse(items["foreign"].moderated)

    def test_companions_do_not_count_towards_page_size(self):
        for i in range(30):
            self.make_item_on(self.flickr, f"f{i}", self.DAY, 10)
        for i in range(5):
            self.make_item_on(self.rss, f"r{i}", self.DAY, 11)

        response = self.get({"service": self.flickr.id})

        self.assertEqual(len(response.context["page_obj"].object_list), 25)
        # The 5 other-service posts, plus the 5 filtered posts that fall on
        # page 2 but share this day.
        self.assertEqual(len(self.companion_ids(response)), 10)
        self.assertContains(response, "Save 25 posts")

    def test_same_day_query_count_does_not_grow_with_companions(self):
        self.make_item_on(self.flickr, "target", self.DAY, 10)

        def count_queries(**params):
            with CaptureQueriesContext(connection) as queries:
                response = self.get({"service": self.flickr.id, **params})
            self.assertEqual(response.status_code, 200)
            return len(queries)

        for i in range(2):
            self.make_item_on(self.rss, f"few-{i}", self.DAY, 11)
        few = count_queries()
        for i in range(10):
            self.make_item_on(self.rss, f"many-{i}", self.DAY, 12)
        many = count_queries()
        flat = count_queries(same_day="0")

        self.assertEqual(few, many)
        # One companion query plus its two prefetches.
        self.assertEqual(many - flat, 3)


@override_settings(**PAGE_RENDER_SETTINGS)
class ItemStatusTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username="admin", password="pw")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.admin)
        self.service = RVService.objects.create(name="Blog", type="rss", domain=self.domain)
        self.held_service = RVService.objects.create(
            name="Held", type="rss", domain=self.domain, hide_unmoderated=True
        )
        self.item = self.make_item(self.service, "1")
        self.client.force_login(self.admin)

    def make_item(self, service, item_id, **kwargs):
        return RVItem.objects.create(
            service=service,
            domain=service.domain,
            item_id=item_id,
            title=f"Post {item_id}",
            date_created=datetime.date(2026, 8, 30),
            datetime_created=datetime.datetime(2026, 8, 30, 12, tzinfo=datetime.timezone.utc),
            **kwargs,
        )

    def post(self, item, data):
        return self.client.post(
            reverse("set_item_status", args=[item.id]),
            data,
            HTTP_HOST=self.domain.name,
            HTTP_REFERER=f"http://{self.domain.name}/back/",
        )

    def item_page(self, item):
        url = reverse(
            "show_item",
            args=[item.date_created.year, item.date_created.month, item.date_created.day, item.get_slug()],
        )
        return self.client.get(url, HTTP_HOST=self.domain.name)

    def test_sets_visibility_and_moderation(self):
        response = self.post(self.item, {"visibility": "hidden", "moderated": "1"})

        self.assertRedirects(response, f"http://{self.domain.name}/back/", fetch_redirect_response=False)
        self.item.refresh_from_db()
        self.assertFalse(self.item.public)
        self.assertTrue(self.item.moderated)

    def test_unchecked_moderated_clears_it(self):
        item = self.make_item(self.service, "2", public=False, moderated=True)

        self.post(item, {"visibility": "public"})

        item.refresh_from_db()
        self.assertTrue(item.public)
        self.assertFalse(item.moderated)

    def test_missing_or_bad_visibility_changes_nothing(self):
        for data in ({}, {"visibility": "maybe", "moderated": "1"}):
            self.post(self.item, data)

            self.item.refresh_from_db()
            self.assertTrue(self.item.public)
            self.assertFalse(self.item.moderated)

    def test_item_from_another_domain_is_404(self):
        other_domain = RVDomain.objects.create(name="other.example", owner=self.admin)
        foreign = self.make_item(
            RVService.objects.create(name="Foreign", type="rss", domain=other_domain), "f"
        )

        response = self.post(foreign, {"visibility": "hidden", "moderated": "1"})

        self.assertEqual(response.status_code, 404)
        foreign.refresh_from_db()
        self.assertTrue(foreign.public)

    def test_requires_superuser_and_post(self):
        user = get_user_model().objects.create_user(username="plain", password="pw")
        self.client.force_login(user)
        self.assertEqual(self.post(self.item, {"visibility": "hidden"}).status_code, 403)

        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("set_item_status", args=[self.item.id]), HTTP_HOST=self.domain.name
        )
        self.assertEqual(response.status_code, 405)

        self.item.refresh_from_db()
        self.assertTrue(self.item.public)

    def test_item_page_shows_status_and_preselects_controls(self):
        item = self.make_item(self.held_service, "h", public=True)

        soup = BeautifulSoup(self.item_page(item).content, "html.parser")

        status = " ".join(soup.select_one(".rvadmin .item-status").get_text().split())
        self.assertEqual(status, "Public · Not moderated · not on the public site: held until moderated")
        form = soup.select_one("form.item-status-form")
        self.assertEqual(form["action"], reverse("set_item_status", args=[item.id]))
        self.assertTrue(form.select_one("input[value=public]").has_attr("checked"))
        self.assertFalse(form.select_one("input[value=hidden]").has_attr("checked"))
        # Saving counts as a moderation decision unless the box is unticked.
        self.assertTrue(form.select_one("input[name=moderated]").has_attr("checked"))

    def test_item_page_status_for_shown_and_hidden_posts(self):
        shown = self.make_item(self.service, "s", moderated=True)
        hidden = self.make_item(self.service, "x", public=False, moderated=True)

        def status(item):
            soup = BeautifulSoup(self.item_page(item).content, "html.parser")
            return " ".join(soup.select_one(".rvadmin .item-status").get_text().split())

        hidden_unmoderated = self.make_item(self.held_service, "hu", public=False)

        self.assertEqual(status(shown), "Public · Moderated · shown on the public site")
        self.assertEqual(status(hidden), "Hidden · Moderated · not on the public site")
        # Hidden wins: moderating it would not publish it, so it is not "held".
        self.assertEqual(
            status(hidden_unmoderated), "Hidden · Not moderated · not on the public site"
        )

    def test_saving_public_with_default_controls_publishes_a_held_post(self):
        item = self.make_item(self.held_service, "h")
        soup = BeautifulSoup(self.item_page(item).content, "html.parser")
        form = soup.select_one("form.item-status-form")
        data = {"visibility": "public"}
        if form.select_one("input[name=moderated]").has_attr("checked"):
            data["moderated"] = "1"

        self.post(item, data)

        self.assertIn(item.id, RVItem.objects.publicly_visible().values_list("id", flat=True))

    def test_saving_bumps_the_revision(self):
        self.post(self.item, {"visibility": "hidden", "moderated": "1"})

        self.item.refresh_from_db()
        self.assertEqual(self.item.revision, 2)

    def test_logged_out_post_redirects_to_login_and_changes_nothing(self):
        self.client.logout()

        response = self.post(self.item, {"visibility": "hidden", "moderated": "1"})

        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.item.refresh_from_db()
        self.assertTrue(self.item.public)
        self.assertFalse(self.item.moderated)

    def test_without_referer_redirects_to_admin_index(self):
        response = self.client.post(
            reverse("set_item_status", args=[self.item.id]),
            {"visibility": "hidden", "moderated": "1"},
            HTTP_HOST=self.domain.name,
        )

        self.assertRedirects(response, reverse("admin_index"), fetch_redirect_response=False)

    def test_item_page_has_no_admin_controls_for_visitors(self):
        self.client.logout()

        soup = BeautifulSoup(self.item_page(self.item).content, "html.parser")

        self.assertIsNone(soup.select_one(".rvadmin"))
        self.assertIsNone(soup.select_one("form.item-status-form"))


@override_settings(**PAGE_RENDER_SETTINGS)
class ContextualizeItemTests(TestCase):
    def setUp(self):
        admin = get_user_model().objects.create_superuser(username="admin", password="pw")
        domain = RVDomain.objects.create(name="example.com", owner=admin)
        service = RVService.objects.create(name="Blog", type="rss", domain=domain)
        self.item = RVItem.objects.create(
            service=service,
            domain=domain,
            item_id="post",
            date_created=datetime.date.today(),
            datetime_created=timezone.now(),
        )
        self.old_link = RVLink.objects.create(item=self.item, url="https://old.example/", is_context=True)
        self.client.force_login(admin)
        self.url = reverse("contextualize_item", args=[self.item.id])

    def context_urls(self):
        return list(self.item.rvlink_set.filter(is_context=True).values_list("url", flat=True))

    def test_empty_link_keeps_the_existing_context_link(self):
        self.client.post(self.url, {"link": ""}, HTTP_HOST="example.com")
        self.assertEqual(self.context_urls(), ["https://old.example/"])

    def test_failed_link_keeps_the_existing_context_link(self):
        with patch("rvadmin.views.make_link", return_value=(False, "not allowed")):
            self.client.post(self.url, {"link": "http://127.0.0.1/"}, HTTP_HOST="example.com")
        self.assertEqual(self.context_urls(), ["https://old.example/"])

    def test_new_link_replaces_the_existing_context_link(self):
        def save_link(link_url, item, is_context=False):
            RVLink.objects.create(item=item, url=link_url, is_context=is_context)
            return (True, "")

        with patch("rvadmin.views.make_link", side_effect=save_link):
            self.client.post(self.url, {"link": "https://new.example/"}, HTTP_HOST="example.com")
        self.assertEqual(self.context_urls(), ["https://new.example/"])



@override_settings(**PAGE_RENDER_SETTINGS)
class InstagramOAuthReturnTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username="admin", password="pw")
        self.domain = RVDomain.objects.create(name="example.com", owner=self.admin)
        self.service = RVService.objects.create(name="Instagram", type="instagram", domain=self.domain)
        self.client.force_login(self.admin)
        self.url = reverse("instagram_oauth_return")
        self.exchange = patch(
            "rvservices.instagram_oauth.exchange_code_for_short_lived_token",
            return_value={"access_token": "short"},
        )
        self.long_lived = patch(
            "rvservices.instagram_graph_service.exchange_short_lived_for_long_lived",
            return_value={"access_token": "long", "expires_in": 3600},
        )
        self.me = patch(
            "rvservices.instagram_graph_service.fetch_me",
            return_value={"id": "999", "username": "someone_else"},
        )
        for patcher in (self.exchange, self.long_lived, self.me):
            patcher.start()
            self.addCleanup(patcher.stop)

    def set_session(self, **values):
        session = self.client.session
        session.update(values)
        session.save()

    def callback(self, **params):
        return self.client.get(self.url, {"code": "abc", **params}, HTTP_HOST="example.com")

    def assert_not_connected(self):
        self.service.refresh_from_db()
        self.assertNotIn("user_id", self.service.config)
        self.assertNotIn("access_token", self.service.credentials)

    def test_no_state_is_rejected_when_the_session_has_none(self):
        self.set_session(instagram_service_id=self.service.id)
        self.callback()
        self.assert_not_connected()

    def test_matching_state_connects(self):
        self.set_session(instagram_service_id=self.service.id, instagram_oauth_state="s1")
        self.callback(state="s1")
        self.service.refresh_from_db()
        self.assertEqual(self.service.config["user_id"], "999")
        self.assertNotIn("instagram_oauth_state", self.client.session)

    def test_state_is_cleared_after_a_failed_callback(self):
        self.set_session(instagram_service_id=self.service.id, instagram_oauth_state="s1")
        self.callback(state="wrong")
        self.assertNotIn("instagram_oauth_state", self.client.session)
        self.callback(state="s1")
        self.assert_not_connected()

    def test_state_is_cleared_after_an_error_callback(self):
        self.set_session(instagram_service_id=self.service.id, instagram_oauth_state="s1")
        self.client.get(self.url, {"error": "access_denied"}, HTTP_HOST="example.com")
        self.assertNotIn("instagram_oauth_state", self.client.session)
