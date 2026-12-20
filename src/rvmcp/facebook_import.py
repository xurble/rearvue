"""Import posts and media from a Facebook JSON export.

The admin folder upload and the MCP tool share ``import_facebook_posts``. Posts with media
are created pending (``mirror_state`` ``ARCHIVE_MEDIA_PENDING``) and released once every attached file is stored or
rejected. The admin page sends files through ``receive_media_chunk``; MCP clients use the
generic chunked media upload and ``finalize_item_media``.
"""

import base64
import binascii
import hashlib
import html
import io
import json
import re
from collections import Counter
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from urllib.parse import urlparse

from django.conf import settings
from django.db import connection, DataError, IntegrityError, transaction
from django.utils import timezone
from PIL import Image

from rvsite.captions import sanitize_caption_html
from rvsite.models import ARCHIVE_MEDIA_PENDING, RVItem, RVLink, RVService

from .archive_import import maximum_archive_bytes
from .capabilities import (
    IMAGE_DECODE_ERRORS,
    _delete_controlled_path,
    _upright,
    _inspect_media,
    media_write_transaction,
    store_media,
)
from .jobs import enqueue_job
from .models import ArchiveMediaUpload, MCPAuditRecord
from .services import (
    MCPServiceError,
    accessible_domain_ids,
    audit,
    normalize_raw_data,
    require_domain,
    require_scope,
)

RAW_DATA_FORMAT = "facebook_posts_v1"
OPTION_NAMES = ("text_only", "reposts_without_commentary", "reposts_with_commentary", "cross_posts")
MEDIA_MARKER = "posts/media/"
MAXIMUM_MEDIA_PATH_LENGTH = 1024
MAXIMUM_TIMESTAMP = 2**33
# Real exports nest about a dozen levels deep. Anything far deeper is refused before the
# recursive copy that strips ``upload_ip`` could exhaust Python's recursion limit.
MAXIMUM_ENTRY_DEPTH = 64

# The options a category needs before it is imported. ``None`` means it never is.
CATEGORY_REQUIREMENTS = {
    "post_with_media": (),
    "memory_with_commentary": (),
    "memory_without_commentary": ("reposts_without_commentary",),
    "share_with_commentary": ("reposts_with_commentary",),
    "share_without_commentary": None,
    "link_share_with_commentary": ("reposts_with_commentary",),
    "link_share_without_commentary": ("reposts_without_commentary",),
    "cross_post_with_media": ("cross_posts",),
    "cross_post_text_only": ("cross_posts", "text_only"),
    "text_only_post": ("text_only",),
    "other_profile_or_group": None,
    "empty": None,
}

# Facebook's English activity titles, after the account holder's name.
OTHERS_TITLE = re.compile(
    r"(?: wrote on .+['’]s (?:profile|timeline)\.?$| to .+['’]s timeline\.?$| to the group: )"
)
SHARE_TITLE = re.compile(
    r" shared (?:a|an) (?:post|photo|reel|video|live video|album|event|page|group|story|note|status)\b"
)
CROSS_POST_TITLE = re.compile(r"(?: posted something via | Shared from )")
MENTION = re.compile(r"@\[\d+:\d+:([^\]]+)\]")
URL = re.compile(r"https?://[^\s<>\"']+")

# Media content errors that mean the file can never be stored; anything else is retryable.
CONTENT_ERRORS = frozenset({"unsupported_media", "invalid_media", "limit_exceeded"})


# ---------------------------------------------------------------------------
# Options and decoding


def parse_options(value):
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise MCPServiceError("validation_error", "options must be an object.", path="options")
    unknown = sorted(set(value) - set(OPTION_NAMES))
    if unknown:
        raise MCPServiceError("validation_error", f"Unknown option: {unknown[0]}.", path=f"options.{unknown[0]}")
    options = {}
    for name in OPTION_NAMES:
        option = value.get(name, False)
        if not isinstance(option, bool):
            raise MCPServiceError("validation_error", f"options.{name} must be a boolean.", path=f"options.{name}")
        options[name] = option
    return options


