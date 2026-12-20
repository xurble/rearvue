import base64
import io
import json
import tempfile
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from rvsite.models import RVDomain, RVItem, RVService

from . import jobs
from .archive_import import submit_twitter_archive
from .capabilities import serialize_job
from .destruction import preview_delete
from .exports import submit_export
from .housekeeping import purge_expired_mcp_state
from .jobs import recover_expired_jobs, run_one_job
from .models import (
    MCPClient,
    MCPDestructivePreview,
    MCPExportSnapshot,
    MCPIdempotencyRecord,
    MCPJob,
)
from .services import MCPServiceError


@contextmanager
def private_storage():
    """Give each test its own DATA_STORE so parallel test runs never share files."""
    with tempfile.TemporaryDirectory() as directory:
        data_root = Path(directory) / "data"
        generated_root = data_root / "mcp-generated"
        generated_root.mkdir(parents=True)
        with override_settings(DATA_STORE=str(data_root), MCP_GENERATED_ROOT=str(generated_root)):
            yield data_root, generated_root


class MCPHousekeepingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="housekeeping-owner", is_superuser=True)
        self.domain = RVDomain.objects.create(name="archive.example", owner=self.user)
        self.service = RVService.objects.create(name="Twitter", domain=self.domain, type=RVService.Type.TWITTER)
        self.item = RVItem.objects.create(
            service=self.service,
            domain=self.domain,
            item_id="item-1",
            date_created="2025-01-01",
            datetime_created="2025-01-01T00:00:00Z",
        )
        self.client_record = MCPClient(name="housekeeping-agent", scopes=["domain:owner"])
        self.token = self.client_record.rotate_token()
        self.client_record.save()
        self.client_record.domains.add(self.domain)

    def past(self):
        return timezone.now() - timedelta(seconds=1)

    def future(self):
        return timezone.now() + timedelta(hours=1)

    def run_export(self):
        job = submit_export(self.client_record, self.domain.id)
        self.assertTrue(run_one_job("export-worker"))
        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        return job

    def export_files(self, generated_root):
        return sorted((generated_root / "exports").rglob("*.ndjson"))

    def archive_base64(self):
        archive = "window.YTD.tweets.part0 = " + json.dumps(
            [{"tweet": {"id": "123", "created_at": "Wed Oct 10 20:19:24 +0000 2018", "full_text": "hello"}}]
        )
        return base64.b64encode(archive.encode()).decode()

    # Export artifacts

    def test_expired_export_artifact_is_removed_from_disk(self):
        with private_storage() as (_data_root, generated_root):
            expired = self.run_export()
            current = self.run_export()
            expired_path = generated_root / expired.artifact_path
            current_path = generated_root / current.artifact_path
            MCPJob.objects.filter(pk=expired.pk).update(artifact_expires_at=self.past())

            counts = purge_expired_mcp_state()

            self.assertEqual(counts["export_artifacts"], 1)
            self.assertFalse(expired_path.exists())
            self.assertTrue(current_path.exists())
            expired.refresh_from_db()
            self.assertEqual(expired.artifact_path, "")
            self.assertIsNone(serialize_job(expired)["artifact"])
            self.assertEqual(expired.result["record_count"], current.result["record_count"])
            response = self.client.get(
                f"/mcp-download/jobs/{expired.id}/", HTTP_AUTHORIZATION=f"Bearer {self.token}"
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(purge_expired_mcp_state()["export_artifacts"], 0)

    @override_settings(MCP_JOB_RETRY_BASE_SECONDS=0)
    def test_retried_export_does_not_leave_its_earlier_file(self):
        real_finish = jobs._finish_success
        calls = []

        def lose_first_lease(job, result):
            calls.append(job.attempt_count)
            if len(calls) == 1:
                raise jobs.JobExecutionError("Job lease was lost before completion.", code="lease_lost")
            return real_finish(job, result)

        with private_storage() as (_data_root, generated_root), patch.object(
            jobs, "_finish_success", side_effect=lose_first_lease
        ):
            job = submit_export(self.client_record, self.domain.id)
            self.assertTrue(run_one_job("export-worker"))
            job.refresh_from_db()
            self.assertEqual(job.status, MCPJob.Status.QUEUED)
            first_path = generated_root / job.artifact_path
            self.assertTrue(first_path.exists())

            self.assertTrue(run_one_job("export-worker"))
            job.refresh_from_db()

            self.assertEqual(calls, [1, 2])
            self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
            self.assertFalse(first_path.exists())
            self.assertEqual(self.export_files(generated_root), [generated_root / job.artifact_path])

    def test_artifact_cleanup_never_leaves_generated_storage_or_follows_symlinks(self):
        with private_storage() as (data_root, generated_root):
            outside = data_root / "outside.ndjson"
            outside.write_text("keep")
            folder = generated_root / "exports" / str(self.domain.id)
            folder.mkdir(parents=True)
            link = folder / "job-link.ndjson"
            link.symlink_to(outside)
            escaping = MCPJob.objects.create(
                client=self.client_record,
                domain=self.domain,
                operation="export_ndjson",
                status=MCPJob.Status.SUCCEEDED,
                artifact_path="../outside.ndjson",
                artifact_expires_at=self.past(),
            )
            symlinked = MCPJob.objects.create(
                client=self.client_record,
                domain=self.domain,
                operation="export_ndjson",
                status=MCPJob.Status.SUCCEEDED,
                artifact_path=str(link.relative_to(generated_root)),
                artifact_expires_at=self.past(),
            )

            purge_expired_mcp_state()

            self.assertEqual(outside.read_text(), "keep")
            self.assertTrue(link.is_symlink())
            escaping.refresh_from_db()
            symlinked.refresh_from_db()
            self.assertEqual((escaping.artifact_path, symlinked.artifact_path), ("", ""))

    def test_failed_artifact_cleanup_is_retried_on_the_next_purge(self):
        with private_storage() as (_data_root, generated_root):
            job = self.run_export()
            path = generated_root / job.artifact_path
            MCPJob.objects.filter(pk=job.pk).update(artifact_expires_at=self.past())

            with patch("pathlib.Path.unlink", side_effect=PermissionError):
                self.assertEqual(purge_expired_mcp_state()["export_artifacts"], 0)
            job.refresh_from_db()
            self.assertTrue(job.artifact_path)
            self.assertTrue(path.exists())

            self.assertEqual(purge_expired_mcp_state()["export_artifacts"], 1)
            self.assertFalse(path.exists())

    # Expiring records

    def test_expired_records_are_removed_without_key_reuse(self):
        for key, expires_at in (("old", self.past()), ("live", self.future())):
            MCPIdempotencyRecord.objects.create(
                client=self.client_record,
                operation="bulk_upsert_items",
                key=key,
                request_hash="0" * 64,
                response={"ok": True},
                expires_at=expires_at,
            )
        unused = preview_delete(self.client_record, self.domain.id, "items", [self.item.id])
        used = preview_delete(self.client_record, self.domain.id, "items", [self.item.id])
        live = preview_delete(self.client_record, self.domain.id, "items", [self.item.id])
        MCPDestructivePreview.objects.filter(pk=unused["id"]).update(expires_at=self.past())
        MCPDestructivePreview.objects.filter(pk=used["id"]).update(expires_at=self.past(), used_at=self.past())
        now = timezone.now()
        for expires_at in (self.past(), self.future()):
            MCPExportSnapshot.objects.create(
                client=self.client_record,
                filters={},
                binding_hash="0" * 64,
                snapshot_at=now,
                expires_at=expires_at,
            )

        counts = purge_expired_mcp_state()

        self.assertEqual(
            (counts["idempotency_records"], counts["destructive_previews"], counts["export_snapshots"]),
            (1, 2, 1),
        )
        self.assertEqual(list(MCPIdempotencyRecord.objects.values_list("key", flat=True)), ["live"])
        self.assertEqual(list(MCPDestructivePreview.objects.values_list("id", flat=True)), [live["id"]])
        self.assertEqual(MCPExportSnapshot.objects.get().expires_at > now, True)

    # Twitter archive payloads

    def test_succeeded_archive_job_releases_its_payload(self):
        job = submit_twitter_archive(self.client_record, self.domain.id, self.service.id, self.archive_base64())
        self.assertIn("archive_base64", job.payload)

        self.assertTrue(run_one_job("archive-worker"))

        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(job.payload, {"service_id": self.service.id})
        self.assertEqual(job.result["processed_count"], 1)
        self.assertTrue(job.result["ok"])
        serialized = serialize_job(job)
        self.assertEqual(serialized["status"], "succeeded")
        self.assertEqual(serialized["result"], job.result)

    @override_settings(MCP_JOB_RETRY_BASE_SECONDS=0)
    def test_archive_payload_is_kept_while_retryable_and_released_on_terminal_failure(self):
        job = submit_twitter_archive(self.client_record, self.domain.id, self.service.id, self.archive_base64())
        MCPJob.objects.filter(pk=job.pk).update(max_attempts=2)
        seen = []

        def unavailable(_service, archive, report=None):
            seen.append(archive)
            raise MCPServiceError("temporary", "Try again.", retryable=True)

        with patch("rvmcp.archive_import.import_twitter_archive", side_effect=unavailable):
            self.assertTrue(run_one_job("archive-worker"))
            job.refresh_from_db()
            self.assertEqual(job.status, MCPJob.Status.QUEUED)
            self.assertIn("archive_base64", job.payload)

            self.assertTrue(run_one_job("archive-worker"))

        job.refresh_from_db()
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(job.status, MCPJob.Status.FAILED)
        self.assertNotIn("archive_base64", job.payload)
        self.assertEqual(job.result["error"]["code"], "temporary")
        self.assertEqual(serialize_job(job)["result"]["error"]["code"], "temporary")

    def test_lease_recovery_keeps_retryable_payload_and_releases_exhausted_payload(self):
        payload = {"service_id": self.service.id, "archive_base64": self.archive_base64()}
        common = {
            "client": self.client_record,
            "domain": self.domain,
            "operation": "twitter_archive_import",
            "status": MCPJob.Status.RUNNING,
            "max_attempts": 2,
            "leased_until": self.past(),
            "lease_owner": "dead-worker",
            "payload": payload,
        }
        retryable = MCPJob.objects.create(**common, attempt_count=1, lease_token="token-1")
        exhausted = MCPJob.objects.create(**common, attempt_count=2, lease_token="token-2")

        self.assertEqual(recover_expired_jobs(), (1, 1))

        retryable.refresh_from_db()
        exhausted.refresh_from_db()
        self.assertEqual(retryable.status, MCPJob.Status.QUEUED)
        self.assertEqual(retryable.payload, payload)
        self.assertEqual(exhausted.status, MCPJob.Status.FAILED)
        self.assertEqual(exhausted.payload, {"service_id": self.service.id})
        self.assertEqual(exhausted.result["error"]["code"], "lease_expired")

        self.assertTrue(run_one_job("archive-worker"))
        retryable.refresh_from_db()
        self.assertEqual(retryable.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(retryable.payload, {"service_id": self.service.id})

    def test_purge_releases_payloads_of_jobs_finished_before_the_change(self):
        payload = {"service_id": self.service.id, "archive_base64": self.archive_base64()}
        finished = MCPJob.objects.create(
            client=self.client_record,
            domain=self.domain,
            operation="twitter_archive_import",
            status=MCPJob.Status.SUCCEEDED,
            payload=payload,
            result={"ok": True, "processed_count": 1},
        )
        queued = MCPJob.objects.create(
            client=self.client_record,
            domain=self.domain,
            operation="twitter_archive_import",
            payload=payload,
        )

        self.assertEqual(purge_expired_mcp_state()["job_payloads"], 1)

        finished.refresh_from_db()
        queued.refresh_from_db()
        self.assertEqual(finished.payload, {"service_id": self.service.id})
        self.assertEqual(finished.result, {"ok": True, "processed_count": 1})
        self.assertEqual(queued.payload, payload)

    def test_archive_job_without_its_payload_fails_with_a_clear_error(self):
        job = MCPJob.objects.create(
            client=self.client_record,
            domain=self.domain,
            operation="twitter_archive_import",
            payload={"service_id": self.service.id},
        )

        self.assertTrue(run_one_job("archive-worker"))

        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.FAILED)
        self.assertEqual(job.result["error"]["code"], "archive_unavailable")

    # Scheduling

    def test_worker_and_purge_command_remove_expired_state(self):
        def expired_record(key):
            return MCPIdempotencyRecord.objects.create(
                client=self.client_record,
                operation="bulk_upsert_items",
                key=key,
                request_hash="0" * 64,
                expires_at=self.past(),
            )

        expired_record("worker")
        call_command("run_mcp_jobs", once=True, worker_id="housekeeping-test", stdout=io.StringIO())
        self.assertFalse(MCPIdempotencyRecord.objects.exists())

        expired_record("command")
        output = io.StringIO()
        call_command("purge_mcp_state", stdout=output)
        self.assertFalse(MCPIdempotencyRecord.objects.exists())
        self.assertIn("idempotency_records=1", output.getvalue())
