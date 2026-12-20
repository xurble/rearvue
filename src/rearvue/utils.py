
import ipaddress
import logging
import os
import random
import socket
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlsplit, urlunparse

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.http import HttpResponseForbidden, HttpResponseNotFound
from requests.adapters import HTTPAdapter
from webpreview import webpreview

from rvsite.models import RVDomain, RVLink

logger = logging.getLogger(__name__)

MONTH_LIST = ["X", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]

MAX_REDIRECT_HOPS = 10
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MEDIA_FILE_MODE = 0o644

BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "metadata",
    "metadata.google.internal",
})


def _ip_is_public_safe(ip):
    return ip.is_global and not (
        getattr(ip, "is_site_local", False)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_public_addresses(host, port=None):
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return (str(literal),) if _ip_is_public_safe(literal) else ()
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    addresses = []
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return ()
        if not _ip_is_public_safe(ip):
            return ()
        normalized = str(ip)
        if normalized not in addresses:
            addresses.append(normalized)
    return tuple(addresses)


def validate_public_http_url(url):
    """
    Return a canonical URL string if it is safe for the server to request, else None.
    Only http/https to public addresses are allowed (SSRF mitigation).
    """
    if not url or not isinstance(url, str):
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return None
    host = parsed.hostname
    if not host:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    lh = host.lower().rstrip(".")
    if lh in BLOCKED_HOSTNAMES:
        return None
    if lh.endswith((".local", ".localhost")):
        return None
    try:
        ip = ipaddress.ip_address(host)
        if not _ip_is_public_safe(ip):
            return None
        return parsed.geturl()
    except ValueError:
        pass
    if not _resolve_public_addresses(host, port):
        return None
    return parsed.geturl()


class _PinnedHTTPSAdapter(HTTPAdapter):
    def __init__(self, server_hostname):
        self.server_hostname = server_hostname
        super().__init__()

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["assert_hostname"] = self.server_hostname
        pool_kwargs["server_hostname"] = self.server_hostname
        return super().init_poolmanager(
            connections,
            maxsize,
            block=block,
            **pool_kwargs,
        )


def _request_pinned_public_url(url, *, timeout, headers, stream):
    parsed = urlparse(url)
    hostname = parsed.hostname.rstrip(".")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = _resolve_public_addresses(hostname, port)
    if not addresses:
        raise ValueError("URL host does not resolve exclusively to public addresses")

    address = addresses[0]
    address_host = f"[{address}]" if ":" in address else address
    address_netloc = address_host
    if parsed.port is not None:
        address_netloc = f"{address_netloc}:{parsed.port}"
    pinned_url = urlunparse(
        (parsed.scheme, address_netloc, parsed.path or "/", "", parsed.query, "")
    )

    tls_hostname = hostname.encode("idna").decode("ascii")
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port is not None:
        host_header = f"{host_header}:{parsed.port}"
    request_headers = {
        key: value
        for key, value in (headers or {}).items()
        if key.lower() != "host"
    }
    request_headers["Host"] = host_header

    session = requests.Session()
    session.trust_env = False
    if parsed.scheme == "https":
        session.mount("https://", _PinnedHTTPSAdapter(tls_hostname))
    try:
        response = session.get(
            pinned_url,
            timeout=timeout,
            verify=True,
            allow_redirects=False,
            headers=request_headers,
            stream=stream,
        )
    except Exception:
        session.close()
        raise

    original_close = response.close

    def close_response():
        try:
            original_close()
        finally:
            session.close()

    response.close = close_response
    response.url = url
    return response


def get_public_url(url, *, timeout=30, headers=None, stream=False):
    """Fetch a public HTTP(S) URL while validating every redirect target."""
    current = validate_public_http_url(url)
    if not current:
        raise ValueError("URL scheme or host is not allowed")

    for _ in range(MAX_REDIRECT_HOPS):
        response = _request_pinned_public_url(
            current,
            timeout=timeout,
            headers=headers,
            stream=stream,
        )
        if response.status_code not in REDIRECT_STATUSES:
            return response

        location = response.headers.get("Location")
        if not location:
            return response
        close_response = getattr(response, "close", None)
        if close_response is not None:
            close_response()
        current = validate_public_http_url(urljoin(current, location))
        if not current:
            raise ValueError("Redirect led to a URL that is not allowed")

    raise requests.TooManyRedirects(f"More than {MAX_REDIRECT_HOPS} redirects")


class MediaTooLargeError(ValueError):
    """A media download exceeded the configured size limit."""


DOWNLOAD_CHUNK_BYTES = 64 * 1024


def download_public_media(url, *, timeout=30, max_bytes=None):
    """Return the body of a public URL, streamed and bounded by ``max_bytes``.

    ``max_bytes`` defaults to ``settings.MIRROR_MAX_MEDIA_BYTES``. A declared
    ``Content-Length`` over the limit is rejected before the body is read, and a
    body that grows past the limit is abandoned as soon as it does, so the
    remainder is never read into memory. Both raise ``MediaTooLargeError``.
    """
    limit = settings.MIRROR_MAX_MEDIA_BYTES if max_bytes is None else max_bytes
    response = get_public_url(url, timeout=timeout, stream=True)
    try:
        response.raise_for_status()
        declared = response.headers.get("Content-Length")
        if declared:
            try:
                declared_size = int(declared)
            except ValueError as exc:
                raise ValueError("Media response has an invalid content length") from exc
            if declared_size < 0:
                raise ValueError("Media response has an invalid content length")
            if declared_size > limit:
                raise MediaTooLargeError("Media exceeds the configured limit")
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
            if not chunk:
                continue
            size += len(chunk)
            if size > limit:
                raise MediaTooLargeError("Media exceeds the configured limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        response.close()


def make_full_path(local_path):

    return os.path.join(settings.DATA_STORE, local_path)


def make_folder(full_path_to_file):

    folder = os.path.dirname(full_path_to_file)

    if not os.path.exists(folder):
        os.makedirs(folder)


def controlled_media_storage_path(local_path):
    """Resolve a legacy provider media path inside DATA_STORE/media."""
    data_root = Path(settings.DATA_STORE).resolve()
    media_root_path = data_root / "media"
    if media_root_path.exists() and media_root_path.is_symlink():
        raise ValueError("Media storage root may not be a symlink")
    media_root_path.mkdir(parents=True, exist_ok=True)
    media_root = media_root_path.resolve()
    try:
        media_root.relative_to(data_root)
    except ValueError as exc:
        raise ValueError("Media storage root must be inside DATA_STORE") from exc

    candidate = data_root / local_path
    if candidate.name in {"", ".", ".."}:
        raise ValueError("Media destination must name a file")
    if candidate.exists() and candidate.is_symlink():
        raise ValueError("Media destination may not be a symlink")
    resolved_parent = candidate.parent.resolve()
    try:
        resolved_parent.relative_to(media_root)
    except ValueError as exc:
        raise ValueError("Media destination must be inside DATA_STORE/media") from exc
    resolved_parent.mkdir(parents=True, exist_ok=True)
    return resolved_parent / candidate.name


def write_media_content(local_path, content):
    """Atomically write provider media to controlled legacy storage."""
    destination = controlled_media_storage_path(local_path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent,
            prefix=".media-",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            # Media is published by the web server, which runs as a different
            # user, so the file must be world-readable. NamedTemporaryFile
            # creates files 0600; set the mode explicitly, independent of umask.
            os.chmod(temporary, MEDIA_FILE_MODE)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except Exception:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    return str(destination)


def _alt_domain_host(alt_domain):
    """Return the lowercased host[:port] of an alt_domain, which may omit its scheme."""
    alias = (alt_domain or "").strip()
    if not alias:
        return ""
    try:
        return urlsplit(alias if "://" in alias else "//" + alias).netloc.lower()
    except ValueError:
        return ""


def _resolve_domain(host_header):
    """Map a request host to the domain whose name or alt_domain host equals it.

    The host is compared case-insensitively, port included, as the request sent it.
    """
    host = (host_header or "").strip().lower()
    if not host:
        return None
    domain = RVDomain.objects.filter(name__iexact=host).order_by("id").first()
    if domain is not None:
        return domain
    # Narrow the candidates in SQL, then require the alias host to match exactly.
    for domain in RVDomain.objects.filter(alt_domain__icontains=host).order_by("id"):
        if _alt_domain_host(domain.alt_domain) == host:
            return domain
    return None


def page(func):

    def _page(*args, **kwargs):

        request = args[0]

        domain = request.META.get("HTTP_HOST", "")

        request.domain = _resolve_domain(domain)
        if request.domain is None:
            logger.warning("Unknown host: %s", domain)
            return HttpResponseNotFound()

        request.vals = {}
        request.vals["domain"] = request.domain
        request.vals["year_range"] = list(range(request.domain.min_year, request.domain.max_year+1))

        return func(*args, **kwargs)

    return _page


def admin_page(func):

    def _page(*args, **kwargs):

        request = args[0]

        domain = request.META.get("HTTP_HOST", "")

        request.domain = _resolve_domain(domain)
        if request.domain is None:
            logger.warning("Unknown host (admin): %s", domain)
            return HttpResponseNotFound()

        if not request.user.is_superuser:
            return HttpResponseForbidden()

        request.vals = {}
        request.vals["domain"] = request.domain

        return func(*args, **kwargs)

    return _page


def sample_of(source_list, requirement):

    if requirement > len(source_list):
        requirement = len(source_list)

    return random.sample(source_list, requirement)


def hours_since(date):

    td = (datetime.now()-date.replace(tzinfo=None))
    return (td.days * 24) + int(td.seconds // 3600)


def get_extension(from_url):
    """The extension of the last segment of the URL's path, or "" when it has none."""
    name = urlparse(from_url).path.rsplit("/", 1)[-1]
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[-1]


def preview_link(link_url, item, is_context=False):
    """Resolve ``link_url`` and fetch its preview without saving.

    Returns ``(link, message)`` with an unsaved ``RVLink``, or ``(None, reason)``.
    """

    try:
        if not validate_public_http_url(link_url):
            return (None, "URL scheme or host is not allowed")

        dest = final_destination(link_url)
        if not validate_public_http_url(dest):
            return (None, "Redirect led to a URL that is not allowed")

        link = RVLink()
        link.url = dest
        link.item = item
        link.is_context = is_context

        p = webpreview(link.url, timeout=1000)

        if p.image is not None and p.image != "" and p.image != "None":
            if validate_public_http_url(p.image):
                ret = get_public_url(p.image, timeout=30)
                if not ret.ok:
                    p.image = ""
            else:
                p.image = ""

        # Cloudflare :(
        if p.title != "Access denied":

            link.title = p.title
            link.image = p.image
            link.description = p.description

            if link.title is None:
                link.title = ""
            if link.image is None:
                link.image = ""
            if link.description is None:
                link.description = ""

            return (link, "👍")
        else:
            return (None, "Access Denied")
    except Exception as ex:
        return (None, str(ex))


def make_link(link_url, item, is_context=False):
    link, message = preview_link(link_url, item, is_context=is_context)
    if link is None:
        return (False, message)
    try:
        link.save()
    except Exception as ex:
        return (False, str(ex))
    return (True, message)


def final_destination(url):
    """
    Follow redirects and meta refreshes. Does not fetch non-public URLs (returns input unchanged).
    """
    validated = validate_public_http_url(url)
    if not validated:
        return url

    current = validated
    hop = 0
    ua = getattr(settings, "FEEDS_USER_AGENT", "RearVue")

    while hop < MAX_REDIRECT_HOPS:
        hop += 1
        rr = requests.get(
            current,
            timeout=30,
            verify=True,
            allow_redirects=False,
            headers={"User-Agent": ua},
        )

        if rr.status_code in REDIRECT_STATUSES:
            loc = rr.headers.get("Location")
            if not loc:
                return current
            nxt = urljoin(current, loc)
            nxt_safe = validate_public_http_url(nxt)
            if not nxt_safe:
                return current
            current = nxt_safe
            continue

        if rr.url and rr.url != current:
            nxt_safe = validate_public_http_url(rr.url)
            if nxt_safe:
                current = nxt_safe
                continue

        try:
            body = rr.content.decode("utf-8")
        except Exception:
            body = str(rr.content)
        soup = BeautifulSoup(body, "html5lib")

        keepgoing = False
        for m in soup.find_all("meta"):
            if m.get("http-equiv", "").lower() == "refresh" and m.get("content") and "url=" in m["content"]:
                raw = m["content"].split("url=", 1)[1].strip().strip("'\"")
                nxt = urljoin(current, raw)
                nxt_safe = validate_public_http_url(nxt)
                if not nxt_safe:
                    return current
                current = nxt_safe
                keepgoing = True
                break

        if not keepgoing:
            return current

    return current