def decode_facebook_posts(source):
    """Return the entry list of a ``your_posts__check_ins__photos_and_videos_N.json`` file."""
    if isinstance(source, list):
        records = source
    else:
        if isinstance(source, str):
            source = source.encode("utf-8")
        if not isinstance(source, bytes):
            raise MCPServiceError("validation_error", "Archive must be text or bytes.", path="archive")
        if len(source) > settings.MCP_MAX_ARCHIVE_BYTES:
            raise MCPServiceError("limit_exceeded", "Archive exceeds the configured byte limit.", path="archive")
        try:
            records = json.loads(source.decode("utf-8-sig"))
        except UnicodeDecodeError as exc:
            raise MCPServiceError("validation_error", "Archive must be UTF-8.", path="archive") from exc
        except (json.JSONDecodeError, RecursionError) as exc:
            raise MCPServiceError("validation_error", "Archive JSON is invalid.", path="archive") from exc
    if not isinstance(records, list):
        raise MCPServiceError("validation_error", "A Facebook posts file must contain a list.", path="archive")
    if len(records) > settings.MCP_MAX_ARCHIVE_RECORDS:
        raise MCPServiceError("limit_exceeded", "Archive contains too many records.", path="archive")
    return records


# ---------------------------------------------------------------------------
# Reading entries


def repair_text(value):
    """Undo the export's encoding: UTF-8 bytes written out as Latin-1 code points."""
    if not isinstance(value, str):
        return ""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _rows(entry):
    for attachment in entry.get("attachments") or []:
        if isinstance(attachment, dict):
            for row in attachment.get("data") or []:
                if isinstance(row, dict):
                    yield row


def _post_text(entry):
    for row in entry.get("data") or []:
        if isinstance(row, dict) and isinstance(row.get("post"), str):
            return repair_text(row["post"]).strip()
    return ""


def media_path(uri):
    """Return a media URI's path from ``posts/media/``, or ``None`` if it has none."""
    if not isinstance(uri, str) or len(uri) > MAXIMUM_MEDIA_PATH_LENGTH:
        return None
    uri = uri.replace("\\", "/")
    index = uri.find(MEDIA_MARKER)
    while index > 0 and uri[index - 1] != "/":
        index = uri.find(MEDIA_MARKER, index + 1)
    if index < 0:
        return None
    path = uri[index:]
    if any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path


def attachment_key(path):
    return "facebook:" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:40]


def _scrub(value):
    """Copy a JSON value without ``upload_ip`` fields."""
    if isinstance(value, dict):
        return {key: _scrub(inner) for key, inner in value.items() if key != "upload_ip"}
    if isinstance(value, list):
        return [_scrub(inner) for inner in value]
    return value


def _valid_timestamp(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < MAXIMUM_TIMESTAMP


def _nesting_depth(value, limit):
    """How deeply ``value`` nests, counting up to ``limit + 1``; iterative, so never recursing."""
    deepest = 0
    stack = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, dict):
            children = current.values()
        elif isinstance(current, list):
            children = current
        else:
            continue
        deepest = max(deepest, depth)
        if deepest > limit:
            break
        stack.extend((child, depth + 1) for child in children)
    return deepest


def _valid_entry(entry):
    if not isinstance(entry, dict):
        raise MCPServiceError("validation_error", "Record must be an object.")
    if _nesting_depth(entry, MAXIMUM_ENTRY_DEPTH) > MAXIMUM_ENTRY_DEPTH:
        raise MCPServiceError("validation_error", "Record is nested too deeply.")
    if not _valid_timestamp(entry.get("timestamp")):
        raise MCPServiceError("validation_error", "Record timestamp is invalid.")
    for field in ("attachments", "data"):
        if field in entry and not isinstance(entry[field], list):
            raise MCPServiceError("validation_error", f"Record {field} must be a list.")
    if "title" in entry and not isinstance(entry["title"], str):
        raise MCPServiceError("validation_error", "Record title must be a string.")
    return entry


def _merge(entries):
    """Combine entries Facebook split from one post: same timestamp, title and text."""
    posts = {}
    for entry in entries:
        title = repair_text(entry.get("title"))
        text = _post_text(entry)
        post = posts.setdefault(
            (entry["timestamp"], title, text),
            {"timestamp": entry["timestamp"], "title": title, "text": text,
             "entries": [], "media": [], "links": [], "place": ""},
        )
        post["entries"].append(_scrub(entry))
        seen = {media["path"] for media in post["media"]}
        for row in _rows(entry):
            media = row.get("media")
            if isinstance(media, dict):
                path = media_path(media.get("uri"))
                if path and path not in seen:
                    seen.add(path)
                    created = media.get("creation_timestamp")
                    post["media"].append({
                        "path": path,
                        "description": repair_text(media.get("description")).strip(),
                        "creation_timestamp": created if _valid_timestamp(created) else None,
                    })
            context = row.get("external_context")
            if isinstance(context, dict) and isinstance(context.get("url"), str) and context["url"].strip():
                post["links"].append(context["url"].strip())
            place = row.get("place")
            if isinstance(place, dict) and not post["place"]:
                post["place"] = repair_text(place.get("name")).strip()
    return list(posts.values())


