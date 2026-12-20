import hashlib
import io
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from PIL import Image

from rvsite.models import RVItem

from .capabilities import (
    _delete_controlled_path,
    _inspect_media,
    controlled_generated_media_path,
    controlled_media_path,
    decode_media_base64,
    lock_media_item,
    maximum_inline_media_bytes,
    media_write_transaction,
    serialize_media,
    store_media,
)
from .models import MCPAuditRecord, MCPClient, MCPMediaUpload
from .services import (
    MCPServiceError,
    _audit_error,
    audit,
    idempotent_result,
    require_domain,
    require_scope,
    serialize_item,
)

MAXIMUM_MEDIA_MANIFEST_RECORDS = 100

# Commit errors determined by the uploaded bytes, which release the upload's quota slot.
# _inspect_media rejects the signature, the image dimensions, or corrupt image content.
INSPECTION_CONTENT_ERRORS = frozenset({"unsupported_media", "limit_exceeded", "invalid_media"})
# _media_poster (through store_media) cannot decode an image or a video frame.
POSTER_CONTENT_ERRORS = frozenset({"invalid_media"})


def maximum_media_chunk_bytes():
    return min(1024 * 1024, maximum_inline_media_bytes())


def _lock_client(client):
    current = MCPClient.objects.select_for_update().filter(pk=client.pk).first()
    if current is None or not current.is_active:
        raise MCPServiceError("unauthenticated", "Bearer authentication is required.")
    require_scope(current, "domain:owner")
    return current


def _upload_for_client(client, upload_id):
    try:
        upload_id = uuid.UUID(upload_id)
    except (TypeError, ValueError, AttributeError) as exc:
        raise MCPServiceError("validation_error", "Invalid upload identifier.", path="upload_id") from exc
    upload = (
        MCPMediaUpload.objects.select_for_update()
        .filter(pk=upload_id, client=client, domain_id__in=client.domains.values("pk"))
        .first()
    )
    if upload is None:
        raise MCPServiceError("not_found", "Media upload not found.", path="upload_id")
    if upload.expires_at <= timezone.now():
        raise MCPServiceError("upload_expired", "The media upload expired. Begin a new upload.")
    if not client.domains.filter(pk=upload.item.domain_id).exists() or upload.item.domain_id != upload.domain_id:
        raise MCPServiceError("not_found", "Media upload not found.", path="upload_id")
    return upload


def purge_expired_media_uploads():
    _total, per_model = MCPMediaUpload.objects.filter(expires_at__lte=timezone.now()).delete()
    return per_model.get(MCPMediaUpload._meta.label, 0)


def _upload_result(upload):
    return {
        "ok": True,
        "upload_id": str(upload.pk),
        "received_bytes": upload.received,
        "chunk_bytes": upload.chunk_size,
        "expires_at": upload.expires_at.isoformat(),
        "media": upload.response,
    }


def _has_durable_files(media):
    try:
        _validate_durable_media(media)
    except MCPServiceError:
        return False
    return True


def _match_target(item, media_id, revision, attachment_key, sha256):
    """Return ``(media, done)`` for an upload target, or raise if it can never commit.

    ``done`` means the declared bytes are already stored with a usable original and
    poster. Matching content with missing files is repaired by uploading again.
    """
    media = item.rvmedia_set.select_for_update()
    if media_id is None:
        existing = media.filter(mcp_attachment_key=attachment_key).first()
        if existing and existing.mcp_content_sha256 != sha256:
            raise MCPServiceError("identity_conflict", "This attachment key already identifies different media content.")
        return existing, bool(existing) and _has_durable_files(existing)
    existing = media.filter(pk=media_id).first()
    if existing is None:
        raise MCPServiceError("not_found", "Media not found on this item.", path="media_id")
    if existing.revision == revision + 1 and existing.mcp_content_sha256 == sha256:
        if _has_durable_files(existing):
            return existing, True
        raise MCPServiceError(
            "media_incomplete",
            "This replacement was stored, but its files are missing. Begin again with the current revision to repair it.",
            details={"media_id": existing.id, "current_revision": existing.revision},
        )
    if existing.revision != revision:
        raise MCPServiceError(
            "revision_conflict", "The media changed after the supplied revision.",
            details={"current_revision": existing.revision},
        )
    return existing, False


def _release_uncommittable_uploads(client):
    """Delete this client's active uploads whose declared target can never commit.

    A client that lost an upload ID after the target media changed would otherwise keep a
    quota slot until expiry. Runs in its own transaction, so the release survives a begin
    that then fails for the same reason.
    """
    with transaction.atomic():
        client = _lock_client(client)
        for upload in MCPMediaUpload.objects.filter(client=client, response__isnull=True).order_by("pk"):
            item = RVItem.objects.select_for_update().filter(pk=upload.item_id).first()
            if item is None:
                continue
            try:
                _match_target(
                    item, upload.target_media_id, upload.expected_revision,
                    upload.attachment_key or None, upload.sha256,
                )
            except MCPServiceError as error:
                if not error.retryable:
                    upload.delete()


