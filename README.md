# rearvue

A personal social media aggregator / nostalgia engine.

Collates your posts from around the web and brings them home.

Very, very rough and ready.

## HTTPS / TLS (certificate bundle)

On hosts where the Python/OpenSSL default store is missing or stale, outbound HTTPS (RSS, APIs, mirroring) can fail verification.

**Default behavior:** On import, the `rearvue` package sets `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` to [certifi](https://pypi.org/project/certifi/)’s CA bundle **only if** neither variable is already set. Your environment or process manager can override both.

**Production:** Prefer the system trust store or your platform’s documented variables, for example:

```bash
export SSL_CERT_FILE=/path/to/ca-bundle.crt
# optional; requests/urllib3 also honor:
export REQUESTS_CA_BUNDLE="$SSL_CERT_FILE"
```

Do not disable TLS verification in application code; fix the CA configuration instead.

---

## Application configuration (`settings_server`)

Runtime settings live in `src/rearvue/settings_server.py`, which is **not** committed (see `.gitignore`). Create it next to `settings.py` and define at least:

| Variable | Purpose |
|----------|---------|
| `SECRET_KEY` | Django secret key |
| `DEBUG` | `True` / `False` |
| `ALLOWED_HOSTS` | List of hostnames the app answers on |
| `DATABASES` | Django database config; SQLite may use `NAME` with `__BASE_DIR__` (replaced at runtime) |
| `DATA_STORE` | Filesystem root where mirrored media and generated `rss.xml` files are written (must be writable) |
| `LOG_LOCATION` | Path to the rotating log file (non-debug / non-runserver) |
| `STATIC_ROOT`, `MEDIA_ROOT` | Static and media roots for collectstatic / uploads |
| `DEFAULT_DOMAIN_PROTOCOL` | `"http"` or `"https"` — used when building OAuth callback URLs if the site has no `alt_domain` |
| `FLICKR_KEY`, `FLICKR_SECRET` | Flickr API key and secret ([Flickr App Garden](https://www.flickr.com/services/apps/create/)) |
| `INSTAGRAM_KEY`, `INSTAGRAM_SECRET` | Meta app **Instagram App ID** and **Instagram App Secret** from the dashboard (Instagram Login / Business Login) |
| `FEEDS_SERVER` | Required by [django-feed-reader](https://pypi.org/project/django-feed-reader/) for RSS fetching; set per that package’s deployment docs |

Optional overrides (read in `rearvue/settings.py` via `getattr` where noted):

| Variable | Purpose |
|----------|---------|
| `INSTAGRAM_REDIRECT_URI` | Full OAuth redirect URL if it must differ from the auto-built `{protocol}://{host}/rvadmin/instagram_oauth_return/` |
| `INSTAGRAM_GRAPH_API_VERSION` | Default `v22.0` |
| `INSTAGRAM_OAUTH_SCOPES` | Default `instagram_business_basic` |
| `FACEBOOK_ACCESS_TOKEN` | Optional; not used by the current Instagram Login flow |
| `MIRROR_MAX_MEDIA_BYTES` | Largest single file a Flickr, Instagram, RSS, or Twitter mirror will download, in bytes. Default 200 MiB. Downloads are streamed and abandoned once they pass the limit; the item is logged as a mirror failure (`error_type=MediaTooLargeError`) and stays queued, so later runs fail it again until the limit is raised. Separate from `MCP_MAX_MEDIA_BYTES`, which caps MCP uploads |
| `SECURE_SSL_REDIRECT` | Defaults to `True` when `DEBUG` is false |
| `SESSION_COOKIE_SECURE` | Defaults to `True` when `DEBUG` is false |
| `CSRF_COOKIE_SECURE` | Defaults to `True` when `DEBUG` is false |
| `SECURE_HSTS_SECONDS` | Defaults to one year in production and `0` in debug mode |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | Defaults to `True` when `DEBUG` is false |
| `SECURE_HSTS_PRELOAD` | Defaults to `False`; enable only after confirming preload requirements |
| `SECURE_PROXY_SSL_HEADER` | Set for a trusted TLS-terminating proxy, e.g. `("HTTP_X_FORWARDED_PROTO", "https")` |
| `CONN_HEALTH_CHECKS` | Optional health checks for reused persistent connections; leave persistent connections disabled under ASGI |

Install production dependencies from `src/requirements.txt`. Contributors can instead install `src/requirements-dev.txt`, which includes the runtime set plus debugging and security tools. Run migrations from `src/`, create a superuser, and collect static files as usual for Django.

### Optional MCP server

RearVue includes a disabled-by-default authenticated MCP server for normalized archive reads, search, and item writes. It requires the ASGI entry point plus explicit client scopes and domain grants. See [the MCP contract and deployment guide](docs/MCP.md) for security settings, schemas, limits, and examples, and [the production ASGI templates](deploy/README.md) for Cloudflare, Nginx, Gunicorn, and systemd configuration.

The MCP server also lets you mirror sources that RearVue cannot fetch from itself: services it has no built-in integration for, or platforms that lack a usable API, such as TikTok or Facebook. The MCP client supplies the posts and their media (for example, from the platform's own data export); RearVue then stores and serves them like any other archive item. Items must belong to a service, and MCP can only create services of the built-in types (`rss`, `twitter`, `flickr`, `instagram`), whose type cannot change later. Create one with `live` set to false so the built-in sync and mirror jobs leave it alone, then follow [the import workflow](docs/MCP.md#import-or-repair-an-item-with-media).

---

## Sites and domains (`RVDomain`)

RearVue picks the site from the HTTP `Host` header (`rearvue.utils.page` / `admin_page`). For each hostname you serve:

1. In Django **admin**, open **RV domains** (app **rvsite**) and add a row.
2. Set **name** to the bare hostname visitors use (e.g. `example.com`), matching `ALLOWED_HOSTS`.
3. Set **alt_domain** (optional) to the full public origin if it differs, e.g. `https://www.example.com`. Flickr and Instagram OAuth callbacks prefer this when set; if the value has no scheme, `DEFAULT_DOMAIN_PROTOCOL` is prepended.
4. Set **owner** to a Django user (typically your superuser).

Wrong or missing **name** / **alt_domain** leads to 404 in `/rvadmin/` or OAuth redirect mismatches.

### Public presentation

On deployment, run the Django migrations and collect static files as usual.
The shared public layout uses the domain selected by its primary host or alias.
Edit **RV domains** in Django admin to manage its presentation:

- **Header image** and **favicon** are optional public JPEG/PNG uploads. Each
  must be at most 5 MiB and 4096 pixels per side. The favicon also supplies the
  Apple touch icon. Unset images give a plain header and the RearVue icon.
- **RV manual sources** adds public links for services or websites without a
  known profile URL. Choose a label, URL, icon, position and optional `rel=me`.
- **RV related links** manages the Links section. Choose a label, URL, position
  and optional `rel=me`. Lower positions appear first; ties use creation order.

The Sources section is populated from this domain's services, including services
that are inactive or used only for archive imports. Twitter and Instagram use their
configured usernames. Flickr uses its configured NSID (user ID) when valid.
A Flickr display username alone cannot identify the public profile URL. RSS feed URLs and other internal
configuration are never copied into the sidebar. If no profile can be derived,
set the service's **Source URL** in **RV services** to an explicit public URL.
A service's **Source label**, **Source icon**, **Source hidden**, and **Source rel=me**
fields customize its entry. Automatic entries are sorted by service name, followed
by ordered manual sources. Empty Sources and Links sections are omitted.

Uploads use Django's configured media storage under `branding/` in `MEDIA_ROOT`.
Serve this directory through `MEDIA_URL` along with the rest of the site's media,
keep it persistent and include it in backups. Replacing or clearing an image changes
the public reference; storage retains old uploads until an administrator removes
unreferenced files. The Django domain add/change form can upload both images in
one request. The Nginx example sets a 12 MiB body limit for those routes. Configure
any custom reverse proxy or upstream request limit for at least that aggregate
size, including multipart overhead. See [the deployment guide](deploy/README.md).

Existing domains gain these optional fields with empty/default values. There is no
personal presentation seeded by the migration. To restore the former xurble.org
presentation, edit that domain in Django admin and upload its existing header
artwork (`src/rvsite/static/images/header.jpg`) and optional icon. Check its
service-derived Twitter, Instagram and Flickr entries, add manual links as needed
for Mastodon (`https://mastodon.social/@xurble`), GitHub
(`https://github.com/xurble/`), the blog (`https://blog.xurble.org/`),
TikTok (`https://www.tiktok.com/@xurble`) and Facebook
(`https://www.facebook.com/xurble`). Add the Poplar Farm Software
(`https://poplar.farm`), FeedThing (`https://feedthing.net`),
Recast (`https://recastthis.com`) and RearVue
(`https://github.com/xurble/rearvue`) related-site links. The former
Mastodon and related-site links used `rel=me`. All of this configuration
belongs to that domain only.


---

## Admin UIs

- **Public site:** `/` (per `rvsite` URLs).
- **Django admin:** `/admin/` — use this to create and edit `RVDomain`, `RVService`, and content models.
- **Site admin (RearVue):** `/rvadmin/` — intentionally superuser-only; `RVDomain.owner` controls private-content visibility but does not grant administration access. The site admin lists services for the current domain and runs connect flows.

---

## Configuring each service

### Caption trust model

`RVItem.caption` stores HTML from mixed external sources and is always treated as
untrusted. RSS, Twitter archive, and MCP imports sanitize captions when ingesting
them, and public rendering sanitizes them again so historical database rows are
protected without a destructive migration. The display allowlist contains only:

- `<a>` with `href` and `title`, using `http`, `https`, or `mailto`; `target="_blank"`
  is allowed and RearVue adds `rel="noopener noreferrer"`;
- `<br>` line breaks and the safe structural/formatting tags `<p>`, `<strong>`,
  `<em>`, `<code>`, `<pre>`, `<ol>`, `<ul>`, and `<li>`; and
- `<blockquote class="twitter-tweet">` for the archive-generated Twitter embed,
  plus an absolute HTTP(S) `cite` URL used by RSS link discovery.

All other elements and attributes, including scripts, event handlers, SVG/MathML,
styles, and unsafe URL schemes, are removed before the caption is marked safe.

`RVService` rows tie a source to a domain. Choose one of the supported lowercase
**type** values: `rss`, `twitter`, `flickr`, or `instagram`. Provider data is split
between three JSON objects: user-managed `config`, secret `credentials`, and
worker-managed `state`.

### RSS (`type = rss`)

Used for any feed [django-feed-reader](https://pypi.org/project/django-feed-reader/) can poll (blogs, GitHub releases, Mastodon RSS, etc.).

1. In Django **admin**, add **RV services** → choose **domain**, set **type** to `rss`, set **name** as you like.
2. Set **config** to `{"feed_url": "https://example.com/feed.xml"}` using the full feed URL.
3. Ensure **live** is checked when you want `update_content` to crawl it.
4. Run `python manage.py update_content` (or your cron equivalent) so `update_rss` runs; feeds are mirrored when enclosures exist.

Pagination depth depends on the feed itself.

### Twitter (`type = twitter`)

Live Twitter API updates are not implemented; import is via **X/Twitter archive**.

1. In Django **admin**, add **RV services** with **type** `twitter`, the correct
   **domain**, and `{"username": "your-handle"}` in **config** (no `@`).
2. Visit `/rvadmin/twitter_connect/<service_id>/` (the id is the primary key of that `RVService`).
3. Upload the archive **`tweets.js`** file using the “Import Twitter Archive” form (the file should start like `window.YTD.tweets.part0 = ` as produced by the archive).

The “Connect” action in the template is a stub (“Broken :(”).

After import, `update_content` runs mirroring and link discovery for Twitter items when you skip nothing.

### Flickr (`type = flickr`)

1. Configure **FLICKR_KEY** and **FLICKR_SECRET** in `settings_server`.
2. Open `/rvadmin/flickr_connect/new/` (POST “Connect”) to create a service and start OAuth, or open `/rvadmin/flickr_connect/<id>/` for an existing Flickr service.
3. Flickr redirects back to `/rvadmin/flickr_return/?svc=<id>`; callback URL is built from **alt_domain** or `DEFAULT_DOMAIN_PROTOCOL` + **RVDomain.name**. Register the same callback URL in the Flickr app settings if required.
4. After authorization, tokens are stored on the `RVService` row.

### Instagram (`type = instagram`)

Requires a **Business or Creator** Instagram account and a [Meta developer app](https://developers.facebook.com/apps/) with **Instagram** product and **Instagram API with Instagram Login** (Business Login) configured.

1. In the Meta app, add **Valid OAuth Redirect URIs** that match what RearVue will send. Typically that is exactly:
   - `https://<your-host>/rvadmin/instagram_oauth_return/`  
   or, if you use **INSTAGRAM_REDIRECT_URI**, that exact string (no trailing slash mismatch).
2. Set **INSTAGRAM_KEY** and **INSTAGRAM_SECRET** in `settings_server` to the app’s Instagram App ID and Instagram App Secret from the Business Login section of the dashboard.
3. Open `/rvadmin/instagram_connect/new/`, submit **Connect**, complete Instagram login, and return to the site while still logged into Django (same browser session).
4. Tokens and IG user id are stored on the service; run `update_content` to sync. The API returns up to on the order of **10,000** recent media per account; stories are not the same as feed media in the API.

To wipe all Instagram services, items, and mirrored files and start over:

```bash
cd src && python manage.py reset_instagram_graph --confirm
```

---

## Refreshing content (cron)

From the `src/` directory:

```bash
python manage.py update_content
```

Flags: `--skip-rss`, `--skip-twitter`, `--skip-instagram`, `--skip-flickr`, `--skip-cleanup` (skips domain year bounds and per-domain `media/<domain>/rss.xml` generation).

Typical production use: run without skips on a schedule; ensure `DATA_STORE` (and DB) are persistent.

---

## Supported services (summary)

| Service   | Imports archive | Live updates |
|-----------|:---------------:|:------------:|
| Twitter   | ✅              | ❌           |
| Flickr    | ✅              | ✅           |
| RSS       | ✅ (*)          | ✅           |
| Instagram | ✅              | ✅           |

\* Full history only if the feed exposes it (pagination).

Other sources can be aggregated indirectly **via RSS** (e.g. GitHub, Mastodon) if they publish a feed URL.

---

## Model API compatibility

`RVItem.original_links` is the supported property for retrieving an item's
non-context links. The historical misspelling `RVItem.orginal_links` was removed
without a deprecation period because repository code already used the supported
spelling and RearVue has no documented external model API or custom-template
compatibility surface.