KINDS = frozenset({"other", "memory", "share", "link_share", "cross_post", "own"})


def post_kind(title, has_media, has_link):
    if OTHERS_TITLE.search(title):
        return "other"
    if " shared a memory" in title:
        return "memory"
    if SHARE_TITLE.search(title):
        return "share"
    if not has_media and has_link:
        return "link_share"
    if CROSS_POST_TITLE.search(title):
        return "cross_post"
    return "own"


def post_category(kind, commentary, has_media):
    if kind == "other":
        return "other_profile_or_group"
    if kind == "memory":
        if commentary:
            return "memory_with_commentary"
        return "memory_without_commentary" if has_media else "empty"
    if kind == "share":
        return "share_with_commentary" if commentary else "share_without_commentary"
    if kind == "link_share":
        return "link_share_with_commentary" if commentary else "link_share_without_commentary"
    if kind == "cross_post":
        if has_media:
            return "cross_post_with_media"
        return "cross_post_text_only" if commentary else "empty"
    if has_media:
        return "post_with_media"
    return "text_only_post" if commentary else "empty"


def qualifies(category, options):
    required = CATEGORY_REQUIREMENTS[category]
    return required is not None and all(options[name] for name in required)


# ---------------------------------------------------------------------------
# Captions


def _text_html(text):
    """Escape text for a caption, linking bare http(s) URLs."""
    text = MENTION.sub(lambda match: match.group(1), text)
    parts = []
    position = 0
    for match in URL.finditer(text):
        url = match.group(0).rstrip(".,;:!?)]}")
        parts.append(html.escape(text[position:match.start()], quote=False))
        parts.append(f'<a href="{html.escape(url)}">{html.escape(url, quote=False)}</a>')
        position = match.start() + len(url)
    parts.append(html.escape(text[position:], quote=False))
    return "".join(parts).replace("\n", "<br>")


def _long_date(timestamp):
    value = datetime.fromtimestamp(timestamp, tz=dt_timezone.utc)
    return f"{value.day} {value.strftime('%B %Y')}"


def build_caption(post, kind):
    text = post["text"]
    parts = [_text_html(text)] if text else []
    if kind == "memory":
        original = next((media for media in post["media"] if media["description"]), None)
        if original:
            quote = _text_html(original["description"])
            if original["creation_timestamp"]:
                quote += f"<br><em>Originally posted {_long_date(original['creation_timestamp'])}</em>"
            parts.append(f"<blockquote>{quote}</blockquote>")
    elif not text:
        descriptions = {media["description"] for media in post["media"]}
        if len(descriptions) == 1 and "" not in descriptions:
            parts.append(_text_html(descriptions.pop()))
    if post["place"]:
        parts.append(f"At {html.escape(post['place'], quote=False)}")
    return sanitize_caption_html("<br><br>".join(parts))


# ---------------------------------------------------------------------------
# Items


def _raw(item):
    """The importer's stored record for an item, or ``None`` if it is missing or malformed."""
    try:
        raw = json.loads(item.raw_data) if item.raw_data else None
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict) or raw.get("format") != RAW_DATA_FORMAT or raw.get("kind") not in KINDS:
        return None
    attachments = raw.get("attachments")
    if not isinstance(attachments, list) or not all(
        isinstance(attachment, dict)
        and isinstance(attachment.get("key"), str)
        and isinstance(attachment.get("path"), str)
        for attachment in attachments
    ):
        return None
    return raw


def _attachment_keys(raw):
    return [attachment["key"] for attachment in raw.get("attachments", [])]


def _link_url(post):
    for url in post["links"]:
        if len(url) <= 512 and urlparse(url).scheme in ("http", "https"):
            return url
    return None


