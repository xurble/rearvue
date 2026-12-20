from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial

import flickrapi
import requests
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError, transaction
from django.db.models.signals import post_save
from PIL import Image

from rvsite.models import RVMedia

logger = logging.getLogger(__name__)

OPERATIONAL_EXCEPTIONS = (
    DatabaseError,
    ObjectDoesNotExist,
    flickrapi.exceptions.FlickrError,
    flickrapi.exceptions.CancelUpload,
    flickrapi.exceptions.LockingError,
    Image.DecompressionBombError,
    requests.RequestException,
    OSError,
    LookupError,
    TypeError,
    ValueError,
    RuntimeError,
)


def _provider_may_write(item, *, protect_imported_media, allow_completed) -> bool:
    if item.mcp_media_completed and not allow_completed:
        return False
    return not (protect_imported_media and item.rvmedia_set.exclude(mcp_content_sha256="").exists())


def _lock_item(model, item_id):
    return model.objects.select_for_update().filter(pk=item_id).first()


@contextmanager
def locked_provider_item(candidate, *, protect_imported_media=False, allow_completed=False):
    """Lock an item for a short, database-only provider update.

    Recheck under the same item lock as MCP media writes and completion: a provider may
    have selected this item before an MCP import committed. Never perform network I/O in
    this block. It holds the item row lock on MySQL and the database write lock on SQLite.
    Passes that fetch from a provider use ``claim_provider_item`` or ``provider_media_pass``.
    """
    with transaction.atomic():
        item = _lock_item(type(candidate), candidate.pk)
        if item and not _provider_may_write(
            item, protect_imported_media=protect_imported_media, allow_completed=allow_completed
        ):
            item = None
        yield item


class ProviderClaim:
    """Item state a provider pass observed under a short lock, before its network I/O.

    MCP media writes and finalization lock the same item row. Instead of holding that lock
    while the provider downloads, the pass records what it saw and ``publish_provider_item``
    re-checks it under a second short lock. If MCP (or another pass) changed the item in
    between, the provider's result is discarded.
    """

    def __init__(self, item, *, protect_imported_media, allow_completed, track_revision):
        self.item = item
        self.model = type(item)
        self.item_id = item.pk
        self.revision = item.revision
        self.mirror_state = item.mirror_state
        self.media = tuple(item.rvmedia_set.order_by("id").values_list("id", "revision"))
        self.protect_imported_media = protect_imported_media
        self.allow_completed = allow_completed
        self.track_revision = track_revision
        # Media rows this pass created, keyed by primary key, tracked by _track_staged_media.
        self.staged = {}

    @property
    def media_ids(self) -> list[int]:
        return [media_id for media_id, _revision in self.media]

    def holds(self, item) -> bool:
        if self.track_revision and item.revision != self.revision:
            return False
        if item.mirror_state != self.mirror_state or not _provider_may_write(
            item, protect_imported_media=self.protect_imported_media, allow_completed=self.allow_completed
        ):
            return False
        current = tuple(item.rvmedia_set.filter(id__in=self.media_ids).order_by("id").values_list("id", "revision"))
        return current == self.media


def claim_provider_item(
    candidate, *, protect_imported_media=False, allow_completed=False, track_revision=True
):
    """Check under a short item lock that a provider pass may run, without keeping the lock.

    Returns ``(item, claim)``, or ``(None, None)`` when the item is gone or owned by MCP.
    Fetch outside any transaction, then write through ``publish_provider_item(claim)``.
    """
    with transaction.atomic():
        item = _lock_item(type(candidate), candidate.pk)
        if item is None or not _provider_may_write(
            item, protect_imported_media=protect_imported_media, allow_completed=allow_completed
        ):
            return None, None
        return item, ProviderClaim(
            item,
            protect_imported_media=protect_imported_media,
            allow_completed=allow_completed,
            track_revision=track_revision,
        )


