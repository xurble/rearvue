from calendar import monthrange

from django.http import Http404
from django.shortcuts import render, get_object_or_404
from django.http.response import HttpResponsePermanentRedirect
from django.urls import reverse

from dateutil.relativedelta import relativedelta

import datetime

from rearvue.utils import page
from rearvue.utils import sample_of
from rearvue.utils import MONTH_LIST

from .models import RVItem


def _archive_date(year, month=1, day=1):
    try:
        return datetime.date(year, month, day)
    except (ValueError, OverflowError) as exc:
        raise Http404("Invalid archive date") from exc


def _public_items(request):
    """Publicly visible items for the request's domain."""
    return RVItem.objects.publicly_visible().filter(domain=request.domain)


def _viewable_items(request):
    """Items the requester may see: everything for the domain owner, otherwise
    only publicly visible items."""
    if request.user == request.domain.owner:
        return RVItem.objects.filter(domain=request.domain)
    return _public_items(request)


@page
def index(request):

    request.vals["recent"] = list(_public_items(request).order_by("-datetime_created")[:12])

    return render(request, "rvsite/index.html", request.vals)


@page
def summary(request):

    item_list = list(_public_items(request).order_by("-datetime_created")[:12])

    request.vals["recent"] = sample_of(item_list, 6)

    last_year = datetime.datetime.now() - relativedelta(years=1)

    item_list = list(_public_items(request).filter(datetime_created__lt=last_year, mirror_state__gte=1).order_by("-datetime_created")[:12])
    item_list += list(_public_items(request).filter(datetime_created__gt=last_year, mirror_state__gte=1).order_by("datetime_created")[:6])

    request.vals["last_year"] = sample_of(item_list, 6)

    five_years = datetime.datetime.now() - relativedelta(years=5)

    item_list = list(_public_items(request).filter(datetime_created__lt=five_years, mirror_state__gte=1).order_by("-datetime_created")[:12])
    item_list += list(_public_items(request).filter(datetime_created__gt=five_years, mirror_state__gte=1).order_by("datetime_created")[:6])

    request.vals["five_years"] = sample_of(item_list, 6)

    return render(request, "rvsite/summary.html", request.vals)


@page
def show_year(request, year):

    start_date = _archive_date(year)
    end_date = start_date.replace(month=12, day=31)

    items = _viewable_items(request).filter(
        date_created__gte=start_date,
        date_created__lte=end_date,
        mirror_state__gte=1,
    ).order_by("?")

    months = []
    for month in MONTH_LIST:
        mitems = []
        months.append([month, mitems, 0])

    for i in items:
        mlist = months[i.date_created.month][1]
        if len(mlist) < 6 and i.rvmedia_set.count() > 0 and i.thumbnail != "":
            mlist.append(i)
        months[i.date_created.month][2] = months[i.date_created.month][2] + 1

    request.vals["months"] = months
    request.vals["year"] = year

    return render(request, "rvsite/year.html", request.vals)


@page
def show_month(request, year, month):

    start_date = _archive_date(year, month)
    end_date = start_date.replace(day=monthrange(year, month)[1])

    items = list(
        _viewable_items(request).filter(
            date_created__gte=start_date,
            date_created__lte=end_date,
            mirror_state__gte=1,
        ).order_by("datetime_created")
    )

    request.vals["month_name"] = MONTH_LIST[int(month)]

    request.vals["month"] = month
    request.vals["year"] = year
    request.vals["items"] = items
    if end_date < datetime.date.max:
        request.vals["next"] = end_date + datetime.timedelta(days=1)
    if start_date > datetime.date.min:
        request.vals["prev"] = start_date - relativedelta(months=1)

    return render(request, "rvsite/month.html", request.vals)


@page
def show_day(request, year, month, day):

    the_date = _archive_date(year, month, day)
    request.vals["month_name"] = MONTH_LIST[int(month)]

    request.vals["month"] = month
    request.vals["year"] = year
    request.vals["day"] = day


    items = _viewable_items(request).filter(
        date_created=the_date,
        mirror_state__gte=1,
    ).order_by("datetime_created")

    other_items_rs = (
        _viewable_items(request).filter(
            date_created__day=int(day),
            date_created__month=int(month),
            mirror_state__gte=1,
        )
        .exclude(date_created__year=int(year))
    )

    other_items = [o for o in other_items_rs if o.thumbnail != ""]

    request.vals["items"] = items
    request.vals["other_items"] = other_items

    return render(request, "rvsite/day.html", request.vals)


@page
def show_item(request, year, month, day, slug):

    request.vals["month"] = month
    request.vals["year"] = year
    request.vals["day"] = day

    items = _viewable_items(request)
    try:
        item = items.get(slug=slug)
    except RVItem.DoesNotExist:
        legacy_slug = f"post-{slug}"
        item = get_object_or_404(items, slug=legacy_slug)
        if slug != item.slug:
            return HttpResponsePermanentRedirect(
                reverse("show_item", args=[year, month, day, item.slug])
            )

    y, m, d = int(year), int(month), int(day)
    if item.date_created.year != y or item.date_created.month != m or item.date_created.day != d:
        return HttpResponsePermanentRedirect(
            reverse(
                "show_item",
                args=[
                    item.date_created.year,
                    item.date_created.month,
                    item.date_created.day,
                    item.get_slug(),
                ],
            )
        )

    # Set only after the redirect above, so the month in the URL is the item's own month (1 to 12).
    request.vals["month_name"] = MONTH_LIST[m]
    request.vals["item"] = item

    other_items_rs = (
        _viewable_items(request).filter(
            date_created__day=int(day),
            date_created__month=int(month),
            mirror_state__gte=1,
        )
        .exclude(date_created__year=int(year))
    )

    other_items = [o for o in other_items_rs if o.thumbnail != ""]

    request.vals["other_items"] = other_items

    return render(request, "rvsite/item.html", request.vals)