def _item_values(service, post, kind, category, options):
    created = datetime.fromtimestamp(post["timestamp"], tz=dt_timezone.utc)
    raw = {
        "format": RAW_DATA_FORMAT,
        "kind": kind,
        "category": category,
        "signature": _signature(post),
        # Decided once, with the boxes ticked when the post was imported: whether the post
        # is still wanted if none of its files can be used. A later import or upload with
        # fewer boxes ticked can therefore never remove a post that was selected.
        "keep_without_media": qualifies(post_category(kind, bool(post["text"]), has_media=False), options),
        "commentary": bool(post["text"]),
        "link": _link_url(post) if kind == "link_share" else None,
        "attachments": [{"key": attachment_key(media["path"]), "path": media["path"]} for media in post["media"]],
        "entries": post["entries"],
    }
    return {
        "domain": service.domain,
        "date_created": created.date(),
        "datetime_created": created,
        "remote_url": "",
        "title": "",
        "caption": build_caption(post, kind),
        "raw_data": normalize_raw_data(raw),
    }, raw


def _signature(post):
    return hashlib.sha256(f"{post['title']}\n{post['text']}".encode()).hexdigest()[:8]


def _source_item_ids(posts):
    """Use the timestamp, adding a short content hash where several posts share one."""
    counts = Counter(post["timestamp"] for post in posts)
    ids = []
    for post in posts:
        item_id = str(post["timestamp"])
        if counts[post["timestamp"]] > 1:
            item_id = f"{item_id}-{_signature(post)}"
        ids.append(item_id)
    return ids


def _existing_item(service, post, preferred_id):
    """Find this post's item from any earlier import, or choose a free id for it.

    Returns ``(item, None)`` or ``(None, item_id)``. The id it would get now always wins,
    so a post edited on Facebook keeps its item. Failing that, a post's id depends on
    which other posts shared its timestamp in that download, so the other form (bare or
    suffixed) is tried, and the stored content signature decides whether it is this post.
    """
    timestamp = post["timestamp"]
    signature = _signature(post)
    candidates = {
        candidate.item_id: candidate
        for candidate in RVItem.objects.select_for_update().filter(
            service=service, item_id__in={preferred_id, str(timestamp), f"{timestamp}-{signature}"},
        )
    }
    if preferred_id in candidates:
        return candidates[preferred_id], None
    for candidate in candidates.values():
        raw = _raw(candidate)
        if candidate.item_id == f"{timestamp}-{signature}" or (raw is not None and raw.get("signature") == signature):
            return candidate, None
    return None, preferred_id


def _ensure_link(item, raw):
    if raw.get("link") and not item.rvlink_set.filter(is_context=False).exists():
        RVLink.objects.create(item=item, url=raw["link"], is_context=False)


def _released_state(item, raw):
    # Link shares wait at state 1 for update_content to add the preview.
    return 1 if raw.get("link") else 2


def release_if_complete(item, options):
    """Release a pending item once each attachment is stored or rejected.

    Returns ``"released"``, ``"pending"``, or ``"dropped"`` when every file was rejected
    and the post no longer qualifies without its media. A dropped post was never shown;
    it is kept as a hidden (non-public) item, so the owner can still publish it and later
    imports count it as already imported instead of creating it and asking for its files
    again. One the owner has edited or moderated while it was pending is released as is.
    """
    if item.mirror_state != ARCHIVE_MEDIA_PENDING:
        return "released"
    raw = _raw(item)
    if raw is None:
        # Its record was replaced since import (for example through MCP), so its files can no
        # longer be matched. Release it to normal moderation rather than hide it for good.
        item.mirror_state = 2
        item.save(update_fields=["mirror_state"])
        item.archive_media_uploads.all().delete()
        return "released"
    keys = set(_attachment_keys(raw))
    stored = set(
        item.rvmedia_set.filter(mcp_attachment_key__in=keys)
        .exclude(mcp_content_sha256="")
        .values_list("mcp_attachment_key", flat=True)
    )
    rejected = set(
        item.archive_media_uploads.filter(status=ArchiveMediaUpload.Status.REJECTED, attachment_key__in=keys)
        .values_list("attachment_key", flat=True)
    )
    if keys - stored - rejected:
        return "pending"
    if keys and not stored:
        category = post_category(raw["kind"], raw.get("commentary", False), has_media=False)
        wanted = raw.get("keep_without_media") or qualifies(category, options)
        if not wanted and not item.edited and not item.moderated:
            item.public = False
            item.mirror_state = _released_state(item, raw)
            item.mcp_media_completed = False
            item.save(update_fields=["public", "mirror_state", "mcp_media_completed"])
            item.archive_media_uploads.all().delete()
            return "dropped"
    item.mirror_state = _released_state(item, raw)
    item.mcp_media_completed = bool(stored)
    item.save(update_fields=["mirror_state", "mcp_media_completed"])
    item.archive_media_uploads.all().delete()
    return "released"


