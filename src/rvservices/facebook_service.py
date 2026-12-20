import logging

from rearvue import utils
from rvservices.results import (
    OPERATIONAL_EXCEPTIONS,
    OperationResult,
    claim_provider_item,
    log_safe_exception,
    publish_provider_item,
)
from rvsite.models import RVItem, RVLink

logger = logging.getLogger(__name__)


def find_facebook_links(specific_item=None):
    """Add previews to links shared in imported Facebook posts, then finish those items.

    Archive imports leave link shares at ``mirror_state`` 1 with a bare link. A link whose
    preview cannot be fetched (old shares often point at dead pages) stays bare, and the
    item still advances, so a dead page is not retried on every run.
    """
    if specific_item is not None:
        queue = [specific_item]
    else:
        queue = RVItem.objects.filter(
            mirror_state=1,
            service__type="facebook",
            service__live=True,
        )[:100]

    result = OperationResult()
    for candidate in queue:
        # Fetch previews without a transaction, then publish only if the item is unchanged.
        item, claim = claim_provider_item(candidate)
        if item is None:
            continue
        try:
            previews = []
            for link in item.rvlink_set.filter(is_context=False, title=""):
                preview, _message = utils.preview_link(link.url, item)
                if preview is not None and len(preview.url) <= 512:
                    previews.append((link.pk, preview))

            with publish_provider_item(claim) as current:
                if current is None:
                    continue
                for link_id, preview in previews:
                    RVLink.objects.filter(pk=link_id, item=current).update(
                        url=preview.url,
                        title=preview.title[:512],
                        description=preview.description,
                        image=preview.image[:512],
                    )
                current.mirror_state = 2
                current.save(update_fields=["mirror_state"])
            result += OperationResult(processed=1)
        except OPERATIONAL_EXCEPTIONS as exc:
            log_safe_exception(
                logger,
                "Facebook link discovery failed service_id=%s item_id=%s",
                item.service_id,
                item.id,
                exc=exc,
            )
            result += OperationResult(failed=1)
    return result
