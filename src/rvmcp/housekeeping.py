"""Removal of expired MCP state: export files, records, and finished job payloads."""

import logging

from django.utils import timezone

from .capabilities import delete_controlled_artifact
from .jobs import release_finished_payloads
from .media_import import purge_expired_media_uploads
from .models import MCPDestructivePreview, MCPExportSnapshot, MCPIdempotencyRecord, MCPJob

logger = logging.getLogger(__name__)


def _deleted_count(queryset):
    _total, per_model = queryset.delete()
    return per_model.get(queryset.model._meta.label, 0)


def purge_expired_export_artifacts(now=None):
    """Delete export files after ``artifact_expires_at`` and drop the job's reference."""
    now = now or timezone.now()
    removed = 0
    expired = list(
        MCPJob.objects.filter(artifact_expires_at__lte=now)
        .exclude(artifact_path="")
        .values_list("id", "artifact_path")
    )
    for job_id, artifact_path in expired:
        error = delete_controlled_artifact(artifact_path)
        if error:
            logger.warning("MCP export artifact cleanup failed", extra={"job_id": job_id, "code": error})
            if error == "cleanup_failed":
                # Possibly transient: keep the reference and try again next run.
                continue
        # An unsafe path is never followed; dropping the reference stops retrying it.
        removed += MCPJob.objects.filter(pk=job_id, artifact_path=artifact_path).update(artifact_path="")
    return removed


def purge_expired_mcp_state(now=None):
    """Remove MCP state that has passed its lifetime. Safe to run concurrently and repeatedly."""
    now = now or timezone.now()
    return {
        "export_artifacts": purge_expired_export_artifacts(now),
        "export_snapshots": _deleted_count(MCPExportSnapshot.objects.filter(expires_at__lte=now)),
        "idempotency_records": _deleted_count(MCPIdempotencyRecord.objects.filter(expires_at__lte=now)),
        "destructive_previews": _deleted_count(MCPDestructivePreview.objects.filter(expires_at__lte=now)),
        "media_uploads": purge_expired_media_uploads(),
        "job_payloads": release_finished_payloads(),
    }
