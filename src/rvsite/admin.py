from io import BytesIO

from django import forms
from django.contrib import admin
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import (
    RVDomain,
    RVService,
    RVItem,
    RVMedia,
    RVLink,
    RVManualSource,
    RVRelatedLink,
)


class RVItemAdmin(admin.ModelAdmin):

    list_display = ("id", 'display_title', "service")

    search_fields = ('title',)


class BrandingImageField(forms.ImageField):
    def clean(self, data, initial=None):
        if isinstance(data, UploadedFile) and data.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Upload a JPEG or PNG no larger than 5 MiB.")
        image = super().clean(data, initial)
        if not isinstance(image, UploadedFile):
            return image

        # Decode and re-encode uploads, discarding original metadata and any
        # trailing content. Give the stored image the correct file extension.
        try:
            with Image.open(image) as original:
                if original.format not in ("JPEG", "PNG"):
                    raise forms.ValidationError("Upload a JPEG or PNG image.")
                if max(original.size) > 4096:
                    raise forms.ValidationError("Image dimensions must not exceed 4096 pixels.")
                file_format = original.format
                normalized = ImageOps.exif_transpose(original)
                mode = "RGBA" if file_format == "PNG" else "RGB"
                normalized = normalized.convert(mode)
                normalized.info.clear()
                output = BytesIO()
                normalized.save(output, format=file_format)
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
            raise forms.ValidationError("Upload a valid JPEG or PNG image.") from exc

        if output.tell() > 5 * 1024 * 1024:
            raise forms.ValidationError("The processed image must be no larger than 5 MiB.")
        extension = ".png" if file_format == "PNG" else ".jpg"
        return ContentFile(output.getvalue(), name="branding" + extension)


class RVDomainForm(forms.ModelForm):
    header_image = BrandingImageField(
        required=False, help_text="Optional JPEG or PNG, up to 5 MiB and 4096 pixels per side.",
    )
    favicon = BrandingImageField(
        required=False, help_text="JPEG or PNG for the favicon and Apple touch icon (same limits).",
    )

    class Meta:
        model = RVDomain
        fields = "__all__"


class RVManualSourceInline(admin.TabularInline):
    model = RVManualSource
    extra = 0


class RVRelatedLinkInline(admin.TabularInline):
    model = RVRelatedLink
    extra = 0


@admin.register(RVDomain)
class RVDomainAdmin(admin.ModelAdmin):
    form = RVDomainForm
    inlines = (RVManualSourceInline, RVRelatedLinkInline)


# Register your models here.
admin.site.register(RVService)
admin.site.register(RVItem, RVItemAdmin)
admin.site.register(RVMedia)
admin.site.register(RVLink)