@contextmanager
def publish_provider_item(claim):
    """Re-lock a claimed item briefly; yield it only if nothing changed since the claim."""
    with transaction.atomic():
        item = _lock_item(claim.model, claim.item_id)
        yield item if item is not None and claim.holds(item) else None


class ProviderPassSuperseded(Exception):
    """MCP took over the item's media while a provider pass was still staging."""


def stage_provider_media(item) -> RVMedia:
    """Create a media row for the active provider pass, unless MCP has taken over the item.

    The check and the insert share one short item lock, the same lock MCP finalization
    takes. A staged row therefore exists before a finalize commits or not at all, and
    finalization lists every current row, so every staged row that exists once the item is
    completed belongs to the finalized manifest. Raises ``ProviderPassSuperseded`` when MCP
    imported or completed media after the claim. Outside a pass this is a plain create.

    Writers must not write a row again once its fields and files are complete enough to
    pass finalization: a finalize may already have accepted it, and a later save would
    change its revision or undo an MCP replacement.
    """
    claim = _active_media_pass.get()
    if claim is None or claim.item_id != item.pk:
        return RVMedia.objects.create(item=item)
    with transaction.atomic():
        current = _lock_item(claim.model, claim.item_id)
        if current is None or not _provider_may_write(
            current, protect_imported_media=claim.protect_imported_media, allow_completed=claim.allow_completed
        ):
            raise ProviderPassSuperseded
        return RVMedia.objects.create(item=item)


def _log_superseded(claim) -> None:
    logger.info("Provider media pass superseded item_id=%s", claim.item_id)


_active_media_pass = ContextVar("rvservices_active_media_pass", default=None)


def _track_staged_media(sender, instance, created, raw=False, **kwargs):
    claim = _active_media_pass.get()
    if claim is not None and created and not raw and instance.item_id == claim.item_id:
        claim.staged[instance.pk] = instance


post_save.connect(_track_staged_media, sender=RVMedia, dispatch_uid="rvservices.results.track_staged_media")


@contextmanager
def provider_media_pass(candidate):
    """Claim an item for provider media mirroring and track the media rows it stages.

    Yields the claim, or ``None`` when MCP owns the item's media. Staging writes run in
    autocommit while the provider downloads, so no transaction or row lock is held during
    network I/O. Stage rows with ``stage_provider_media`` and finish with
    ``complete_media_replacement`` or ``fail_media_replacement``. When MCP takes over the
    item mid-pass, the pass ends quietly as superseded. An unexpected exception discards
    the staged rows and their files.
    """
    item, claim = claim_provider_item(candidate, protect_imported_media=True, track_revision=False)
    if claim is None:
        yield None
        return
    token = _active_media_pass.set(claim)
    try:
        yield claim
    except ProviderPassSuperseded:
        _discard_staged_media(claim)
        _log_superseded(claim)
    except BaseException:
        _discard_staged_media(claim)
        raise
    finally:
        _active_media_pass.reset(token)


def complete_media_replacement(claim, *, replace_existing=True) -> bool:
    """Publish staged media and advance the mirror state if the item is unchanged.

    Returns ``False`` after discarding this pass's staged rows and files when MCP imported
    or completed media, or another pass published, while the provider was fetching.
    """
    with publish_provider_item(claim) as item:
        published = item is not None
        if published:
            if replace_existing and claim.media_ids:
                item.rvmedia_set.filter(id__in=claim.media_ids).delete()
            item.mirror_state = 1
            item.save(update_fields=["mirror_state"])
    if published:
        # Stop tracking only after the publish committed. If the commit fails, the error
        # propagates and the caller's failure path still discards the staged rows.
        claim.staged.clear()
        return True
    _discard_staged_media(claim)
    _log_superseded(claim)
    return False


def fail_media_replacement(claim) -> None:
    """Discard this pass's staged rows and files, and make an unchanged item retryable."""

    _discard_staged_media(claim)
    if _transaction_failed():
        return
    with publish_provider_item(claim) as item:
        if item is not None and item.mirror_state != 0:
            item.mirror_state = 0
            item.save(update_fields=["mirror_state"])


