import mimetypes
import os
import re
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.http import FileResponse, Http404, HttpResponse, StreamingHttpResponse
from django.views.decorators.http import require_GET, require_safe

from rearvue.utils import _resolve_domain
from rvsite.models import RVItem, RVMedia

from .capabilities import controlled_artifact_path, controlled_generated_media_path, controlled_media_path
from .models import MCPJob
from .services import MCPServiceError, authenticate_token, require_scope


def _client_from_request(request):
    if not settings.MCP_ENABLED:
        raise Http404
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    client = authenticate_token(token) if scheme.lower() == "bearer" and token else None
    if client is None:
        return None
    try:
        require_scope(client, "domain:owner")
    except MCPServiceError:
        return None
    return client


def _unauthorized():
    response = HttpResponse("Bearer authentication required", status=401, content_type="text/plain")
    response["WWW-Authenticate"] = 'Bearer realm="RearVue MCP"'
    response["Cache-Control"] = "no-store"
    return response


def _file_response(path, *, content_type=None, filename=None):
    response = FileResponse(
        path.open("rb"),
        content_type=content_type or "application/octet-stream",
        as_attachment=True,
        filename=filename or path.name,
    )
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def download_media(request, media_id):
    client = _client_from_request(request)
    if client is None:
        return _unauthorized()
    media = RVMedia.objects.select_related("item").filter(
        pk=media_id, item__domain__mcp_clients=client
    ).first()
    if media is None:
        raise Http404
    try:
        path = controlled_media_path(media)
    except (MCPServiceError, FileNotFoundError, OSError):
        raise Http404 from None
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return _file_response(path, content_type=content_type)


@require_GET
def download_job_artifact(request, job_id):
    client = _client_from_request(request)
    if client is None:
        return _unauthorized()
    job = MCPJob.objects.filter(pk=job_id, client=client, domain__mcp_clients=client).first()
    if job is None:
        raise Http404
    try:
        path = controlled_artifact_path(job)
    except (MCPServiceError, FileNotFoundError, OSError):
        raise Http404 from None
    return _file_response(path, content_type="application/x-ndjson")


ARCHIVE_MEDIA_VARIANTS = {
    "original": "original_media",
    "primary": "primary_media",
    "thumbnail": "thumbnail",
}


def _media_byte_range(value, size):
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if not match:
        return None
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(size - 1, int(last)) if last else size - 1
    elif last and int(last) > 0:
        start = max(0, size - int(last))
        end = size - 1
    else:
        return None
    return (start, end) if 0 <= start <= end < size else None


class _MediaStream:
    def __init__(self, handle, start, length):
        self.handle = handle
        self.remaining = length
        handle.seek(start)

    def read(self):
        chunk = self.handle.read(min(64 * 1024, self.remaining))
        self.remaining -= len(chunk)
        return chunk

    def __iter__(self):
        return iter(self.read, b"")

    def close(self):
        self.handle.close()


class _AsyncMediaStream(_MediaStream):
    __iter__ = None

    async def __aiter__(self):
        read = sync_to_async(self.read, thread_sensitive=False)
        while chunk := await read():
            yield chunk


@require_safe
def archive_media(request, media_id, variant):
    field = ARCHIVE_MEDIA_VARIANTS.get(variant)
    if field is None:
        raise Http404
    host = request.get_host().lower()
    domain = _resolve_domain(host)
    if domain is None:
        raise Http404
    if host != domain.name.lower():
        alias = domain.alt_domain.strip()
        try:
            alias_host = urlsplit(alias if "://" in alias else "//" + alias).netloc.lower()
        except ValueError:
            raise Http404 from None
        if host != alias_host:
            raise Http404
    media = RVMedia.objects.select_related("item").filter(pk=media_id, item__domain=domain).first()
    if media is None or not media.mcp_content_sha256:
        raise Http404
    # Non-owners see media only for items the public site would show (#156).
    if request.user.pk != domain.owner_id and not (
        RVItem.objects.publicly_visible().filter(pk=media.item_id, mirror_state__gte=1).exists()
    ):
        raise Http404
    try:
        path = controlled_generated_media_path(media, getattr(media, field))
        handle = path.open("rb")
    except (MCPServiceError, OSError, RuntimeError):
        raise Http404 from None

    try:
        size = os.fstat(handle.fileno()).st_size
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end = 0, size - 1
        status = 200
        # Without an entity validator a conditional range falls back to a full response.
        range_header = request.headers.get("Range") if "If-Range" not in request.headers else None
        if range_header is not None:
            byte_range = _media_byte_range(range_header, size)
            if byte_range is None:
                response = HttpResponse(status=416)
                response["Content-Range"] = f"bytes */{size}"
            else:
                start, end = byte_range
                status = 206
        if range_header is None or status == 206:
            length = end - start + 1
            if request.method == "HEAD":
                response = HttpResponse(status=status, content_type=content_type)
            else:
                stream_type = _AsyncMediaStream if isinstance(request, ASGIRequest) else _MediaStream
                response = StreamingHttpResponse(
                    stream_type(handle, start, length), status=status, content_type=content_type
                )
                handle = None  # The response owns the file descriptor.
            response["Content-Length"] = str(length)
            if status == 206:
                response["Content-Range"] = f"bytes {start}-{end}/{size}"
        response["Accept-Ranges"] = "bytes"
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
    finally:
        if handle is not None:
            handle.close()
