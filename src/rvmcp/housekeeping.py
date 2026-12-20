"""Removal of expired MCP state: export files, records, and finished job payloads."""

import logging
import re
import stat

from django.conf import settings
from django.utils import timezone

from .capabilities import _generated_root, delete_controlled_artifact
from .facebook_import import purge_archive_uploads
from .jobs import release_finished_payloads
from .media_import import purge_expired_media_uploads
from .models import MCPDestructivePreview, MCPExportSnapshot, MCPIdempotencyRecord, MCPJob
from .services import MCPServiceError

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
        .order_by()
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
        removed += MCPJob.objects.filter(pk=job_id, artifact_path=artifact_path).update(
            artifact_path="", artifact_expires_at=None,
        )
    return removed


EXPORT_FILE_PREFIXES = (".export-", "job-")
EXPORT_FILE_JOB = re.compile(r"^(?:\.export-|job-)(\d+)-")
# Files of a job that may still be running are never swept, and others only after at least
# this long, so a slow export is never removed mid-write even with a short artifact lifetime.
ORPHAN_MINIMUM_AGE_SECONDS = 6 * 60 * 60


def purge_orphaned_export_files(now=None):
    """Delete export files no job refers to once they are older than the artifact lifetime.

    These are left by an export worker that was killed mid-write, or by attempts made
    before retries cleaned up after themselves. Only regular files directly inside
    ``exports/<domain>/`` with an export file name are considered; symlinks are skipped.
    """
    try:
        root, _data_root = _generated_root()
    except MCPServiceError:
        return 0
    exports = root / "exports"
    if exports.is_symlink() or not exports.is_dir():
        return 0
    cutoff = (now or timezone.now()).timestamp() - max(settings.MCP_ARTIFACT_TTL_SECONDS, ORPHAN_MINIMUM_AGE_SECONDS)
    referenced = set(MCPJob.objects.exclude(artifact_path="").order_by().values_list("artifact_path", flat=True))
    active = {
        str(job_id)
        for job_id in MCPJob.objects.filter(status__in=(MCPJob.Status.QUEUED, MCPJob.Status.RUNNING))
        .order_by()
        .values_list("id", flat=True)
    }
    removed = 0
    for folder in exports.iterdir():
        if folder.is_symlink() or not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if not entry.name.startswith(EXPORT_FILE_PREFIXES) or str(entry.relative_to(root)) in referenced:
                continue
            owner = EXPORT_FILE_JOB.match(entry.name)
            if owner and owner.group(1) in active:
                continue
            try:
                info = entry.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
    return removed


def purge_expired_mcp_state(now=None, *, finished_payloads=True):
    """Remove MCP state that has passed its lifetime. Safe to run concurrently and repeatedly.

    Each step runs on its own: one that fails (for example on a locked SQLite database) is
    logged and reported as ``None``, and the others still run. Jobs now drop their
    transient payload when they finish, so the scan for older finished jobs
    (``finished_payloads``) is needed only occasionally.
    """
    now = now or timezone.now()
    steps = {
        "export_artifacts": lambda: purge_expired_export_artifacts(now),
        "orphaned_export_files": lambda: purge_orphaned_export_files(now),
        "export_snapshots": lambda: _deleted_count(MCPExportSnapshot.objects.filter(expires_at__lte=now)),
        "idempotency_records": lambda: _deleted_count(MCPIdempotencyRecord.objects.filter(expires_at__lte=now)),
        "destructive_previews": lambda: _deleted_count(MCPDestructivePreview.objects.filter(expires_at__lte=now)),
        "media_uploads": purge_expired_media_uploads,
        "archive_media_uploads": lambda: purge_archive_uploads(now),
    }
    if finished_payloads:
        steps["job_payloads"] = release_finished_payloads
    counts = {}
    for name, step in steps.items():
        try:
            counts[name] = step()
        except Exception:
            logger.exception("MCP cleanup step failed", extra={"step": name})
            counts[name] = None
    return counts
