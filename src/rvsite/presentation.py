"""Public presentation values derived from explicit configuration only."""

import re
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator


ICON_CHOICES = [
    ("link", "Website"),
    ("twitter", "Twitter"),
    ("instagram", "Instagram"),
    ("flickr", "Flickr"),
    ("mastodon", "Mastodon"),
    ("github", "GitHub"),
    ("blogger", "Blogger"),
    ("tiktok", "TikTok"),
    ("facebook", "Facebook"),
    ("rss", "RSS"),
    ("none", "No icon"),
]

ICON_CLASSES = {
    name: f"fab fa-{name}"
    for name, _ in ICON_CHOICES
    if name not in ("link", "rss", "none")
}
ICON_CLASSES.update(link="fas fa-link", rss="fas fa-rss")


def validate_public_link(url):
    """Allow absolute web URLs without embedded credentials."""
    URLValidator(schemes=["http", "https"])(url)
    if "\\" in url or urlsplit(url).username is not None:
        raise ValidationError("Enter an HTTP or HTTPS URL without credentials.")


def make_public_link(label, url, icon="", rel_me=False):
    if not label or not url:
        return None
    try:
        validate_public_link(url)
    except ValidationError:
        return None
    return {
        "label": label,
        "url": url,
        "icon_class": ICON_CLASSES.get(icon, ""),
        "rel_me": rel_me,
    }


def automatic_source(service):
    """Derive profile URLs only from known provider identity fields."""
    config = service.config
    if not isinstance(config, dict):
        return None
    username = config.get("username")
    if not isinstance(username, str):
        username = ""
    username = username.strip()
    if service.type == "twitter" and re.fullmatch(r"[A-Za-z0-9_]{1,15}", username):
        return f"Twitter @{username}", f"https://twitter.com/{username}", "twitter"
    if service.type == "instagram" and re.fullmatch(r"[A-Za-z0-9_.]{1,30}", username):
        if username not in (".", ".."):
            return f"Instagram @{username}", f"https://www.instagram.com/{username}/", "instagram"
    if service.type == "flickr":
        user_id = config.get("user_id")
        username_is_path = re.fullmatch(r"[A-Za-z0-9_-]{1,128}", username)
        if isinstance(user_id, str) and re.fullmatch(r"[0-9]+@N[0-9]+", user_id):
            label = username if username_is_path else user_id
            return f"Flickr {label}", f"https://www.flickr.com/photos/{user_id}/", "flickr"
        if username_is_path:
            return f"Flickr {username}", f"https://www.flickr.com/photos/{username}/", "flickr"
    return None


def branding_upload_path(instance, filename):
    # Django storage serves these files as media. Ignore user-supplied base names
    # and create a new URL on each replacement to avoid stale cached branding.
    extension = Path(filename).suffix.lower()
    return f"branding/{uuid4().hex}{extension}"
