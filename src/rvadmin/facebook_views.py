import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from rearvue.utils import admin_page
from rvmcp.facebook_import import (
    CATEGORY_REQUIREMENTS,
    OPTION_NAMES,
    import_facebook_posts,
    pending_files,
    receive_media_chunk,
)
from rvmcp.services import MCPServiceError
from rvsite.models import RVService

OPTION_LABELS = {
    "text_only": "Text-only posts",
    "reposts_without_commentary": "Reposts without commentary",
    "reposts_with_commentary": "Reposts with commentary",
    "cross_posts": "Posts cross-posted from other apps",
}

CATEGORY_LABELS = {
    "post_with_media": "Posts with media",
    "memory_with_commentary": "Memories with commentary",
    "memory_without_commentary": "Memories without commentary",
    "share_with_commentary": "Shared posts with commentary",
    "share_without_commentary": "Shared posts without commentary (never imported)",
    "link_share_with_commentary": "Shared links with commentary",
    "link_share_without_commentary": "Shared links without commentary",
    "cross_post_with_media": "Cross-posts with media",
    "cross_post_text_only": "Text-only cross-posts",
    "text_only_post": "Text-only posts",
    "other_profile_or_group": "Written on other profiles or groups (never imported)",
    "empty": "Empty or check-in only (never imported)",
}
assert set(CATEGORY_LABELS) == set(CATEGORY_REQUIREMENTS)


def _service(request, iid):
    return get_object_or_404(RVService, id=int(iid), domain=request.domain, type=RVService.Type.FACEBOOK)


def _error(exc, status=400):
    return JsonResponse({"ok": False, "error": {"code": exc.code, "message": exc.message}}, status=status)


def _request_size(request):
    try:
        return int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return -1


@login_required
@admin_page
def facebook_connect(request, iid):
    service = _service(request, iid)
    request.vals.update({
        "service": service,
        "options": [(name, OPTION_LABELS[name]) for name in OPTION_NAMES],
        "mcp_enabled": settings.MCP_ENABLED,
        "config": {
            "importUrl": reverse("facebook_import", args=(service.id,)),
            "mediaUrl": reverse("facebook_media", args=(service.id,)),
            "chunkBytes": settings.ARCHIVE_UPLOAD_CHUNK_BYTES,
            "maxMediaBytes": settings.MCP_MAX_MEDIA_BYTES,
            "categoryLabels": CATEGORY_LABELS,
        },
    })
    return render(request, "rvadmin/facebook_connect.html", request.vals)


@login_required
@admin_page
@require_POST
def facebook_import(request, iid):
    """Import one batch of posts; reply with counts and the files pending posts need."""
    service = _service(request, iid)
    size = _request_size(request)
    if not 0 < size <= settings.MCP_MAX_ARCHIVE_BYTES:
        return _error(MCPServiceError("limit_exceeded", "The batch is empty or too large."), status=413)
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return _error(MCPServiceError("validation_error", "The batch must be JSON."))
    if not isinstance(payload, dict):
        return _error(MCPServiceError("validation_error", "The batch must be a JSON object."))
    try:
        result = import_facebook_posts(service, payload.get("entries"), payload.get("options"))
    except MCPServiceError as exc:
        return _error(exc)
    pending = [
        {"item": item.pk, "files": files}
        for item in result.pop("pending_items")
        if (files := pending_files(item))
    ]
    return JsonResponse({"ok": True, **result, "pending": pending})


@login_required
@admin_page
@require_POST
def facebook_media(request, iid):
    """Receive one chunk of one attachment of a pending post."""
    service = _service(request, iid)
    if not 0 < _request_size(request) <= settings.ARCHIVE_UPLOAD_CHUNK_BYTES + 64 * 1024:
        return _error(MCPServiceError("limit_exceeded", "The chunk request is too large."), status=413)
    upload = request.FILES.get("chunk")
    data = upload.read(settings.ARCHIVE_UPLOAD_CHUNK_BYTES + 1) if upload is not None else b""
    try:
        options = json.loads(request.POST.get("options") or "{}")
        item_id, offset, size = (int(request.POST.get(name, "")) for name in ("item", "offset", "size"))
        if not all(0 <= value < 2**63 for value in (item_id, offset, size)):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        return _error(MCPServiceError("validation_error", "item, offset, size and options are required."))
    try:
        result = receive_media_chunk(service, item_id, request.POST.get("key"), offset, size, data, options)
    except MCPServiceError as exc:
        return _error(exc, status=404 if exc.code == "not_found" else 400)
    return JsonResponse(result)
