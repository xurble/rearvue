import datetime
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.urls import reverse
from django.utils.safestring import mark_safe
from django.utils.text import slugify

from .captions import sanitize_caption_html


class RevisionedModel(models.Model):
    revision = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        is_update = self.pk is not None and not self._state.adding
        if is_update:
            self.revision = models.F("revision") + 1
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"revision", "updated_at"}

        super().save(*args, **kwargs)

        if is_update:
            self.refresh_from_db(fields=("revision", "updated_at"))


class RVDomain(RevisionedModel):
    name = models.CharField(max_length=32, unique=True)
    alt_domain = models.CharField(max_length=128, blank=True, default='', db_index=True)

    min_year = models.IntegerField(default=0)
    max_year = models.IntegerField(default=0)

    owner = models.ForeignKey(User, on_delete=models.CASCADE)

    display_name = models.CharField(max_length=128, default='RearVue')
    poster_image = models.ForeignKey('RVItem', null=True, blank=True, on_delete=models.SET_NULL)

    blurb = models.TextField(null=True, blank=True, default='')

    last_updated = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return "%s - %s" % (self.name, self.display_name)

    @property
    def public_origin(self):
        alt_domain = self.alt_domain.strip().rstrip("/")
        if alt_domain and urlparse(alt_domain).scheme in ("http", "https"):
            return alt_domain
        host = alt_domain or self.name
        return f"{settings.DEFAULT_DOMAIN_PROTOCOL}://{host}"


class RVService(RevisionedModel):

    class Type(models.TextChoices):
        RSS = "rss", "RSS"
        TWITTER = "twitter", "Twitter archive"
        FLICKR = "flickr", "Flickr"
        INSTAGRAM = "instagram", "Instagram"
        FACEBOOK = "facebook", "Facebook archive"

    name = models.CharField(max_length=512)
    domain = models.ForeignKey(RVDomain, on_delete=models.CASCADE)
    type = models.CharField(max_length=128, choices=Type.choices)
    last_checked = models.DateTimeField(default=datetime.datetime(2015, 1, 10, 17, 26, 51, 977260))  # old date makes it get checked right away
    live = models.BooleanField(default=True)
    hide_unmoderated = models.BooleanField(default=False)
    config = models.JSONField(blank=True, default=dict)
    credentials = models.JSONField(blank=True, default=dict)
    state = models.JSONField(blank=True, default=dict)

    def __str__(self):

        return "%s (%s) %s" % (self.name, self.type, self.config.get("username", ""))


# Not yet moderated, from a service whose owner wants posts held until reviewed.
HELD_FOR_MODERATION = models.Q(moderated=False, service__hide_unmoderated=True)

# A Facebook archive post whose media is still being uploaded. Facebook posts are
# mostly friends-only, so none of a post is shown before its files arrive.
AWAITING_ARCHIVE_MEDIA = models.Q(service__type="facebook", mirror_state=0)


class RVItemQuerySet(models.QuerySet):

    def held_for_moderation(self):
        """Items kept off the public site until a moderator decides on them."""
        return self.filter(HELD_FOR_MODERATION)

    def publicly_visible(self):
        """Items the public site may list, show or export.

        An item is publicly visible when it is ``public`` and not held for
        moderation, i.e. a moderator has reviewed it or its service does not
        require moderation, and is not a Facebook archive post still waiting for its
        media. This is evaluated at query time so toggling
        ``RVService.hide_unmoderated`` takes effect immediately without
        rewriting items.
        """
        return self.filter(~HELD_FOR_MODERATION, ~AWAITING_ARCHIVE_MEDIA, public=True)