def begin_media_upload(client, item_id, size, sha256, *, attachment_key=None, media_id=None, expected_revision=None):
    _release_uncommittable_uploads(client)
    return _begin_media_upload(
        client, item_id, size, sha256,
        attachment_key=attachment_key, media_id=media_id, expected_revision=expected_revision,
    )


@transaction.atomic
def _begin_media_upload(client, item_id, size, sha256, *, attachment_key=None, media_id=None, expected_revision=None):
    chunk_size = maximum_media_chunk_bytes()
    if size < 1 or size > settings.MCP_MAX_MEDIA_BYTES or chunk_size < 1:
        raise MCPServiceError("limit_exceeded", "The declared upload size is outside the supported range.", path="size")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise MCPServiceError("validation_error", "sha256 must be 64 lowercase hexadecimal digits.", path="sha256")
    if media_id is None:
        if expected_revision is not None or not attachment_key or len(attachment_key) > 128:
            raise MCPServiceError("validation_error", "Supply an attachment key of 1–128 characters for new media.")
    elif attachment_key is not None or expected_revision is None or expected_revision < 1:
        raise MCPServiceError("validation_error", "Supply a media ID and its expected revision for a replacement.")

    client = _lock_client(client)
    item = lock_media_item(client, item_id)
    now = timezone.now()
    uploads = MCPMediaUpload.objects.filter(client=client)
    uploads.filter(expires_at__lte=now).delete()
    existing, done = _match_target(item, media_id, expected_revision, attachment_key, sha256)
    if done:
        return {
            "ok": True, "upload_id": None, "received_bytes": size,
            "chunk_bytes": min(size, chunk_size), "expires_at": None,
            "media": serialize_media(existing),
        }

    active_uploads = uploads.filter(response__isnull=True)
    upload = active_uploads.filter(
        item=item, domain_id=item.domain_id, size=size, sha256=sha256,
        target_media_id=media_id, expected_revision=expected_revision, attachment_key=attachment_key or "",
    ).first()
    if upload:
        return _upload_result(upload)

    if active_uploads.count() >= settings.MCP_MAX_ACTIVE_MEDIA_UPLOADS:
        raise MCPServiceError("limit_exceeded", "This client has too many active uploads.", retryable=True)
    upload = uploads.create(
        client=client, item=item, domain_id=item.domain_id, target_media_id=media_id, expected_revision=expected_revision,
        attachment_key=attachment_key or "", size=size, sha256=sha256,
        chunk_size=min(size, chunk_size),
        expires_at=now + timedelta(seconds=settings.MCP_MEDIA_UPLOAD_TTL_SECONDS),
    )
    audit(client, "begin_media_upload", MCPAuditRecord.Outcome.SUCCESS, domain=item.domain, ids=[item.id])
    return _upload_result(upload)


@transaction.atomic
def append_media_upload(client, upload_id, offset, content_base64):
    client = _lock_client(client)
    upload = _upload_for_client(client, upload_id)
    if upload.response is not None:
        return _upload_result(upload)
    content = decode_media_base64(content_base64, min(upload.chunk_size, maximum_media_chunk_bytes()))
    if offset < 0 or offset >= upload.size or offset % upload.chunk_size:
        raise MCPServiceError("validation_error", "offset must identify a negotiated chunk boundary.", path="offset")
    if len(content) != min(upload.chunk_size, upload.size - offset):
        raise MCPServiceError("validation_error", "Chunk length must match the negotiated length.", path="content_base64")
    if offset < upload.received:
        chunk = upload.chunks.get(offset=offset)
        if chunk.data != content:
            raise MCPServiceError("idempotency_conflict", "This offset already contains different bytes.", path="offset")
        return _upload_result(upload)
    if offset != upload.received:
        raise MCPServiceError(
            "upload_offset_conflict", "Append at the next unreceived offset.",
            details={"received_bytes": upload.received}, retryable=True,
        )

    upload.chunks.create(offset=offset, data=content)
    upload.received += len(content)
    upload.save(update_fields=["received"])
    return _upload_result(upload)


def _reject_media_upload(upload, item, error):
    upload.delete()
    _audit_error(upload.client, "commit_media_upload", error, domain=item.domain)
    return error.as_result()


