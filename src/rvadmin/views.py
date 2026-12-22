from django.shortcuts import render, get_object_or_404
from django.http import Http404, HttpResponseRedirect
from django.core.paginator import Paginator
from django.db import transaction
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from flickrapi import FlickrAPI

import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from rearvue.utils import admin_page, make_link

from rvsite.models import *
from rvsite.models import AWAITING_ARCHIVE_MEDIA
from rvservices.results import log_safe_exception

# Create your views here.

logger = logging.getLogger(__name__)

import rvservices.instagram_graph_service
import rvservices.instagram_oauth
import rvservices.flickr_service
import rvservices.rss_service
import rvservices.twitter_service
from rvmcp.archive_import import import_twitter_archive
from rvmcp.services import MCPServiceError


def _safe_admin_redirect(request, fallback=None):
    if fallback is None:
        fallback = reverse("admin_index")
    ref = request.META.get("HTTP_REFERER")
    if ref and url_has_allowed_host_and_scheme(
        url=ref,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return HttpResponseRedirect(ref)
    return HttpResponseRedirect(fallback)


def _instagram_oauth_redirect_uri(request):
    """Must match a redirect URI registered on the Meta app (exact string)."""
    fixed = getattr(settings, "INSTAGRAM_REDIRECT_URI", None)
    if fixed:
        return fixed.rstrip("/")
    dom = request.domain
    if dom.alt_domain:
        base = dom.alt_domain.rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = f"{settings.DEFAULT_DOMAIN_PROTOCOL}://{base.lstrip('/')}"
    else:
        base = f"{settings.DEFAULT_DOMAIN_PROTOCOL}://{dom.name}"
    return f"{base}/rvadmin/instagram_oauth_return/"


def _read_twitter_archive_upload(upload):
    if upload is None:
        raise MCPServiceError("validation_error", "Twitter archive file is required.", path="archive")
    declared_size = getattr(upload, "size", None)
    if not isinstance(declared_size, int) or declared_size < 0:
        raise MCPServiceError("validation_error", "Twitter archive size is invalid.", path="archive")
    if declared_size > settings.MCP_MAX_ARCHIVE_BYTES:
        raise MCPServiceError(
            "limit_exceeded",
            "Twitter archive exceeds the configured byte limit.",
            path="archive",
        )
    content = upload.read(settings.MCP_MAX_ARCHIVE_BYTES + 1)
    if len(content) > settings.MCP_MAX_ARCHIVE_BYTES:
        raise MCPServiceError(
            "limit_exceeded",
            "Twitter archive exceeds the configured byte limit.",
            path="archive",
        )
    return content


@login_required
@admin_page
def admin_index(request):

    request.vals["services"] = RVService.objects.filter(domain=request.domain)
    return render(request, "rvadmin/index.html", request.vals)


MODERATION_PAGE_SIZE = 25
MODERATION_STATUSES = (
    ("unmoderated", "Unmoderated"),
    ("held", "Held for moderation"),
    ("moderated", "Moderated"),
    ("all", "All"),
)
MODERATION_DECISIONS = {"public": True, "hidden": False}


@login_required
@admin_page
def moderate(request):
    """Review a page of posts and record a public/hidden decision for each."""
    services = RVService.objects.filter(domain=request.domain).order_by("name")

    service = None
    service_id = request.GET.get("service", "")
    if service_id:
        try:
            service = services.get(id=int(service_id))
        except (ValueError, RVService.DoesNotExist):
            raise Http404("Unknown service")

    status = request.GET.get("status", "unmoderated")
    if status not in dict(MODERATION_STATUSES):
        status = "unmoderated"

    if request.method == "POST":
        decisions = {}
        for key, value in request.POST.items():
            if key.startswith("decision_") and value in MODERATION_DECISIONS:
                try:
                    decisions[int(key[len("decision_"):])] = MODERATION_DECISIONS[value]
                except ValueError:
                    continue

        # A Facebook post still waiting for its files is never listed, so a decision for one
        # can only come from a stale page: it is skipped rather than judged on its caption.
        items = RVItem.objects.filter(domain=request.domain, id__in=decisions)
        saved = 0
        with transaction.atomic():
            waiting = items.filter(AWAITING_ARCHIVE_MEDIA).count()
            for item in items.exclude(AWAITING_ARCHIVE_MEDIA).select_for_update():
                item.moderated = True
                item.public = decisions[item.id]
                item.save(update_fields=["moderated", "public"])
                saved += 1

        messages.success(request, f"Saved {saved} post{'' if saved == 1 else 's'}.")
        if waiting:
            messages.warning(
                request,
                f"Skipped {waiting} Facebook post{'' if waiting == 1 else 's'} still waiting for "
                "media files; they can be moderated once their upload finishes.",
            )
        return HttpResponseRedirect(request.get_full_path())

    # Absent means on; the form sends same_day=0 (then 1 if checked), so the
    # last value wins.
    same_day = request.GET.getlist("same_day", ["1"])[-1] != "0"

    # A Facebook post still waiting for its files would be judged on its caption alone,
    # so it is left out of every list until its media has arrived.
    items = RVItem.objects.filter(domain=request.domain).exclude(AWAITING_ARCHIVE_MEDIA)
    if service is not None:
        items = items.filter(service=service)
    if status == "unmoderated":
        items = items.filter(moderated=False)
    elif status == "held":
        items = items.held_for_moderation()
    elif status == "moderated":
        items = items.filter(moderated=True)
    items = _with_moderation_details(items).order_by("-datetime_created", "-id")

    page_obj = Paginator(items, MODERATION_PAGE_SIZE).get_page(request.GET.get("page"))

    filter_query = request.GET.copy()
    filter_query.pop("page", None)
    filter_query.pop("same_day", None)
    if not same_day:
        filter_query["same_day"] = "0"

    request.vals.update({
        "services": services,
        "service": service,
        "status": status,
        "statuses": MODERATION_STATUSES,
        "same_day": same_day,
        "page_obj": page_obj,
        "filter_query": filter_query.urlencode(),
    })
    if same_day:
        request.vals["day_groups"] = _group_with_same_day_posts(request.domain, list(page_obj))
    return render(request, "rvadmin/moderate.html", request.vals)


def _with_moderation_details(items):
    return items.select_related("service").prefetch_related("rvmedia_set", "rvlink_set")


def _group_with_same_day_posts(domain, page_items):
    """Group a page of filtered posts by day, adding every other post from the
    domain made on those days (any service or state, except Facebook posts still
    waiting for their media) so cross-posted duplicates can be spotted.
    Returns [(day, items)], newest day first."""
    for item in page_items:
        item.is_companion = False

    days = {item.date_created for item in page_items}
    companions = list(
        _with_moderation_details(
            RVItem.objects.filter(domain=domain, date_created__in=days)
            .exclude(id__in=[item.id for item in page_items])
            .exclude(AWAITING_ARCHIVE_MEDIA)
        )
    ) if days else []
    for item in companions:
        item.is_companion = True

    by_day = {}
    for item in page_items + companions:
        by_day.setdefault(item.date_created, []).append(item)
    return [
        (day, sorted(by_day[day], key=lambda item: (item.datetime_created, item.id)))
        for day in sorted(by_day, reverse=True)
    ]


@login_required
@admin_page
@require_POST
def fix_item(request, iid):

    dbitem = get_object_or_404(RVItem, id=iid, domain=request.domain)

    if dbitem.service.type == "instagram":
        (ok, msg) = rvservices.instagram_graph_service.fix_instagram_item(iid)
    elif dbitem.service.type == "rss":
        (ok, msg) = rvservices.rss_service.fix_rss_item(iid)
    elif dbitem.service.type == "twitter":
        (ok, msg) = rvservices.twitter_service.fix_twitter_item(iid)
    else:
        (ok, msg) = (False, "Can't do this for {} yet.".format(dbitem.service.type))

    if ok:
        messages.info(request, "OK")
    else:
        messages.warning(request, msg)

    return _safe_admin_redirect(request)


@login_required
@admin_page
@require_POST
def set_item_status(request, iid):
    """Set one post's visibility and moderation status from its page."""
    visibility = request.POST.get("visibility")
    if visibility not in MODERATION_DECISIONS:
        messages.warning(request, "Choose public or hidden.")
        return _safe_admin_redirect(request)

    with transaction.atomic():
        item = get_object_or_404(
            RVItem.objects.select_for_update(), id=iid, domain=request.domain
        )
        item.public = MODERATION_DECISIONS[visibility]
        item.moderated = request.POST.get("moderated") == "1"
        item.save(update_fields=["public", "moderated"])

    messages.success(request, "Saved.")
    return _safe_admin_redirect(request)


@login_required
@admin_page
@require_POST
def contextualize_item(request, iid):

    dbitem = get_object_or_404(RVItem, id=iid, domain=request.domain)

    link_url = request.POST.get("link", "").strip()
    if not link_url:
        messages.warning(request, "Link is required")
        return _safe_admin_redirect(request)

    # Replace the existing context links only once the new one is saved.
    old_link_ids = list(dbitem.rvlink_set.filter(is_context=True).values_list("id", flat=True))

    (ok, msg) = make_link(link_url, dbitem, is_context=True)

    if ok:
        dbitem.rvlink_set.filter(id__in=old_link_ids).delete()
        messages.info(request, "OK")
    else:
        messages.warning(request, msg)

    return _safe_admin_redirect(request)


@login_required
@admin_page
def instagram_connect(request, iid):

    vals = {}

    if request.method == "POST":

        if iid == "new":
            svc = RVService(name='Instagram Service',  type="instagram", domain=request.domain)
            svc.save()
        else:
            svc = get_object_or_404(RVService, id=int(iid), domain=request.domain)

        request.session['instagram_service_id'] = svc.id
        return HttpResponseRedirect(reverse("instagram_oauth_start"))

    else:
        return render(request,"rvadmin/instagram_connect.html",vals)


@login_required
@admin_page
def instagram_oauth_start(request):
    """Redirect to Instagram authorization (Instagram API with Instagram Login)."""
    service_id = request.session.get("instagram_service_id")
    if not service_id:
        messages.error(request, "No Instagram service in session. Start from Connect again.")
        return HttpResponseRedirect(reverse("admin_index"))

    get_object_or_404(RVService, id=service_id, domain=request.domain, type="instagram")

    state = secrets.token_urlsafe(32)
    request.session["instagram_oauth_state"] = state

    redirect_uri = _instagram_oauth_redirect_uri(request)
    auth_url = rvservices.instagram_oauth.build_authorize_url(
        redirect_uri=redirect_uri,
        state=state,
    )
    return HttpResponseRedirect(auth_url)


@login_required
@admin_page
def instagram_oauth_return(request):
    """OAuth callback: exchange code, store long-lived token on RVService."""
    if request.GET.get("error"):
        messages.error(
            request,
            request.GET.get("error_description", request.GET.get("error")),
        )
        return HttpResponseRedirect(reverse("admin_index"))

    code = request.GET.get("code")
    state = request.GET.get("state")
    if not code or state != request.session.get("instagram_oauth_state"):
        messages.error(request, "Invalid Instagram OAuth response.")
        return HttpResponseRedirect(reverse("admin_index"))

    service_id = request.session.get("instagram_service_id")
    if not service_id:
        messages.error(request, "Session expired. Connect Instagram again.")
        return HttpResponseRedirect(reverse("admin_index"))

    service = get_object_or_404(
        RVService, id=service_id, domain=request.domain, type="instagram"
    )
    redirect_uri = _instagram_oauth_redirect_uri(request)

    try:
        row = rvservices.instagram_oauth.exchange_code_for_short_lived_token(
            code=code, redirect_uri=redirect_uri
        )
        short_token = row["access_token"]
        long_out = rvservices.instagram_graph_service.exchange_short_lived_for_long_lived(
            short_token
        )
        long_token = long_out["access_token"]
        expires_in = int(long_out.get("expires_in", 0))

        me = rvservices.instagram_graph_service.fetch_me(long_token)
        service.config = {
            **service.config,
            "user_id": str(me["id"]),
            "username": me.get("username", "")[:128],
        }
        credentials = {**service.credentials, "access_token": long_token}
        now = timezone.now()
        credentials["last_token_refresh_at"] = now.isoformat()
        if expires_in:
            credentials["token_expires_at"] = (now + timedelta(seconds=expires_in)).isoformat()
        else:
            credentials["token_expires_at"] = None
        service.credentials = credentials
        service.save(update_fields=["config", "credentials"])

        for key in ("instagram_oauth_state", "instagram_service_id"):
            request.session.pop(key, None)

        messages.success(
            request,
            f"Connected Instagram @{service.config.get('username') or service.config.get('user_id')}. Run content update to import media.",
        )
        return HttpResponseRedirect(reverse("admin_index"))
    except Exception as e:
        # A requests error names the URL, and the query string holds the
        # client secret and the token: log the error type, show no details
        log_safe_exception(logger, "Instagram OAuth failed service_id=%s", service.id, exc=e)
        messages.error(request, "Instagram OAuth failed. Connect Instagram again.")
        return HttpResponseRedirect(reverse("admin_index"))

@login_required
@admin_page
def flickr_connect(request, iid):

    vals = {}

    if request.method == "POST":

        if iid == "new":
            svc = RVService(name='Flickr Service', type="flickr", domain=request.domain)
            svc.save()
        else:
            svc = get_object_or_404(RVService,id=int(iid), domain=request.domain)

        if request.domain.alt_domain != '' :
            redirect_uri = '{domain}/rvadmin/flickr_return/?svc={service}'.format(domain=request.domain.alt_domain, service= svc.id)
        else:
            redirect_uri = '{protocol}://{domain}/rvadmin/flickr_return/?svc={service}'.format(protocol = settings.DEFAULT_DOMAIN_PROTOCOL, domain=request.domain.name, service= svc.id)

        f = FlickrAPI(settings.FLICKR_KEY, settings.FLICKR_SECRET, token=None, store_token=False)

        f.get_request_token(oauth_callback=redirect_uri)

        url = f.auth_url(perms='read')

        svc.credentials = {
            **svc.credentials,
            "access_token": f.flickr_oauth.resource_owner_key,
            "token_secret": f.flickr_oauth.resource_owner_secret,
        }

        svc.save()

        return HttpResponseRedirect(url)


    else:
        return render(request, "rvadmin/flickr_connect.html", vals)

@login_required
@admin_page
def flickr_return(request):

    svc_id = request.GET.get("svc","0")

    svc = get_object_or_404(RVService,id=int(svc_id), domain=request.domain)

    token = request.GET["oauth_token"]

    f = FlickrAPI(settings.FLICKR_KEY, settings.FLICKR_SECRET, token=None, store_token=False)

    f.flickr_oauth.resource_owner_key = svc.credentials.get("access_token", "")
    f.flickr_oauth.resource_owner_secret = svc.credentials.get("token_secret", "")
    f.flickr_oauth.requested_permissions = "read"
    verifier = request.GET['oauth_verifier']

    f.get_access_token(verifier)

    token = f.token_cache.token

    svc.config = {
        **svc.config,
        "username": token.username,
        "user_id": token.user_nsid,
    }
    svc.credentials = {
        **svc.credentials,
        "access_token": token.token,
        "token_secret": token.token_secret,
    }
    svc.save(update_fields=["config", "credentials"])

    return HttpResponseRedirect(reverse("admin_index"))

@login_required
@admin_page
def twitter_connect(request, iid):

    svc = get_object_or_404(RVService,id=int(iid), domain=request.domain)

    vals = {}

    if request.method == "POST":
        if request.POST["action"] == "archive":
            try:
                archive = _read_twitter_archive_upload(request.FILES.get("archive"))
                result = import_twitter_archive(svc, archive)
                messages.success(
                    request,
                    "Twitter archive processed: "
                    f"{result['processed_count']} imported, "
                    f"{result['skipped_count']} skipped, {result['failed_count']} failed.",
                )
            except MCPServiceError as exc:
                messages.error(request, exc.message)


        return HttpResponseRedirect(reverse("admin_index"))
    else:
        return render(request,"rvadmin/twitter_connect.html",vals)