class RVItem(RevisionedModel):

    objects = RVItemQuerySet.as_manager()

    service = models.ForeignKey(RVService, on_delete=models.CASCADE)
    domain = models.ForeignKey(RVDomain, on_delete=models.CASCADE)

    slug = models.SlugField(null=True, blank=True, db_index=True)

    item_id = models.CharField(max_length=128, db_index=True)

    date_retrieved = models.DateTimeField(auto_now_add=True)
    date_created = models.DateField(db_index=True)
    datetime_created = models.DateTimeField(db_index=True)

    remote_url = models.CharField(max_length=512, blank=True, default='')

    title = models.CharField(max_length=512, blank=True, default='')
    caption = models.TextField(blank=True, default='')

    public = models.BooleanField(default=True)

    raw_data = models.TextField(blank=True, default='')

    mirror_state = models.IntegerField(default=0)
    mcp_media_completed = models.BooleanField(default=False)

    moderated = models.BooleanField(default=False)
    edited = models.BooleanField(default=False)

    class Meta:
        ordering = ("-id", )
        constraints = [
            models.UniqueConstraint(
                fields=("service", "item_id"),
                name="rvitem_service_item_id_unique",
            ),
        ]
        indexes = [
            models.Index(fields=("domain", "datetime_created", "id"), name="rvitem_domain_created_idx"),
            models.Index(fields=("domain", "service", "datetime_created"), name="rvitem_domain_service_idx"),
            models.Index(fields=("domain", "public", "moderated"), name="rvitem_domain_visibility_idx"),
        ]

    def __str__(self):
        return "%s - %s (%d)" % (self.display_title, self.service.name, self.mirror_state)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)

        if not self.slug:

            if self.title == '':
                base_title = f"post-{self.id}"
            else:
                base_title = self.title

            base_title = slugify(base_title)
            base_title = base_title[:47]
            slug = base_title

            ct = 1
            while RVItem.objects.filter(slug=slug).count() > 0:
                ct += 1
                slug = f"{base_title}-{ct}"

            type(self).objects.filter(pk=self.pk).update(slug=slug)
            self.slug = slug

    def get_slug(self):
        if not self.slug:
            self.save()
        return self.slug

    @property
    def is_held_for_moderation(self):
        """Mirrors ``HELD_FOR_MODERATION`` for a single loaded item."""
        return not self.moderated and self.service.hide_unmoderated

    @property
    def is_awaiting_archive_media(self):
        """Mirrors ``AWAITING_ARCHIVE_MEDIA`` for a single loaded item."""
        return self.service.type == "facebook" and self.mirror_state == 0

    @property
    def is_publicly_visible(self):
        """Mirrors ``RVItemQuerySet.publicly_visible`` for a single loaded item."""
        return self.public and not self.is_held_for_moderation and not self.is_awaiting_archive_media

    @property
    def display_title(self):
        if self.title != "":
            return self.title
        else:
            return str(self.date_created)

    @property
    def display_caption(self) -> str:
        caption = self.caption
        if (
            self.service.type == "twitter"
            and self.date_created < datetime.date(year=2009, month=1, day=1)
            and caption
        ):
            first_character = f"{caption[0]}".lower()
            if first_character == f"{caption[0]}" and first_character in "abcdefghijklmnopqrstuvwxyz":
                caption = f"@{self.service.config.get('username', '')} {caption}"
        return mark_safe(sanitize_caption_html(caption))

    @property
    def first_character(self):
        if self.title != "":
            return self.title[0]
        elif self.caption != "":
            return self.caption[0]
        else:
            return "📖"

    @property
    def date_created_display(self):
        return "{} {} {}".format(self.date_created.day, self.created_month_name, self.date_created.year)

    @property
    def created_month_name(self):
        from rearvue.utils import MONTH_LIST
        return MONTH_LIST[int(self.date_created.month)]

    @property
    def thumbnail_url(self):
        media = self.rvmedia_set.first()
        return media.thumbnail_url if media else ""

    @property
    def thumbnail(self):
        media = self.rvmedia_set.first()
        return media.thumbnail if media else ""

    @property
    def media_type(self):
        m = self.rvmedia_set.first()
        return m.media_type if m else 0

    @property
    def primary_media_url(self):
        media = self.rvmedia_set.first()
        return media.primary_media_url if media else ""

    @property
    def primary_media(self):
        m = self.rvmedia_set.first()
        return m.primary_media if m else ""

    @property
    def original_media_url(self):
        media = self.rvmedia_set.first()
        return media.original_media_url if media else ""

    @property
    def original_media(self):
        m = self.rvmedia_set.first()
        return m.original_media if m else ""

    @property
    def original_links(self):
        return self.rvlink_set.filter(is_context=False)

    @property
    def context_links(self):
        return self.rvlink_set.filter(is_context=True)

    @property
    def media_list(self):
        """Every media item, videos first, each group in the order it was stored."""
        return sorted(
            self.rvmedia_set.all(),
            key=lambda m: (m.media_type not in (2, 3), m.pk),
        )