def pending_files(item):
    """The attachments a pending item still needs, with bytes already staged for each."""
    raw = _raw(item)
    if item.mirror_state != ARCHIVE_MEDIA_PENDING or raw is None:
        return []
    stored = set(item.rvmedia_set.exclude(mcp_content_sha256="").values_list("mcp_attachment_key", flat=True))
    uploads = {upload.attachment_key: upload for upload in item.archive_media_uploads.all()}
    now = timezone.now()
    files = []
    for attachment in raw.get("attachments", []):
        upload = uploads.get(attachment["key"])
        if attachment["key"] in stored or (upload and upload.status == ArchiveMediaUpload.Status.REJECTED):
            continue
        received = upload.received if upload and upload.expires_at > now else 0
        files.append({"key": attachment["key"], "path": attachment["path"], "received": received})
    return files


def import_facebook_posts(service, records, options=None, report=None):
    if service.type != RVService.Type.FACEBOOK:
        raise MCPServiceError("validation_error", "Service must be a Facebook archive service.", path="service_id")
    options = parse_options(options)
    records = decode_facebook_posts(records)
    report = report or (lambda **_progress: None)

    purge_archive_uploads()
    failures = []
    entries = []
    for index, entry in enumerate(records):
        try:
            entries.append(_valid_entry(entry))
        except MCPServiceError as exc:
            failures.append({"index": index, "code": exc.code, "message": exc.message})

    posts = _merge(entries)
    report(current=0, total=len(posts))
    imported = Counter()
    existing = Counter()
    skipped = Counter()
    pending_items = []
    for index, (post, source_id) in enumerate(zip(posts, _source_item_ids(posts), strict=True)):
        kind = post_kind(post["title"], bool(post["media"]), bool(post["links"]))
        category = post_category(kind, bool(post["text"]), bool(post["media"]))
        state = None
        try:
            with transaction.atomic():
                item, new_id = _existing_item(service, post, source_id)
                if item is not None:
                    # An imported post is never changed by a later import, whatever boxes are
                    # ticked; a pending one is listed again so its missing files can be sent.
                    existing[category] += 1
                    state = release_if_complete(item, options)
                elif not qualifies(category, options):
                    skipped[category] += 1
                else:
                    values, raw = _item_values(service, post, kind, category, options)
                    item = RVItem.objects.create(
                        service=service,
                        item_id=new_id,
                        mirror_state=ARCHIVE_MEDIA_PENDING if raw["attachments"] else _released_state(None, raw),
                        **values,
                    )
                    _ensure_link(item, raw)
                    imported[category] += 1
                    state = release_if_complete(item, options)
            if state == "pending":
                pending_items.append(item)
        # Entry failures give the entry's index; a post's failure gives its timestamp.
        except MCPServiceError as exc:
            failures.append({"timestamp": post["timestamp"], "code": exc.code, "message": exc.message})
        except (DataError, IntegrityError, ValueError, OverflowError, TypeError, KeyError):
            failures.append({"timestamp": post["timestamp"], "code": "record_failed", "message": "Record could not be imported."})
        report(current=index + 1, total=len(posts))

    return {
        "submitted_count": len(records),
        "post_count": len(posts),
        "created_count": sum(imported.values()),
        "existing_count": sum(existing.values()),
        "skipped_count": sum(skipped.values()),
        "failed_count": len(failures),
        "pending_item_count": len(pending_items),
        "imported": dict(imported),
        "existing": dict(existing),
        "skipped": dict(skipped),
        "failures": failures,
        "pending_items": pending_items,
    }


# ---------------------------------------------------------------------------
# Admin media upload


def _is_avif(content):
    """True if the leading ``ftyp`` box names AVIF as its major or a compatible brand."""
    if len(content) < 16 or content[4:8] != b"ftyp":
        return False
    size = int.from_bytes(content[:4], "big")
    if not 16 <= size <= min(len(content), 4096):
        return False
    brands = [content[8:12]] + [content[offset:offset + 4] for offset in range(16, size - 3, 4)]
    return any(brand in (b"avif", b"avis") for brand in brands)