def commit_media_upload(client, upload_id):
    with media_write_transaction() as paths:
        client = _lock_client(client)
        upload = _upload_for_client(client, upload_id)
        if upload.response is not None:
            return _upload_result(upload)
        item = lock_media_item(client, upload.item_id)
        if upload.size > settings.MCP_MAX_MEDIA_BYTES:
            raise MCPServiceError("limit_exceeded", "The upload exceeds the current configured media limit.")
        try:
            media, done = _match_target(
                item, upload.target_media_id, upload.expected_revision, upload.attachment_key, upload.sha256
            )
        except MCPServiceError as error:
            if error.retryable:
                raise
            return _reject_media_upload(upload, item, error)
        if upload.received != upload.size:
            raise MCPServiceError(
                "upload_incomplete", "The upload still needs additional chunks.",
                details={"received_bytes": upload.received}, retryable=True,
            )

        buffer = io.BytesIO()
        for chunk in upload.chunks.order_by("offset").values_list("data", flat=True).iterator(chunk_size=1):
            buffer.write(chunk)
        content = buffer.getvalue()
        if len(content) != upload.size or hashlib.sha256(content).hexdigest() != upload.sha256:
            error = MCPServiceError("checksum_mismatch", "Uploaded bytes did not match the declaration. Begin a new upload.")
            return _reject_media_upload(upload, item, error)

        if not done:
            # Only errors determined by the uploaded bytes release the upload: committing the
            # same bytes can never succeed. Any other error, such as a refused storage root,
            # rolls back and removes written files but keeps the upload for a retry.
            try:
                kind = _inspect_media(content)
            except MCPServiceError as error:
                if error.code not in INSPECTION_CONTENT_ERRORS:
                    raise
                return _reject_media_upload(upload, item, error)
            try:
                with transaction.atomic():
                    if media is None:
                        media = item.rvmedia_set.create(mcp_attachment_key=upload.attachment_key)
                    store_media(media, content, kind, paths, sha256=upload.sha256)
            except MCPServiceError as error:
                if error.code not in POSTER_CONTENT_ERRORS:
                    raise
                for path in paths:
                    _delete_controlled_path(path)
                paths.clear()
                return _reject_media_upload(upload, item, error)
        upload.response = serialize_media(media)
        upload.save(update_fields=["response"])
        upload.chunks.all().delete()
        audit(client, "commit_media_upload", MCPAuditRecord.Outcome.SUCCESS, domain=item.domain, ids=[media.id])
        return _upload_result(upload)


def _validate_durable_media(media):
    if media.media_type not in {1, 2, 3}:
        # A provider pass may still be staging this record; it can complete it, or MCP can
        # replace it, so a later finalize with the current manifest can succeed.
        raise MCPServiceError(
            "media_incomplete", "The media manifest includes an unsupported or empty record.",
            retryable=True, details={"media_id": media.id},
        )
    try:
        if media.mcp_content_sha256:
            original = controlled_generated_media_path(media, media.original_media)
            primary = controlled_generated_media_path(media, media.primary_media)
            poster = controlled_generated_media_path(media, media.thumbnail)
            if original != primary or not 0 < original.stat().st_size <= settings.MCP_MAX_MEDIA_BYTES:
                raise ValueError("invalid original")
            with original.open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != media.mcp_content_sha256:
                    raise ValueError("original checksum mismatch")
        else:
            original, primary, poster = (
                controlled_media_path(media, stored_path=getattr(media, field))
                for field in ("original_media", "primary_media", "thumbnail")
            )
        if not all(path.stat().st_size for path in (original, primary, poster)):
            raise ValueError("empty file")
        with Image.open(poster) as image:
            image.verify()
    except (MCPServiceError, OSError, Image.DecompressionBombError, ValueError) as exc:
        raise MCPServiceError(
            "media_incomplete", "The media original, playback file, or poster is missing or invalid.",
            retryable=True, details={"media_id": media.id},
        ) from exc


def finalize_item_media(client, item_id, expected_revision, media, idempotency_key):
    if not 1 <= len(media) <= MAXIMUM_MEDIA_MANIFEST_RECORDS:
        raise MCPServiceError("validation_error", "Supply a nonempty bounded media manifest.", path="media")
    manifest = {record["id"]: record["revision"] for record in media}
    if len(manifest) != len(media):
        raise MCPServiceError("validation_error", "The media manifest contains duplicate IDs.", path="media")

    with transaction.atomic():
        client = _lock_client(client)
        item = lock_media_item(client, item_id)
        require_domain(client, item.domain_id)

        def complete():
            if item.revision != expected_revision:
                raise MCPServiceError(
                    "revision_conflict", "The item changed after the supplied revision.",
                    details={"current_revision": item.revision},
                )
            rows = list(item.rvmedia_set.select_for_update().order_by("id")[:len(manifest) + 1])
            if {row.id: row.revision for row in rows} != manifest:
                raise MCPServiceError("revision_conflict", "The media manifest must match every current media revision.")
            for row in rows:
                _validate_durable_media(row)
            if not item.mcp_media_completed or item.mirror_state != 2:
                item.mcp_media_completed = True
                item.mirror_state = 2
                item.save(update_fields=["mcp_media_completed", "mirror_state"])
                audit(client, "finalize_item_media", MCPAuditRecord.Outcome.SUCCESS, domain=item.domain, ids=[item.id])
            return {"ok": True, "item": serialize_item(item, client, include_media=True)}

        return idempotent_result(
            client, "finalize_item_media", idempotency_key,
            {"item_id": item_id, "expected_revision": expected_revision, "media": sorted(manifest.items())},
            complete,
        )


def run_media_mutation(client, operation, callback):
    try:
        return callback(client)
    except MCPServiceError as error:
        _audit_error(client, operation, error)
        raise