class RVLink(RevisionedModel):

    item = models.ForeignKey(RVItem, on_delete=models.CASCADE)

    url = models.CharField(max_length=512)
    title = models.CharField(max_length=512, blank=True, default='')
    description = models.TextField(blank=True, default='')
    image = models.CharField(max_length=512, blank=True, default='')
    is_context = models.BooleanField(default=False)

    def make_image_path(self, file_type):

        if "?" in file_type:
            file_type = file_type.split("?")[0]

        self.image = "media/%s/%d/%02d/%02d/%s_%d_link.%s" % (
                                    self.item.domain.name,
                                    self.item.date_created.year,
                                    self.item.date_created.month,
                                    self.item.date_created.day,
                                    self.item.service.type,
                                    self.id,
                                    file_type
                                )
        return self.image


class RVMedia(RevisionedModel):

    item = models.ForeignKey(RVItem, on_delete=models.CASCADE)

    original_media = models.CharField(max_length=256, blank=True, default='')

    primary_media = models.CharField(max_length=256, blank=True, default='')
    media_type = models.IntegerField(default=0, choices=((0, "None"), (1, "Image"), (2, "Video"), (3, "Autoplaying Video")))
    thumbnail = models.CharField(max_length=256, blank=True, default='')
    mcp_attachment_key = models.CharField(max_length=128, null=True, blank=True)
    mcp_content_sha256 = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("item", "mcp_attachment_key"),
                name="rvmedia_item_mcp_attachment_key_unique",
            ),
        ]

    def _archive_media_url(self, stored_path, variant):
        if not stored_path:
            return ""
        if self.mcp_content_sha256:
            return reverse("archive_media", args=(self.pk, variant))
        return "/" + stored_path

    @property
    def thumbnail_url(self):
        return self._archive_media_url(self.thumbnail, "thumbnail")

    @property
    def primary_media_url(self):
        return self._archive_media_url(self.primary_media, "primary")

    @property
    def original_media_url(self):
        return self._archive_media_url(self.original_media, "original")

    @property
    def medium(self) -> str:
        if self.media_type in [1, 3]:
            return "image"
        elif self.media_type == 2:
            return "video"
        else:
            return "unknown"

    @property
    def mime_type(self) -> str:
        ext = self.original_media.rsplit(".", 1)[-1].lower() if "." in self.original_media else ""
        if self.media_type == 1:
            return {
                "jpg": "image/jpeg",
                "jpeg": "image/jpeg",
                "png": "image/png",
                "webp": "image/webp",
                "gif": "image/gif",
            }.get(ext, "image/unknown")
        elif self.media_type in [2, 3]:
            return "video/mp4" if ext == "mp4" else "video/unknown"
        else:
            return "unknown"

    def make_original_path(self, file_type):
        file_type = self._safe_file_type(file_type)

        self.original_media = "media/%s/%d/%02d/%02d/%s_%d_o.%s" % (
                                            self.item.domain.name,
                                            self.item.date_created.year,
                                            self.item.date_created.month,
                                            self.item.date_created.day,
                                            self.item.service.type,
                                            self.id,
                                            file_type
                                        )
        return self.original_media

    def make_primary_path(self, file_type):
        file_type = self._safe_file_type(file_type)

        self.primary_media = "media/%s/%d/%02d/%02d/%s_%d_p.%s" % (
                                            self.item.domain.name,
                                            self.item.date_created.year,
                                            self.item.date_created.month,
                                            self.item.date_created.day,
                                            self.item.service.type,
                                            self.id,
                                            file_type
                                        )
        return self.primary_media

    def make_thumbnail_path(self, file_type):
        file_type = self._safe_file_type(file_type)

        self.thumbnail = "media/%s/%d/%02d/%02d/%s_%d_t.%s" % (
                                            self.item.domain.name,
                                            self.item.date_created.year,
                                            self.item.date_created.month,
                                            self.item.date_created.day,
                                            self.item.service.type,
                                            self.id,
                                            file_type
                                        )
        return self.thumbnail

    @staticmethod
    def _safe_file_type(file_type):
        if not isinstance(file_type, str):
            raise ValueError("Media file type must be a string")
        normalized = file_type.split("?", 1)[0].lower()
        if (
            not normalized
            or len(normalized) > 10
            or not normalized.isascii()
            or not normalized.isalnum()
        ):
            raise ValueError("Media file type must be a short ASCII alphanumeric extension")
        return normalized