def prepare_media(content):
    """Return ``(content, kind)`` ready to store, converting AVIF images to JPEG."""
    if _is_avif(content):
        try:
            with Image.open(io.BytesIO(content)) as image:
                width, height = image.size
                if width < 1 or height < 1 or width * height > settings.MCP_MAX_IMAGE_PIXELS:
                    raise MCPServiceError("limit_exceeded", "Image dimensions exceed the configured limit.")
                converted = io.BytesIO()
                _upright(image).convert("RGB").save(converted, format="JPEG", quality=90)
                content = converted.getvalue()
        except MCPServiceError:
            raise
        except IMAGE_DECODE_ERRORS as exc:
            raise MCPServiceError("invalid_media", "The AVIF image could not be decoded.") from exc
        if len(content) > settings.MCP_MAX_MEDIA_BYTES:
            raise MCPServiceError("limit_exceeded", "The converted image exceeds the configured limit.")
    return content, _inspect_media(content)


def purge_archive_uploads(now=None):
    """Drop expired staged bytes, and receipts of items that are no longer pending.

    Returns the number of upload records removed.
    """
    now = now or timezone.now()
    removed = 0
    for stale in (
        ArchiveMediaUpload.objects.filter(status=ArchiveMediaUpload.Status.STAGING, expires_at__lte=now),
        ArchiveMediaUpload.objects.exclude(item__mirror_state=ARCHIVE_MEDIA_PENDING),
    ):
        _total, per_model = stale.delete()
        removed += per_model.get(ArchiveMediaUpload._meta.label, 0)
    return removed


def _make_staging_room(service, now):
    """Bound staged bytes: drop expired uploads, then the oldest beyond the active limit."""
    # A subquery rather than a join, so row locks below fall only on upload rows.
    staging = ArchiveMediaUpload.objects.filter(
        item_id__in=RVItem.objects.filter(service=service).values("pk"), status=ArchiveMediaUpload.Status.STAGING,
    )
    staging.filter(expires_at__lte=now).delete()
    excess = staging.count() - settings.MCP_MAX_ACTIVE_MEDIA_UPLOADS + 1
    if excess > 0:
        # Skip uploads another request is writing to (another tab, on a database with row
        # locks): taking them would fail that request's chunk instead of making room.
        candidates = staging
        if connection.features.has_select_for_update_skip_locked:
            candidates = candidates.select_for_update(skip_locked=True)
        oldest = list(candidates.order_by("created_at", "pk").values_list("pk", flat=True)[:excess])
        ArchiveMediaUpload.objects.filter(pk__in=oldest).delete()


def _reject(item, upload, key, size, code, options):
    if upload is None:
        upload = ArchiveMediaUpload(item=item, attachment_key=key, size=size, expires_at=timezone.now())
    else:
        upload.chunks.all().delete()
    upload.status = ArchiveMediaUpload.Status.REJECTED
    upload.error_code = code
    upload.save()
    return {"ok": True, "status": "rejected", "error": code, "item_status": release_if_complete(item, options)}


