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

The MCP server also lets you mirror sources that RearVue cannot fetch from itself: services it has no built-in integration for, or platforms that lack a usable API, such as TikTok. (Facebook has a built-in archive import; see [Facebook](#facebook-type--facebook).) The MCP client supplies the posts and their media (for example, from the platform's own data export); RearVue then stores and serves them like any other archive item. Items must belong to a service, and MCP can only create services of the built-in types (`rss`, `twitter`, `flickr`, `instagram`, `facebook`), whose type cannot change later. Create one with `live` set to false so the built-in sync and mirror jobs leave it alone, then follow [the import workflow](docs/MCP.md#import-or-repair-an-item-with-media).

---

## Sites and domains (`RVDomain`)

RearVue picks the site from the HTTP `Host` header (`rearvue.utils.page` / `admin_page`). For each hostname you serve:

1. In Django **admin**, open **RV domains** (app **rvsite**) and add a row.
2. Set **name** to the bare hostname visitors use (e.g. `example.com`), matching `ALLOWED_HOSTS`.
3. Set **alt_domain** (optional) to the full public origin if it differs, e.g. `https://www.example.com`. Flickr and Instagram OAuth callbacks prefer this when set; if the value has no scheme, `DEFAULT_DOMAIN_PROTOCOL` is prepended.
4. Set **owner** to a Django user (typically your superuser).

Wrong or missing **name** / **alt_domain** leads to 404 in `/rvadmin/` or OAuth redirect mismatches.

### Set up the public presentation

Each domain has its own branding, Sources and Links sidebar entries. Configure
them through Django admin (`/admin/`) using a superuser account.

#### 1. Prepare the installation

With the deployment's normal Django settings and Python environment active,
run these commands from the repository root:

```bash
cd src
python manage.py migrate
python manage.py collectstatic --noinput
```

Uploads use Django's configured media storage under `branding/` in `MEDIA_ROOT`.
Serve that directory through `MEDIA_URL`, keep it persistent and include it in
backups. The domain admin form can upload both images in a single request.
The example Nginx configuration allows 12 MiB for that form. Configure any
custom reverse proxy or upstream request limit for at least that aggregate
size, including multipart overhead. See the [deployment guide](deploy/README.md).

The migration adds optional presentation settings to existing domains. Until
you configure them, each domain has generic branding and any sources that can
be derived from its existing services.

#### 2. Configure the domain and branding

1. Open **RVsite → RV domains** in Django admin and select the domain
   you want to configure (or add one following the domain setup above).
2. Set **Display name**, **Blurb** and, optionally, **Poster image** for the
   title, introductory text and About sidebar picture.
3. Upload a **Header image** and/or **Favicon**. Images must be JPEG or PNG,
   at most 5 MiB each and at most 4096 pixels per side. A wide landscape image
   works best for the header; use a square image for the favicon, which also
   supplies the Apple touch icon.
4. Click **Save**. Clear either image to restore its default (a plain header
   or the generic RearVue icon). Replacing or clearing an image changes the
   public reference; storage retains old uploads until an administrator
   removes unreferenced files.

#### 3. Configure Sources

The Sources sidebar automatically includes public profiles for services
belonging to this domain, including inactive and archive-only services.
Twitter and Instagram use their configured usernames, while Flickr uses its
configured NSID (user ID) when valid. RSS feed URLs and other internal
configuration stay private.

To change a service's entry, open **RVsite → RV services**, select the
service for your domain and edit these fields:

| Field | How to use it |
| --- | --- |
| Source label | Override the generated display label, for example `@alice`. |
| Source URL | Enter an explicit public profile or website URL. This supplies a source for services without a known profile, including RSS feeds and Flickr services without a valid NSID. |
| Source icon | Select a platform icon, Website or No icon. Leave blank to use the automatic icon. |
| Source hidden | Tick to suppress the service's entry. |
| Source rel=me | Tick for a link to your own identity profile, such as for Mastodon link verification. |

Save the service. A blank Source label, URL or icon uses the available
automatic value. Use the service's existing feed URL or credentials fields
for ingestion configuration.

To add an account or website independent of any service, return to
**RV domains**, select your domain and scroll to **RV manual sources**.
Choose **Add another RV manual source**, then enter a label, public HTTP(S)
URL, icon, position and optional rel=me. For example:

| Label | URL | Icon | Position | rel=me |
| --- | --- | --- | ---: | --- |
| @alice@example.social | https://example.social/@alice | Mastodon | 10 | Yes |
| My blog | https://blog.example.com/ | Website | 20 | No |

Click **Save** on the domain form. Automatically generated entries appear
first in service-name order, followed by manual entries ordered by position
(lower values first, ties by creation order). An empty Sources section is omitted.

#### 4. Configure Links

On the same domain form, scroll to **RV related links** and choose
**Add another RV related link**. Enter a label, public HTTP(S) URL,
position and optional rel=me for each related site.

For example, add `Personal website` with URL `https://example.com/`
and position `10`. Save the domain. Lower positions appear first, with
ties in creation order. An empty Links section is omitted.

#### 5. Check the result

Open the domain's public homepage. Check the header, favicon, Sources and
Links, and verify any configured hostname alias shows the same settings.
Other domains can be configured independently.

See [xurble.org](https://xurble.org/) for an example RearVue installation.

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

You can upload a newer archive to add missing tweets. RearVue leaves tweets already in this service
unchanged, including edits, links and mirrored media. Tweets still waiting for media stay in the queue.
The summary counts newly imported tweets and tweets already present separately.

After import, `update_content` runs mirroring and link discovery for Twitter items when you skip nothing.

### Facebook (`type = facebook`)

There is no live Facebook API; import is from a **Facebook data download** in JSON format.
Nothing is fetched from Facebook, so private and friends-only posts import like public ones.

1. In Django **admin**, add an **RV service** with **type** `facebook` and the correct **domain**.
2. In Facebook, download your information in **JSON** format (at least *Your Facebook activity › Posts*) and unzip it.
3. Visit `/rvadmin/facebook_connect/<service_id>/`, choose the unzipped folder, tick any extra kinds of post, and press **Import**.

Posts with photos or videos, and memories you commented on, are always imported. Checkboxes add text-only posts,
reposts with or without commentary (shared links, shared posts and memories), and posts cross-posted from other
apps such as Instagram and Twitter. Posts written on other people's profiles or in groups, shares with nothing to
show, and empty check-ins are never imported.

The page sends the posts in batches and then uploads only the photos and videos the selected posts need, one file at
a time in chunks of `ARCHIVE_UPLOAD_CHUNK_BYTES` (768 KiB by default), so it works behind Nginx's default 1 MB body
limit. A post with media stays hidden until all its files arrive. Choosing the folder again resumes an interrupted
upload, and importing a newer download adds new posts: posts already imported are never changed. (A post still
waiting for media is kept hidden if none of its files can be used and it would not be imported as a text post, either
under the boxes ticked when it was imported or under those ticked now; you can still publish it from its item page.)
Shared links get previews from `update_content`. Video posters need FFmpeg, as for MCP media.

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
| Facebook  | ✅ (†)          | ❌           |

\* Full history only if the feed exposes it (pagination).

† From a Facebook data download, uploaded through the admin page or MCP; see [Facebook](#facebook-type--facebook).

Other sources can be aggregated indirectly **via RSS** (e.g. GitHub, Mastodon) if they publish a feed URL.

---

## Model API compatibility

`RVItem.original_links` is the supported property for retrieving an item's
non-context links. The historical misspelling `RVItem.orginal_links` was removed
without a deprecation period because repository code already used the supported
spelling and RearVue has no documented external model API or custom-template
compatibility surface.
