import base64
import io
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from rearvue.testing import FakeMediaResponse
from rvsite.models import RVDomain, RVItem, RVLink, RVMedia, RVService

from .archive_import import import_twitter_archive, submit_twitter_archive
from .capabilities import (
    create_link,
    create_media,
    create_service,
    get_link,
    get_media,
    list_jobs,
    list_links,
    list_media,
    submit_processing_job,
    update_link,
    update_media,
    update_service,
)
from .destruction import confirm_delete, preview_delete
from .exports import export_json_page, submit_export
from .jobs import run_one_job
from .models import (
    MCPAuditRecord,
    MCPClient,
    MCPDestructivePreview,
    MCPExportSnapshot,
    MCPJob,
)
from .services import MCPServiceError


class MCPCapabilityTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="capability-owner", is_superuser=True)
        self.domain = RVDomain.objects.create(name="archive.example", owner=self.user)
        self.other_domain = RVDomain.objects.create(name="private.example", owner=self.user)
        self.service = RVService.objects.create(
            name="Twitter",
            domain=self.domain,
            type=RVService.Type.TWITTER,
            credentials={"secret": "never-return"},
        )
        self.other_service = RVService.objects.create(
            name="Private",
            domain=self.other_domain,
            type=RVService.Type.RSS,
        )
        self.item = RVItem.objects.create(
            service=self.service,
            domain=self.domain,
            item_id="item-1",
            date_created="2025-01-01",
            datetime_created="2025-01-01T00:00:00Z",
        )
        self.other_item = RVItem.objects.create(
            service=self.other_service,
            domain=self.other_domain,
            item_id="private-item",
            date_created="2025-01-01",
            datetime_created="2025-01-01T00:00:00Z",
        )
        self.client_record = MCPClient(name="capability-agent", scopes=["domain:owner"])
        self.token = self.client_record.rotate_token()
        self.client_record.save()
        self.client_record.domains.add(self.domain)

    def png_base64(self, color="red"):
        output = io.BytesIO()
        Image.new("RGB", (2, 2), color=color).save(output, format="PNG")
        return base64.b64encode(output.getvalue()).decode()

    @patch("rvmcp.capabilities.validate_public_http_url", side_effect=lambda value: value)
    def test_link_crud_is_revisioned_audited_and_domain_scoped(self, _validate):
        link = create_link(
            self.client_record,
            {"item_id": self.item.id, "url": "https://example.com", "title": "Example"},
        )
        self.assertEqual(get_link(self.client_record, link.id)["title"], "Example")
        self.assertEqual(list_links(self.client_record, item_id=self.item.id)["links"][0]["id"], link.id)
        link = update_link(
            self.client_record,
            link.id,
            {"expected_revision": link.revision, "description": "Changed"},
        )
        self.assertEqual((link.description, link.revision), ("Changed", 2))
        private = RVLink.objects.create(item=self.other_item, url="https://private.example")
        with self.assertRaises(MCPServiceError) as caught:
            get_link(self.client_record, private.id)
        self.assertEqual(caught.exception.code, "not_found")
        self.assertEqual(
            set(MCPAuditRecord.objects.values_list("operation", flat=True)),
            {"create_link", "update_link"},
        )

    def test_media_inline_create_replace_and_authenticated_download(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=directory,
            MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
        ):
            media = create_media(
                self.client_record,
                {"item_id": self.item.id, "content_base64": self.png_base64()},
            )
            serialized = get_media(self.client_record, media.id)
            self.assertEqual(serialized["mime_type"], "image/png")
            old_path = Path(directory) / media.original_media
            self.assertTrue(old_path.is_file())
            with self.captureOnCommitCallbacks(execute=True):
                media = update_media(
                    self.client_record,
                    media.id,
                    {"expected_revision": media.revision, "content_base64": self.png_base64("blue")},
                )
            self.assertFalse(old_path.exists())
            self.assertEqual(list_media(self.client_record, item_id=self.item.id)["media"][0]["id"], media.id)

            unauthenticated = self.client.get(f"/mcp-download/media/{media.id}/")
            self.assertEqual(unauthenticated.status_code, 401)
            response = self.client.get(
                f"/mcp-download/media/{media.id}/",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(b"".join(response.streaming_content).startswith(b"\x89PNG"))

    def test_authenticated_download_allows_controlled_legacy_provider_media(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=directory,
            MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
        ):
            relative_path = "media/archive.example/2025/01/01/twitter_1_o.jpg"
            stored = Path(directory) / relative_path
            stored.parent.mkdir(parents=True)
            stored.write_bytes(b"legacy-provider-media")
            media = RVMedia.objects.create(
                item=self.item,
                original_media=relative_path,
                primary_media=relative_path,
                media_type=1,
            )

            response = self.client.get(
                f"/mcp-download/media/{media.id}/",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"legacy-provider-media")

    def test_media_rejects_unsupported_content_and_other_domain(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=directory,
            MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
        ):
            with self.assertRaises(MCPServiceError) as caught:
                create_media(
                    self.client_record,
                    {"item_id": self.item.id, "content_base64": base64.b64encode(b"not-media").decode()},
                )
            self.assertEqual(caught.exception.code, "unsupported_media")
            with self.assertRaises(MCPServiceError) as caught:
                create_media(
                    self.client_record,
                    {"item_id": self.other_item.id, "content_base64": self.png_base64()},
                )
            self.assertEqual(caught.exception.code, "not_found")

    @patch("rvmcp.capabilities.validate_public_http_url", return_value=None)
    def test_link_and_remote_media_reject_non_public_or_oversized_sources(self, _validate):
        with self.assertRaises(MCPServiceError) as caught:
            create_link(
                self.client_record,
                {"item_id": self.item.id, "url": "http://127.0.0.1/private"},
            )
        self.assertEqual(caught.exception.code, "unsafe_url")

        with self.assertRaises(MCPServiceError) as caught:
            create_media(
                self.client_record,
                {"item_id": self.item.id, "source_url": "http://169.254.169.254/latest"},
            )
        self.assertEqual(caught.exception.code, "unsafe_url")

    @patch("rvmcp.capabilities.validate_public_http_url", side_effect=lambda value: value)
    def test_remote_media_stream_stops_at_configured_byte_limit(self, _validate):
        response = Mock()
        response.headers = {}
        response.iter_content.return_value = [b"12345"]
        with (
            tempfile.TemporaryDirectory() as directory,
            override_settings(
                DATA_STORE=directory,
                MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
                MCP_MAX_MEDIA_BYTES=4,
            ),
            patch("rvmcp.capabilities.get_public_url", return_value=response),
            self.assertRaises(MCPServiceError) as caught,
        ):
            create_media(
                self.client_record,
                {"item_id": self.item.id, "source_url": "https://cdn.example/media"},
            )
        self.assertEqual(caught.exception.code, "limit_exceeded")
        response.close.assert_called_once()

    def test_media_download_rejects_symlink_even_inside_generated_storage(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=directory,
            MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
        ):
            media = create_media(
                self.client_record,
                {"item_id": self.item.id, "content_base64": self.png_base64()},
            )
            stored = Path(directory) / media.original_media
            outside = Path(directory) / "outside.png"
            outside.write_bytes(b"private")
            stored.unlink()
            stored.symlink_to(outside)
            response = self.client.get(
                f"/mcp-download/media/{media.id}/",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )
            self.assertEqual(response.status_code, 404)

    def test_service_mutation_accepts_only_non_secret_fields_and_keeps_type_immutable(self):
        service = create_service(
            self.client_record,
            {"domain_id": self.domain.id, "name": "RSS", "type": "rss", "live": False},
        )
        service = update_service(
            self.client_record,
            service.id,
            {"expected_revision": service.revision, "name": "Renamed", "hide_unmoderated": True},
        )
        self.assertEqual((service.name, service.type, service.hide_unmoderated), ("Renamed", "rss", True))
        with self.assertRaises(MCPServiceError):
            update_service(
                self.client_record,
                service.id,
                {"expected_revision": service.revision, "credentials": {"token": "bad"}},
            )

    def test_job_tools_are_domain_scoped_and_reject_arbitrary_operations(self):
        job = submit_processing_job(self.client_record, self.domain.id, "domain_metadata_refresh")
        self.assertEqual(list_jobs(self.client_record)["jobs"][0]["id"], job.id)
        self.assertNotIn("payload", list_jobs(self.client_record)["jobs"][0])
        with self.assertRaises(MCPServiceError):
            submit_processing_job(self.client_record, self.domain.id, "shell", {"command": "id"})
        MCPJob.objects.create(
            client=self.client_record,
            domain=self.other_domain,
            operation="domain_metadata_refresh",
        )
        self.assertEqual(len(list_jobs(self.client_record)["jobs"]), 1)

    def test_json_export_is_snapshot_bound_resumable_and_secret_free(self):
        RVLink.objects.create(item=self.item, url="https://example.com", title="Link")
        RVMedia.objects.create(item=self.item, media_type=1, original_media="secret/path.jpg")
        cursor = None
        exported = []
        snapshot = None
        while True:
            page = export_json_page(
                self.client_record,
                {"domain_ids": [self.domain.id]},
                cursor=cursor,
                limit=2,
            )
            snapshot = snapshot or page["snapshot"]
            self.assertEqual(page["snapshot"], snapshot)
            exported.extend(page["records"])
            if cursor is None:
                RVItem.objects.create(
                    service=self.service,
                    domain=self.domain,
                    item_id="after-snapshot",
                    date_created="2026-01-01",
                    datetime_created="2026-01-01T00:00:00Z",
                )
            cursor = page["next_cursor"]
            if cursor is None:
                break
        encoded = json.dumps(exported)
        self.assertNotIn("never-return", encoded)
        self.assertNotIn("secret/path.jpg", encoded)
        self.assertNotIn("after-snapshot", encoded)
        self.assertEqual(
            {entry["kind"] for entry in exported},
            {"domains", "services", "items", "media_manifest", "links"},
        )
        first = export_json_page(self.client_record, {"domain_ids": [self.domain.id]}, limit=1)
        with self.assertRaises(MCPServiceError) as caught:
            export_json_page(
                self.client_record,
                {"domain_ids": [self.domain.id], "kinds": ["items"]},
                cursor=first["next_cursor"],
                limit=1,
            )
        self.assertEqual(caught.exception.code, "invalid_cursor")

    def test_json_export_preserves_record_values_when_source_changes_between_pages(self):
        later = RVItem.objects.create(
            service=self.service,
            domain=self.domain,
            item_id="item-2",
            date_created="2025-01-02",
            datetime_created="2025-01-02T00:00:00Z",
            title="before snapshot",
        )
        first = export_json_page(
            self.client_record,
            {"domain_ids": [self.domain.id], "kinds": ["items"]},
            limit=1,
        )

        later.title = "after snapshot"
        later.save(update_fields=["title"])
        second = export_json_page(
            self.client_record,
            {"domain_ids": [self.domain.id], "kinds": ["items"]},
            cursor=first["next_cursor"],
            limit=1,
        )

        self.assertEqual(second["records"][0]["record"]["id"], later.id)
        self.assertEqual(second["records"][0]["record"]["title"], "before snapshot")
        self.assertIsNone(second["next_cursor"])

    @override_settings(MCP_MAX_EXPORT_SNAPSHOT_RECORDS=1)
    def test_json_export_rejects_snapshots_above_the_synchronous_record_limit(self):
        RVItem.objects.create(
            service=self.service,
            domain=self.domain,
            item_id="item-2",
            date_created="2025-01-02",
            datetime_created="2025-01-02T00:00:00Z",
        )

        with self.assertRaises(MCPServiceError) as caught:
            export_json_page(
                self.client_record,
                {"domain_ids": [self.domain.id], "kinds": ["items"]},
                limit=1,
            )

        self.assertEqual(caught.exception.code, "limit_exceeded")
        self.assertEqual(MCPExportSnapshot.objects.count(), 0)

    @override_settings(MCP_MAX_EXPORT_SNAPSHOT_RECORDS=1)
    def test_async_export_creates_authenticated_checked_artifact_above_sync_cap(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=directory,
            MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
        ):
            job = submit_export(self.client_record, self.domain.id)
            self.assertTrue(run_one_job("export-worker"))
            job.refresh_from_db()
            self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
            self.assertTrue(job.artifact_sha256)
            self.assertGreater(job.result["record_count"], 1)
            response = self.client.get(
                f"/mcp-download/jobs/{job.id}/",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )
            self.assertEqual(response.status_code, 200)
            body = b"".join(response.streaming_content)
            self.assertEqual(len(body), job.artifact_size)

    def twitter_archive(self):
        return (
            "window.YTD.tweets.part0 = "
            + json.dumps(
                [
                    {
                        "tweet": {
                            "id": "123",
                            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                            "full_text": "<script>alert(1)</script> hello",
                            "entities": {},
                        }
                    },
                    {"bad": "record"},
                ]
            )
        )

    def test_twitter_archive_shared_import_is_idempotent_sanitized_and_job_backed(self):
        result = import_twitter_archive(self.service, self.twitter_archive())
        self.assertEqual((result["processed_count"], result["failed_count"]), (1, 1))
        item = RVItem.objects.get(service=self.service, item_id="123")
        self.assertNotIn("<script>", item.caption)
        self.assertIn("&lt;script&gt;", item.caption)
        import_twitter_archive(self.service, self.twitter_archive())
        self.assertEqual(RVItem.objects.filter(service=self.service, item_id="123").count(), 1)

        archive = base64.b64encode(self.twitter_archive().encode()).decode()
        job = submit_twitter_archive(self.client_record, self.domain.id, self.service.id, archive)
        self.assertTrue(run_one_job("archive-worker"))
        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(len(job.failures), 1)
        self.assertNotIn("archive_base64", json.dumps(job.result))

        with override_settings(MCP_MAX_ARCHIVE_RECORDS=1):
            with self.assertRaises(MCPServiceError) as caught:
                import_twitter_archive(self.service, self.twitter_archive())
            self.assertEqual(caught.exception.code, "limit_exceeded")

    def test_twitter_reimport_preserves_mirrored_and_pending_items(self):
        tweet = {
            "full_text": "original",
            "created_at": "Wed Oct 10 20:19:24 +0000 2018",
            "entities": {"media": [{"type": "photo"}]},
        }
        records = [{"tweet": dict(tweet, id=key)} for key in ("mirrored", "pending")]
        import_twitter_archive(self.service, json.dumps(records))
        items = RVItem.objects.filter(service=self.service, item_id__in=["mirrored", "pending"])
        item = items.get(item_id="mirrored")
        item.caption = "locally edited"
        item.edited = True
        item.mirror_state = 2
        item.save()
        media = RVMedia.objects.create(item=item, original_media="photo.jpg")
        link = RVLink.objects.create(item=item, url="https://example.com/")
        before = list(items.values())

        for record in records:
            record["tweet"]["full_text"] = "changed in the new archive"
            record["tweet"]["created_at"] = "Thu Oct 11 20:19:24 +0000 2018"
        result = import_twitter_archive(self.service, json.dumps(records))

        self.assertEqual(list(items.values()), before)
        self.assertTrue(item.rvmedia_set.filter(pk=media.pk, original_media="photo.jpg").exists())
        self.assertTrue(item.rvlink_set.filter(pk=link.pk, url="https://example.com/").exists())
        self.assertEqual((result["created_count"], result["existing_count"]), (0, 2))

    def test_twitter_job_distinguishes_new_existing_and_filtered_tweets(self):
        records = [
            {"tweet": {"id": key, "full_text": text, "created_at": "Wed Oct 10 20:19:24 +0000 2018"}}
            for key, text in (("item-1", "existing"), ("new", "new tweet"), ("reply", "@someone hello"))
        ]
        archive = base64.b64encode(json.dumps(records).encode()).decode()
        job = submit_twitter_archive(self.client_record, self.domain.id, self.service.id, archive)
        self.assertTrue(run_one_job("archive-worker"))
        job.refresh_from_db()

        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(job.result["processed_count"], 2)
        self.assertEqual(job.result["created_count"], 1)
        self.assertEqual(job.result["existing_count"], 1)
        self.assertEqual(job.result["skipped_count"], 1)
        new = RVItem.objects.get(service=self.service, item_id="new")
        self.assertEqual((new.caption, new.mirror_state), ("new tweet", 1))

    def test_twitter_archive_reports_invalid_entity_containers_per_record(self):
        archive = json.dumps(
            [
                {
                    "tweet": {
                        "id": "bad-entities",
                        "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                        "full_text": "bad entity shape",
                        "entities": [],
                    }
                },
                {
                    "tweet": {
                        "id": "bad-extended-entities",
                        "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                        "full_text": "bad extended entity shape",
                        "entities": {},
                        "extended_entities": None,
                    }
                },
                {
                    "tweet": {
                        "id": "valid-after-bad",
                        "created_at": "Wed Oct 10 20:19:24 +0000 2018",
                        "full_text": "still imported",
                        "entities": {},
                    }
                },
            ]
        )

        result = import_twitter_archive(self.service, archive)

        self.assertEqual(result["processed_count"], 1)
        self.assertEqual(result["failed_count"], 2)
        self.assertEqual(result["failures"][0]["code"], "validation_error")
        self.assertEqual(result["failures"][1]["code"], "validation_error")
        self.assertTrue(
            RVItem.objects.filter(service=self.service, item_id="valid-after-bad").exists()
        )

    @override_settings(MCP_MAX_ARCHIVE_BYTES=220, MCP_MAX_REQUEST_BODY_BYTES=220)
    def test_twitter_archive_reports_encoded_request_limit(self):
        raw_archive = b"[]" + (b" " * 193)
        archive_base64 = base64.b64encode(raw_archive).decode()

        with self.assertRaises(MCPServiceError) as caught:
            submit_twitter_archive(
                self.client_record,
                self.domain.id,
                self.service.id,
                archive_base64,
            )

        self.assertEqual(caught.exception.code, "limit_exceeded")
        self.assertEqual(caught.exception.path, "archive_base64")

    @override_settings(ALLOWED_HOSTS=["archive.example"])
    @patch("rvadmin.views.import_twitter_archive", wraps=import_twitter_archive)
    def test_admin_twitter_upload_uses_shared_importer(self, shared_import):
        import_twitter_archive(self.service, self.twitter_archive())
        self.client.force_login(self.user)
        archive = SimpleUploadedFile("tweets.js", self.twitter_archive().encode(), content_type="text/javascript")
        response = self.client.post(
            f"/rvadmin/twitter_connect/{self.service.id}/",
            {"action": "archive", "archive": archive},
            HTTP_HOST=self.domain.name,
        )
        self.assertEqual(response.status_code, 302)
        messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertIn("0 imported, 1 already present, 0 skipped, 1 failed", messages[0])
        called_service, called_archive = shared_import.call_args.args
        self.assertEqual(called_service, self.service)
        self.assertTrue(called_archive.startswith(b"window.YTD.tweets.part0"))

    @override_settings(ALLOWED_HOSTS=["archive.example"], MCP_MAX_ARCHIVE_BYTES=4)
    @patch("rvadmin.views.import_twitter_archive")
    def test_admin_twitter_upload_rejects_declared_oversize_before_import(self, shared_import):
        self.client.force_login(self.user)
        archive = SimpleUploadedFile("tweets.js", b"12345", content_type="text/javascript")

        response = self.client.post(
            f"/rvadmin/twitter_connect/{self.service.id}/",
            {"action": "archive", "archive": archive},
            HTTP_HOST=self.domain.name,
        )

        self.assertEqual(response.status_code, 302)
        shared_import.assert_not_called()

    @override_settings(MCP_MAX_ARCHIVE_BYTES=4)
    def test_admin_twitter_upload_reads_at_most_limit_plus_one(self):
        from rvadmin.views import _read_twitter_archive_upload

        upload = Mock(size=4)
        upload.read.return_value = b"1234"

        self.assertEqual(_read_twitter_archive_upload(upload), b"1234")
        upload.read.assert_called_once_with(5)

    @patch("rvservices.twitter_service.utils.get_public_url")
    def test_media_mirror_rejects_twitter_content_type_path_traversal(self, get_public_url):
        response = FakeMediaResponse(b"attacker-content")
        self.item.raw_data = json.dumps(
            {
                "entities": {
                    "media": [
                        {
                            "type": "video",
                            "media_url_https": "https://example.com/thumb.jpg",
                            "video_info": {
                                "variants": [
                                    {
                                        "bitrate": 1000,
                                        "content_type": "video/../../../../../../../escape/proof.bin",
                                        "url": "https://example.com/video",
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        )
        self.item.save(update_fields=["raw_data"])
        get_public_url.return_value = response

        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=str(Path(directory) / "data"),
            MCP_GENERATED_ROOT=str(Path(directory) / "data" / "mcp-generated"),
        ):
            job = submit_processing_job(
                self.client_record,
                self.domain.id,
                "media_mirror",
                {"item_ids": [self.item.id]},
            )
            self.assertTrue(run_one_job("mirror-worker"))
            job.refresh_from_db()

            self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
            self.assertEqual(job.result["failed"], 1)
            self.assertFalse((Path(directory) / "escape" / "proof.bin").exists())
            self.assertFalse(RVMedia.objects.filter(item=self.item).exists())

    def test_confirmed_delete_is_single_use_and_revalidates_impact(self):
        link = RVLink.objects.create(item=self.item, url="https://example.com")
        preview = preview_delete(self.client_record, self.domain.id, "links", [link.id])
        with self.assertRaises(MCPServiceError) as caught:
            confirm_delete(self.client_record, preview["id"], "wrong")
        self.assertEqual(caught.exception.code, "invalid_confirmation")
        failed_audit = MCPAuditRecord.objects.filter(operation="confirm_delete").latest("id")
        self.assertEqual(failed_audit.outcome, MCPAuditRecord.Outcome.FAILURE)
        self.assertEqual(failed_audit.details["code"], "invalid_confirmation")
        result = confirm_delete(
            self.client_record,
            preview["id"],
            preview["confirmation_token"],
        )
        self.assertEqual(result["deleted"]["ids"], [link.id])
        self.assertFalse(RVLink.objects.filter(pk=link.id).exists())
        with self.assertRaises(MCPServiceError) as caught:
            confirm_delete(self.client_record, preview["id"], preview["confirmation_token"])
        self.assertEqual(caught.exception.code, "confirmation_used")

        link = RVLink.objects.create(item=self.item, url="https://example.net")
        preview = preview_delete(self.client_record, self.domain.id, "links", [link.id])
        link.title = "changed"
        link.save(update_fields=["title"])
        with self.assertRaises(MCPServiceError) as caught:
            confirm_delete(self.client_record, preview["id"], preview["confirmation_token"])
        self.assertEqual(caught.exception.code, "impact_changed")
        conflict_audit = MCPAuditRecord.objects.filter(operation="confirm_delete").latest("id")
        self.assertEqual(conflict_audit.outcome, MCPAuditRecord.Outcome.CONFLICT)
        self.assertEqual(conflict_audit.details["code"], "impact_changed")

    def test_item_delete_clears_poster_and_reports_controlled_cleanup(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            DATA_STORE=directory,
            MCP_GENERATED_ROOT=str(Path(directory) / "mcp-generated"),
        ):
            media = create_media(
                self.client_record,
                {"item_id": self.item.id, "content_base64": self.png_base64()},
            )
            stored = Path(directory) / media.original_media
            self.domain.poster_image = self.item
            self.domain.save(update_fields=["poster_image"])
            preview = preview_delete(self.client_record, self.domain.id, "items", [self.item.id])
            with self.captureOnCommitCallbacks(execute=True):
                confirm_delete(
                    self.client_record,
                    preview["id"],
                    preview["confirmation_token"],
                )
            self.domain.refresh_from_db()
            self.assertIsNone(self.domain.poster_image)
            self.assertFalse(stored.exists())
            audit_record = MCPAuditRecord.objects.filter(operation="confirm_delete").latest("id")
            self.assertEqual(audit_record.details["cleanup_failures"], [])

    def test_item_delete_rejects_poster_impact_outside_current_domain_grants(self):
        self.other_domain.poster_image = self.item
        self.other_domain.save(update_fields=["poster_image"])
        original_revision = self.other_domain.revision

        with self.assertRaises(MCPServiceError) as caught:
            preview_delete(self.client_record, self.domain.id, "items", [self.item.id])

        self.assertEqual(caught.exception.code, "not_found")
        self.other_domain.refresh_from_db()
        self.assertEqual(self.other_domain.poster_image_id, self.item.id)
        self.assertEqual(self.other_domain.revision, original_revision)
        self.assertTrue(RVItem.objects.filter(pk=self.item.id).exists())

        self.client_record.domains.add(self.other_domain)
        preview = preview_delete(
            self.client_record,
            self.domain.id,
            "items",
            [self.item.id],
        )
        self.client_record.domains.remove(self.other_domain)

        with self.assertRaises(MCPServiceError) as caught:
            confirm_delete(
                self.client_record,
                preview["id"],
                preview["confirmation_token"],
            )

        self.assertEqual(caught.exception.code, "not_found")
        self.other_domain.refresh_from_db()
        self.assertEqual(self.other_domain.poster_image_id, self.item.id)
        self.assertEqual(self.other_domain.revision, original_revision)
        self.assertTrue(RVItem.objects.filter(pk=self.item.id).exists())

    @override_settings(MCP_DESTRUCTIVE_PREVIEW_TTL_SECONDS=1)
    def test_delete_preview_is_bounded_expiring_and_domain_scoped(self):
        private = RVLink.objects.create(item=self.other_item, url="https://private.example")
        with self.assertRaises(MCPServiceError) as caught:
            preview_delete(self.client_record, self.other_domain.id, "links", [private.id])
        self.assertEqual(caught.exception.code, "not_found")
        preview = preview_delete(
            self.client_record,
            self.domain.id,
            "items",
            [self.item.id],
        )
        MCPDestructivePreview.objects.filter(pk=preview["id"]).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with self.assertRaises(MCPServiceError) as caught:
            confirm_delete(self.client_record, preview["id"], preview["confirmation_token"])
        self.assertEqual(caught.exception.code, "confirmation_expired")
        with override_settings(MCP_MAX_DESTRUCTIVE_RECORDS=0):
            with self.assertRaises(MCPServiceError) as caught:
                preview_delete(self.client_record, self.domain.id, "items", [self.item.id])
            self.assertEqual(caught.exception.code, "limit_exceeded")