def receive_media_chunk(service, item_id, key, offset, size, data, options=None):
    """Stage one chunk of an attachment; store the file when its last chunk arrives.

    Chunks must arrive in order. A response with ``status`` ``"staging"`` gives the
    ``received`` offset to send next, which also answers a replayed or skipped chunk.
    """
    options = parse_options(options)
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in (item_id, offset, size)):
        raise MCPServiceError("validation_error", "item, offset and size must be integers.")
    if not isinstance(key, str) or not isinstance(data, bytes):
        raise MCPServiceError("validation_error", "Supply an attachment key and chunk bytes.")
    if len(data) > settings.ARCHIVE_UPLOAD_CHUNK_BYTES:
        raise MCPServiceError("limit_exceeded", "The chunk exceeds the configured chunk size.", path="chunk")

    with media_write_transaction() as paths:
        item = RVItem.objects.select_for_update().filter(pk=item_id, service=service).first()
        raw = _raw(item) if item is not None else None
        if raw is None or key not in _attachment_keys(raw):
            raise MCPServiceError("not_found", "This post does not have that attachment.", path="key")
        if item.mirror_state != ARCHIVE_MEDIA_PENDING:
            return {"ok": True, "status": "not_needed", "item_status": "released"}
        if item.rvmedia_set.filter(mcp_attachment_key=key).exclude(mcp_content_sha256="").exists():
            return {"ok": True, "status": "stored", "item_status": release_if_complete(item, options)}

        now = timezone.now()
        upload = item.archive_media_uploads.select_for_update().filter(attachment_key=key).first()
        if upload is not None and upload.status == ArchiveMediaUpload.Status.REJECTED:
            return {"ok": True, "status": "rejected", "error": upload.error_code, "item_status": "pending"}
        if upload is not None and (upload.expires_at <= now or upload.size != size):
            upload.delete()
            upload = None
        if size <= 0:
            return _reject(item, upload, key, 0, "invalid_media", options)
        if size > settings.MCP_MAX_MEDIA_BYTES:
            return _reject(item, upload, key, size, "limit_exceeded", options)
        if upload is None:
            if offset != 0:
                return {"ok": True, "status": "staging", "received": 0}
            _make_staging_room(service, now)
            upload = ArchiveMediaUpload.objects.create(
                item=item, attachment_key=key, size=size,
                expires_at=now + timedelta(seconds=settings.MCP_MEDIA_UPLOAD_TTL_SECONDS),
            )
        if offset != upload.received:
            return {"ok": True, "status": "staging", "received": upload.received}
        if not data or offset + len(data) > size:
            raise MCPServiceError("validation_error", "The chunk does not fit the declared size.", path="chunk")

        upload.chunks.create(offset=offset, data=data)
        upload.received += len(data)
        upload.save(update_fields=["received"])
        if upload.received < size:
            return {"ok": True, "status": "staging", "received": upload.received}

        content = b"".join(bytes(chunk) for chunk in upload.chunks.order_by("offset").values_list("data", flat=True))
        try:
            content, kind = prepare_media(content)
            with transaction.atomic():
                media = item.rvmedia_set.create(mcp_attachment_key=key)
                store_media(media, content, kind, paths)
        except MCPServiceError as error:
            if error.code not in CONTENT_ERRORS:
                raise
            for path in paths:
                _delete_controlled_path(path)
            paths.clear()
            return _reject(item, upload, key, size, error.code, options)
        upload.delete()
        return {"ok": True, "status": "stored", "item_status": release_if_complete(item, options)}


# ---------------------------------------------------------------------------
# MCP


def _decode_archive_base64(archive_base64, path):
    if not isinstance(archive_base64, str):
        raise MCPServiceError("validation_error", "archive_base64 must be a string.", path=path)
    effective_maximum = maximum_archive_bytes()
    if len(archive_base64) > ((effective_maximum + 2) // 3) * 4:
        raise MCPServiceError("limit_exceeded", "Encoded archive exceeds the effective request limit.", path=path)
    try:
        archive = base64.b64decode(archive_base64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise MCPServiceError("validation_error", "archive_base64 is invalid.", path=path) from exc
    if len(archive) > effective_maximum:
        raise MCPServiceError("limit_exceeded", "Archive exceeds the effective request limit.", path=path)
    return archive


def submit_facebook_archive(client, domain_id, service_id, archive_base64, options=None):
    require_scope(client, "domain:owner")
    domain = require_domain(client, domain_id)
    service = RVService.objects.filter(
        pk=service_id,
        domain=domain,
        domain_id__in=accessible_domain_ids(client),
        type=RVService.Type.FACEBOOK,
    ).first()
    if service is None:
        raise MCPServiceError("not_found", "Facebook service not found.", path="service_id")
    options = parse_options(options)
    decode_facebook_posts(_decode_archive_base64(archive_base64, "archive_base64"))
    job = enqueue_job(
        client,
        domain,
        "facebook_archive_import",
        {"service_id": service.id, "archive_base64": archive_base64, "options": options},
    )
    audit(client, "submit_facebook_archive", MCPAuditRecord.Outcome.SUCCESS, domain=domain, ids=[job.id])
    return job


def run_facebook_archive_job(job, report):
    service = RVService.objects.filter(
        pk=job.payload.get("service_id"), domain_id=job.domain_id, type=RVService.Type.FACEBOOK
    ).first()
    if service is None:
        raise MCPServiceError("not_found", "Facebook service no longer exists.")
    if "archive_base64" not in job.payload:
        # The archive is removed when the job finishes; it cannot run again.
        raise MCPServiceError("archive_unavailable", "The archive is no longer stored; submit it again.")
    try:
        archive = base64.b64decode(job.payload["archive_base64"], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise MCPServiceError("validation_error", "Stored archive is invalid.") from exc
    result = import_facebook_posts(service, archive, job.payload.get("options"), report=report)
    result.pop("pending_items")
    return result