def _transaction_failed() -> bool:
    connection = transaction.get_connection()
    return connection.in_atomic_block and connection.needs_rollback


def _discard_staged_media(claim) -> None:
    """Delete the rows this pass staged, then their files once the deletion commits.

    Rows are kept when MCP completed the item meanwhile: ``stage_provider_media`` inserts
    only before a finalize commits, and finalization lists every current row, so each
    staged row still present belongs to the finalized manifest.
    """

    staged = list(claim.staged.values())
    claim.staged.clear()
    if not staged:
        return
    if _transaction_failed():
        # A caller's transaction is already failing and will roll the staged rows back.
        _remove_media_files(claim.item_id, staged)
        return
    with transaction.atomic():
        # Lock the item first, in the same order as MCP finalization.
        item = _lock_item(claim.model, claim.item_id)
        completed = item is not None and item.mcp_media_completed
        current = {
            row.pk: row
            for row in RVMedia.objects.select_for_update().filter(pk__in=[row.pk for row in staged])
        }
        # A row another pass already deleted leaves files named after it that nothing uses.
        # MCP may have replaced a staged row in place; that row and its files are MCP's now.
        # Once MCP completed the item, every staged row that still exists is finalized media.
        discarded = [
            current.get(row.pk, row)
            for row in staged
            if row.pk not in current or not (completed or current[row.pk].mcp_content_sha256)
        ]
        if completed and current:
            logger.info(
                "Keeping provider-staged media finalized by MCP item_id=%s media_ids=%s",
                claim.item_id,
                sorted(current),
            )
        RVMedia.objects.filter(pk__in=[row.pk for row in discarded]).delete()
        transaction.on_commit(partial(_remove_media_files, claim.item_id, discarded))


def _remove_media_files(item_id: int, media_rows: list[object]) -> None:
    data_store = os.path.realpath(settings.DATA_STORE)
    relative_paths = {
        path
        for media in media_rows
        for path in (media.original_media, media.primary_media, media.thumbnail)
        if path
    }
    for relative_path in relative_paths:
        if os.path.isabs(relative_path):
            logger.warning(
                "Refusing staged media cleanup outside data store item_id=%s",
                item_id,
            )
            continue
        full_path = os.path.realpath(os.path.join(data_store, relative_path))
        try:
            within_data_store = os.path.commonpath((data_store, full_path)) == data_store
        except ValueError:
            within_data_store = False
        if not within_data_store:
            logger.warning(
                "Refusing staged media cleanup outside data store item_id=%s",
                item_id,
            )
            continue
        try:
            os.remove(full_path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log_safe_exception(
                logger,
                "Staged media cleanup failed item_id=%s",
                item_id,
                exc=exc,
                level=logging.WARNING,
            )


@dataclass(frozen=True)
class OperationResult:
    """Scheduler-visible outcome for a batch that may safely continue after failures."""

    processed: int = 0
    failed: int = 0

    def __add__(self, other: OperationResult) -> OperationResult:
        if not isinstance(other, OperationResult):
            return NotImplemented
        return OperationResult(
            processed=self.processed + other.processed,
            failed=self.failed + other.failed,
        )


def log_safe_exception(
    logger: logging.Logger,
    message: str,
    *args: object,
    exc: BaseException,
    level: int = logging.ERROR,
) -> None:
    """Log useful exception metadata without rendering secret-bearing values."""

    details = [f"error_type={type(exc).__name__}"]
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status_code, int):
        details.append(f"status_code={status_code}")
    errno = getattr(exc, "errno", None)
    if isinstance(errno, int):
        details.append(f"errno={errno}")
    lineno = getattr(exc, "lineno", None)
    colno = getattr(exc, "colno", None)
    if isinstance(lineno, int):
        details.append(f"line={lineno}")
    if isinstance(colno, int):
        details.append(f"column={colno}")

    logger.log(level, f"{message} {' '.join(details)}", *args)
