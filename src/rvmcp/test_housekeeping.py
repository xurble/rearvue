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


class MCPHousekeepingRobustnessTests(TestCase):
    """Failure isolation, stale export attempts and orphaned files."""

    setUp = MCPHousekeepingTests.setUp
    past = MCPHousekeepingTests.past
    run_export = MCPHousekeepingTests.run_export
    export_files = MCPHousekeepingTests.export_files

    def test_worker_still_runs_jobs_when_the_cleanup_fails(self):
        from django.db import OperationalError

        with private_storage(), patch(
            "rvmcp.housekeeping.release_finished_payloads", side_effect=OperationalError("database is locked"),
        ), self.assertLogs("rvmcp.housekeeping", level="ERROR"):
            job = submit_export(self.client_record, self.domain.id)
            call_command("run_mcp_jobs", once=True, stdout=io.StringIO())
            job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)

    def test_one_failed_step_does_not_skip_the_others(self):
        MCPIdempotencyRecord.objects.create(
            client=self.client_record, operation="bulk_upsert_items", key="old",
            request_hash="0" * 64, response={"ok": True}, expires_at=self.past(),
        )
        with patch("rvmcp.housekeeping.purge_expired_media_uploads", side_effect=RuntimeError("boom")), \
                self.assertLogs("rvmcp.housekeeping", level="ERROR"):
            counts = purge_expired_mcp_state()
        self.assertIsNone(counts["media_uploads"])
        self.assertEqual(counts["idempotency_records"], 1)

    def test_a_stale_export_attempt_removes_its_file_instead_of_recording_it(self):
        from .exports import build_export_artifact

        with private_storage() as (_data_root, generated_root):
            job = submit_export(self.client_record, self.domain.id)
            stale = MCPJob.objects.get(pk=job.pk)
            stale.status = MCPJob.Status.RUNNING
            stale.lease_token = "stale"
            MCPJob.objects.filter(pk=job.pk).update(status=MCPJob.Status.RUNNING, lease_token="current")
            with self.assertRaises(MCPServiceError) as raised:
                build_export_artifact(stale, lambda **_progress: None)
            self.assertEqual(raised.exception.code, "lease_lost")
            self.assertEqual(self.export_files(generated_root), [])
            job.refresh_from_db()
            self.assertEqual(job.artifact_path, "")

    def test_unreferenced_old_export_files_are_removed(self):
        import os

        with private_storage() as (data_root, generated_root):
            kept = self.run_export()
            folder = generated_root / "exports" / str(self.domain.id)
            orphan = folder / "job-999-abc.ndjson"
            temporary = folder / ".export-abc123"
            recent = folder / "job-998-def.ndjson"
            unrelated = folder / "notes.txt"
            outside = data_root / "outside.ndjson"
            for path in (orphan, temporary, recent, unrelated, outside):
                path.write_text("x")
            link = folder / "job-997-link.ndjson"
            link.symlink_to(outside)
            old = timezone.now().timestamp() - 2 * 24 * 60 * 60
            for path in (orphan, temporary, unrelated, generated_root / kept.artifact_path):
                os.utime(path, (old, old))
            os.utime(link, (old, old), follow_symlinks=False)

            counts = purge_expired_mcp_state()

            self.assertEqual(counts["orphaned_export_files"], 2)
            self.assertFalse(orphan.exists() or temporary.exists())
            for path in (recent, unrelated, outside, generated_root / kept.artifact_path):
                self.assertTrue(path.exists(), path)
            self.assertTrue(link.is_symlink())

    def test_absolute_artifact_path_outside_generated_storage_is_never_deleted(self):
        with private_storage() as (data_root, _generated_root):
            outside = data_root / "outside.ndjson"
            outside.write_text("keep")
            job = self.run_export()
            MCPJob.objects.filter(pk=job.pk).update(artifact_path=str(outside), artifact_expires_at=self.past())
            with self.assertLogs("rvmcp.housekeeping", level="WARNING"):
                purge_expired_mcp_state()
            self.assertEqual(outside.read_text(), "keep")
            job.refresh_from_db()
            self.assertEqual(job.artifact_path, "")

    def test_confirming_a_purged_preview_returns_not_found(self):
        from .destruction import confirm_delete

        preview = preview_delete(self.client_record, self.domain.id, "items", [self.item.id])
        MCPDestructivePreview.objects.filter(pk=preview["id"]).update(expires_at=self.past())
        purge_expired_mcp_state()
        with self.assertRaises(MCPServiceError) as raised:
            confirm_delete(self.client_record, preview["id"], preview["confirmation_token"])
        self.assertEqual(raised.exception.code, "not_found")
        self.assertTrue(RVItem.objects.filter(pk=self.item.pk).exists())

    def test_worker_scans_for_older_payloads_only_on_its_first_cleanup(self):
        with patch("rvmcp.management.commands.run_mcp_jobs.purge_expired_mcp_state") as purge, \
                patch("rvmcp.management.commands.run_mcp_jobs.time.monotonic", side_effect=[0, 61, 200]), \
                patch("rvmcp.management.commands.run_mcp_jobs.run_one_job", side_effect=[True, True, False]):
            call_command("run_mcp_jobs", max_jobs=2, stdout=io.StringIO())
        self.assertEqual([call.kwargs["finished_payloads"] for call in purge.call_args_list], [True, False])

    def test_a_stale_attempt_stopped_by_its_own_heartbeat_removes_its_file(self):
        from .jobs import claim_next_job, execute_claimed_job

        with private_storage() as (_data_root, generated_root):
            job = submit_export(self.client_record, self.domain.id)
            claimed = claim_next_job("stale-worker")
            MCPJob.objects.filter(pk=job.pk).update(lease_token="taken-over")
            execute_claimed_job(claimed)
            self.assertEqual(list((generated_root / "exports").rglob("*")), [generated_root / "exports" / str(self.domain.id)])
            job.refresh_from_db()
            self.assertEqual((job.status, job.lease_token, job.artifact_path, job.failures), (
                MCPJob.Status.RUNNING, "taken-over", "", [],
            ))

    def test_a_paused_attempt_cannot_clear_the_artifact_a_later_attempt_recorded(self):
        from .exports import build_export_artifact

        with private_storage() as (_data_root, generated_root):
            live = self.run_export()
            live_file = generated_root / live.artifact_path
            paused = MCPJob.objects.get(pk=live.pk)
            paused.status = MCPJob.Status.RUNNING
            paused.lease_token = "paused"
            with self.assertRaises(MCPServiceError) as raised:
                build_export_artifact(paused, lambda **_progress: None)
            self.assertEqual(raised.exception.code, "lease_lost")
            live.refresh_from_db()
            self.assertEqual(generated_root / live.artifact_path, live_file)
            self.assertTrue(live_file.exists())
            self.assertEqual(self.export_files(generated_root), [live_file])

    def test_the_finished_payload_scan_repeats_until_it_succeeds(self):
        results = [{"job_payloads": None}, {"job_payloads": 0}, {}]
        with patch("rvmcp.management.commands.run_mcp_jobs.purge_expired_mcp_state", side_effect=results) as purge, \
                patch("rvmcp.management.commands.run_mcp_jobs.time.monotonic", side_effect=[0, 61, 122]), \
                patch("rvmcp.management.commands.run_mcp_jobs.run_one_job", side_effect=[True, True, True]):
            call_command("run_mcp_jobs", max_jobs=3, stdout=io.StringIO())
        self.assertEqual([call.kwargs["finished_payloads"] for call in purge.call_args_list], [True, True, False])

    def test_the_sweep_spares_files_of_jobs_that_may_still_run(self):
        import os

        with private_storage() as (_data_root, generated_root):
            finished = self.run_export()
            queued = submit_export(self.client_record, self.domain.id)
            folder = generated_root / "exports" / str(self.domain.id)
            in_progress = folder / f".export-{queued.id}-abc"
            renamed = folder / f"job-{queued.id}-def.ndjson"
            leftover = folder / f".export-{finished.id}-ghi"
            old = timezone.now().timestamp() - 2 * 24 * 60 * 60
            for path in (in_progress, renamed, leftover):
                path.write_text("x")
                os.utime(path, (old, old))
            purge_expired_mcp_state()
            self.assertTrue(in_progress.exists() and renamed.exists())
            self.assertFalse(leftover.exists())

    @override_settings(MCP_ARTIFACT_TTL_SECONDS=60)
    def test_a_short_artifact_lifetime_still_leaves_recent_files_alone(self):
        import os

        with private_storage() as (_data_root, generated_root):
            folder = generated_root / "exports" / str(self.domain.id)
            folder.mkdir(parents=True)
            hour_old = folder / ".export-12345-abc"
            hour_old.write_text("x")
            stamp = timezone.now().timestamp() - 60 * 60
            os.utime(hour_old, (stamp, stamp))
            self.assertEqual(purge_expired_mcp_state()["orphaned_export_files"], 0)
            self.assertTrue(hour_old.exists())


    def test_a_retry_carries_on_when_the_cleanup_already_removed_its_expired_artifact(self):
        from .exports import build_export_artifact

        with private_storage() as (_data_root, generated_root):
            earlier = self.run_export()
            retry = MCPJob.objects.get(pk=earlier.pk)
            MCPJob.objects.filter(pk=earlier.pk).update(
                status=MCPJob.Status.RUNNING, lease_token="held", artifact_path="", artifact_expires_at=None,
            )
            (generated_root / retry.artifact_path).unlink()
            retry.status = MCPJob.Status.RUNNING
            retry.lease_token = "held"
            result = build_export_artifact(retry, lambda **_progress: None)
            earlier.refresh_from_db()
            self.assertEqual(result["sha256"], earlier.artifact_sha256)
            self.assertTrue((generated_root / earlier.artifact_path).exists())

    def test_an_interrupt_after_recording_keeps_the_recorded_file(self):
        from . import exports

        real_record = exports._record_artifact

        def record_then_interrupt(*args, **kwargs):
            real_record(*args, **kwargs)
            raise KeyboardInterrupt

        with private_storage() as (_data_root, generated_root):
            job = submit_export(self.client_record, self.domain.id)
            MCPJob.objects.filter(pk=job.pk).update(status=MCPJob.Status.RUNNING, lease_token="held")
            job.refresh_from_db()
            with patch.object(exports, "_record_artifact", side_effect=record_then_interrupt), \
                    self.assertRaises(KeyboardInterrupt):
                exports.build_export_artifact(job, lambda **_progress: None)
            job.refresh_from_db()
            self.assertTrue((generated_root / job.artifact_path).exists())
