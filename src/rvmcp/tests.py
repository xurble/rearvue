import json
import threading
import time
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from unittest.mock import patch

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, IntegrityError, OperationalError, close_old_connections, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from starlette.testclient import TestClient

from rvsite.models import RVDomain, RVItem, RVLink, RVMedia, RVService

from .auth import MCPAuthenticationMiddleware, current_client_id
from .destruction import calculate_impact, confirm_delete, preview_delete
from .jobs import (
    JOB_REGISTRY,
    JobExecutionError,
    claim_next_job,
    enqueue_job,
    execute_claimed_job,
    recover_expired_jobs,
    run_one_job,
)
from .models import MCPAuditRecord, MCPClient, MCPIdempotencyRecord, MCPJob
from .server import (
    get_domain,
    get_item,
    get_service,
    item_search,
    list_domains,
    list_services,
)
from .services import (
    MCPServiceError,
    authenticate_token,
    bulk_upsert_items,
    create_item,
    idempotent_result,
    search_items,
    serialize_item,
    update_item,
    upsert_item,
)

ALL_SCOPES = ["domain:owner"]


class MCPTestMixin:
    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_user(username="owner")
        self.domain = RVDomain.objects.create(name="archive.example", owner=user)
        self.other_domain = RVDomain.objects.create(name="private.example", owner=user)
        self.service = RVService.objects.create(
            name="Twitter",
            domain=self.domain,
            type=RVService.Type.TWITTER,
            config={"username": "visible-but-legacy"},
            credentials={"access_token": "must-never-leak"},
            state={"opaque": "must-never-leak"},
        )
        self.other_service = RVService.objects.create(
            name="Private RSS",
            domain=self.other_domain,
            type=RVService.Type.RSS,
            credentials={"secret": "private"},
        )
        self.client = MCPClient(name="agent", scopes=ALL_SCOPES)
        self.token = self.client.rotate_token()
        self.client.full_clean()
        self.client.save()
        self.client.domains.add(self.domain)

    def payload(self, item_id="source-1", **changes):
        payload = {
            "service_id": self.service.id,
            "item_id": item_id,
            "datetime_created": "2025-01-02T03:04:05+00:00",
            "title": "A title",
            "caption": "hello",
            "raw_data": {"source": "payload"},
        }
        payload.update(changes)
        return payload


class MCPClientAuthenticationTests(MCPTestMixin, TestCase):
    def test_authenticates_hashed_token_without_storing_plaintext(self):
        self.assertEqual(authenticate_token(self.token), self.client)
        self.assertNotEqual(self.client.token_hash, self.token)
        self.assertIsNone(authenticate_token(self.token + "wrong"))

    def test_disabled_and_expired_clients_are_rejected(self):
        self.client.enabled = False
        self.client.save(update_fields=["enabled"])
        self.assertIsNone(authenticate_token(self.token))
        self.client.enabled = True
        self.client.expires_at = datetime.now(datetime_timezone.utc) - timedelta(seconds=1)
        self.client.save(update_fields=["enabled", "expires_at"])
        self.assertIsNone(authenticate_token(self.token))


class MCPItemServiceTests(MCPTestMixin, TestCase):
    def test_create_derives_domain_sanitizes_caption_and_bounds_raw_data(self):
        item = create_item(
            self.client,
            self.payload(caption='<script>x()</script><a href="javascript:bad">safe</a>', caption_format="html"),
        )

        self.assertEqual(item.domain, self.domain)
        self.assertNotIn("script", item.caption)
        self.assertNotIn("javascript", item.caption)
        self.assertEqual(item.revision, 1)
        self.assertEqual(json.loads(item.raw_data), {"source": "payload"})
        self.domain.refresh_from_db()
        self.assertEqual((self.domain.min_year, self.domain.max_year), (2025, 2025))
        self.assertEqual(MCPAuditRecord.objects.get().affected_ids, [item.id])

    def test_plain_caption_is_escaped_for_legacy_safe_template(self):
        item = create_item(self.client, self.payload(caption="<b>not html</b>\nnext"))
        self.assertEqual(item.caption, "&lt;b&gt;not html&lt;/b&gt;<br>next")

    def test_html_caption_preserves_documented_safe_formatting(self):
        caption = (
            "<p><strong>Important</strong> <em>note</em></p>"
            "<ol><li><code>first</code></li></ol>"
            "<ul><li><pre>second</pre></li></ul>"
        )

        item = create_item(
            self.client,
            self.payload(caption=caption, caption_format="html"),
        )

        self.assertEqual(item.caption, caption)

    @override_settings(MCP_MAX_RAW_DATA_BYTES=10)
    def test_rejects_oversized_raw_data(self):
        with self.assertRaisesMessage(MCPServiceError, "raw_data exceeds"):
            create_item(self.client, self.payload(raw_data={"long": "value"}))

    def test_unique_external_identity_is_enforced(self):
        create_item(self.client, self.payload())
        with self.assertRaises(MCPServiceError) as caught:
            create_item(self.client, self.payload())
        self.assertEqual(caught.exception.code, "identity_conflict")

    def test_model_wide_revision_and_mcp_conflict_protection(self):
        item = create_item(self.client, self.payload())
        item.title = "Admin edit"
        item.save(update_fields=["title"])
        self.assertEqual(item.revision, 2)

        with self.assertRaises(MCPServiceError) as caught:
            update_item(self.client, item.id, {"title": "stale", "expected_revision": 1})
        self.assertEqual(caught.exception.code, "revision_conflict")
        self.assertEqual(caught.exception.details, {"current_revision": 2})

        updated = update_item(self.client, item.id, {"title": "current", "expected_revision": 2})
        self.assertEqual(updated.revision, 3)
        self.assertEqual(updated.title, "current")

    def test_export_source_models_increment_and_serialize_revisions(self):
        domain_revision = self.domain.revision
        self.domain.blurb = "changed"
        self.domain.save(update_fields=["blurb"])
        self.assertEqual(self.domain.revision, domain_revision + 1)

        service_revision = self.service.revision
        self.service.name = "Renamed"
        self.service.save(update_fields=["name"])
        self.assertEqual(self.service.revision, service_revision + 1)

        item = create_item(self.client, self.payload())
        link = RVLink.objects.create(item=item, url="https://example.com")
        media = RVMedia.objects.create(item=item, media_type=1, original_media="image.jpg")
        link.title = "Changed"
        link.save(update_fields=["title"])
        media.thumbnail = "thumb.jpg"
        media.save(update_fields=["thumbnail"])

        item = RVItem.objects.prefetch_related("rvlink_set", "rvmedia_set").get(pk=item.pk)
        serialized = serialize_item(item, self.client, include_media=True, include_links=True)
        self.assertEqual(serialized["links"][0]["revision"], 2)
        self.assertEqual(serialized["media"][0]["revision"], 2)
        self.assertIn("updated_at", serialized["links"][0])
        self.assertIn("updated_at", serialized["media"][0])

    def test_upsert_is_noop_when_equal_and_requires_revision_to_change(self):
        item = create_item(self.client, self.payload())
        same, created = upsert_item(self.client, self.payload())
        self.assertFalse(created)
        self.assertEqual(same.revision, item.revision)

        with self.assertRaises(MCPServiceError) as caught:
            upsert_item(self.client, self.payload(title="changed"))
        self.assertEqual(caught.exception.code, "expected_revision_required")

    def test_domain_isolation_hides_items_and_services(self):
        hidden = RVItem.objects.create(
            service=self.other_service,
            domain=self.other_domain,
            item_id="hidden",
            date_created=datetime(2024, 1, 1).date(),
            datetime_created=datetime(2024, 1, 1, tzinfo=datetime_timezone.utc),
        )
        result = search_items(self.client)
        self.assertNotIn(hidden.id, [item["id"] for item in result["items"]])
        with self.assertRaises(MCPServiceError) as caught:
            search_items(self.client, {"domain_ids": [self.other_domain.id]})
        self.assertEqual(caught.exception.code, "not_found")

    def test_search_uses_deterministic_cursor_and_filter_binding(self):
        for index in range(3):
            create_item(
                self.client,
                self.payload(
                    item_id=f"item-{index}",
                    datetime_created=f"2025-01-0{index + 1}T00:00:00+00:00",
                    title=f"match {index}",
                ),
            )
        first = search_items(self.client, {"text": "match"}, limit=2)
        second = search_items(self.client, {"text": "match"}, cursor=first["next_cursor"], limit=2)
        ids = [item["id"] for item in first["items"] + second["items"]]
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)
        with self.assertRaises(MCPServiceError) as caught:
            search_items(self.client, {"text": "different"}, cursor=first["next_cursor"], limit=2)
        self.assertEqual(caught.exception.code, "invalid_cursor")

    def test_raw_data_is_available_to_domain_owner_capability(self):
        item = create_item(self.client, self.payload())
        self.assertIn("raw_data", serialize_item(item, self.client))
        self.client.scopes = []
        self.client.save(update_fields=["scopes"])
        self.assertNotIn("raw_data", serialize_item(item, self.client))

    def test_bulk_reports_every_record_and_replays_idempotently(self):
        records = [self.payload("good"), self.payload("bad", service_id=self.other_service.id)]
        first = bulk_upsert_items(self.client, records, "bulk-key")
        second = bulk_upsert_items(self.client, records, "bulk-key")

        self.assertEqual(first, second)
        self.assertEqual(first["submitted_count"], 2)
        self.assertEqual((first["succeeded_count"], first["failed_count"]), (1, 1))
        self.assertEqual([result["index"] for result in first["results"]], [0, 1])
        self.assertEqual(MCPIdempotencyRecord.objects.count(), 1)
        audit = MCPAuditRecord.objects.get(operation="bulk_upsert_items")
        self.assertEqual(audit.outcome, MCPAuditRecord.Outcome.PARTIAL)

        changed = [self.payload("different")]
        with self.assertRaises(MCPServiceError) as caught:
            bulk_upsert_items(self.client, changed, "bulk-key")
        self.assertEqual(caught.exception.code, "idempotency_conflict")

    def test_scope_is_required(self):
        self.client.scopes = []
        self.client.save(update_fields=["scopes"])
        with self.assertRaises(MCPServiceError) as caught:
            create_item(self.client, self.payload())
        self.assertEqual(caught.exception.code, "forbidden")
        failed_audit = MCPAuditRecord.objects.get(operation="create_item")
        self.assertEqual(failed_audit.outcome, MCPAuditRecord.Outcome.FAILURE)
        self.assertEqual(failed_audit.details, {"code": "forbidden"})

    def test_failed_mutation_validation_is_audited_without_payload_content(self):
        payload = self.payload(caption="sensitive caption")
        del payload["datetime_created"]
        with self.assertRaises(MCPServiceError):
            create_item(self.client, payload)

        failed_audit = MCPAuditRecord.objects.get(operation="create_item")
        self.assertEqual(failed_audit.outcome, MCPAuditRecord.Outcome.FAILURE)
        self.assertEqual(
            failed_audit.details,
            {"code": "validation_error", "path": "datetime_created"},
        )
        self.assertNotIn("sensitive", json.dumps(failed_audit.details))

    @override_settings(MCP_MAX_RAW_DATA_BYTES=10)
    def test_failed_singular_mutation_retains_authorized_domain(self):
        with self.assertRaises(MCPServiceError):
            create_item(self.client, self.payload(raw_data={"long": "value"}))
        failed_audit = MCPAuditRecord.objects.get(operation="create_item")
        self.assertEqual(failed_audit.domain, self.domain)
        self.assertEqual(failed_audit.domain_name, self.domain.name)

    def test_upsert_recovers_when_concurrent_writer_wins_identity_race(self):
        from rvmcp import services

        original_create = services._create_item

        def concurrent_winner(client, payload):
            original_create(client, payload)
            raise MCPServiceError("identity_conflict", "simulated concurrent winner")

        with patch("rvmcp.services._create_item", side_effect=concurrent_winner):
            item, created = upsert_item(self.client, self.payload("raced"))

        self.assertFalse(created)
        self.assertEqual(item.item_id, "raced")
        self.assertEqual(RVItem.objects.filter(service=self.service, item_id="raced").count(), 1)
        self.assertEqual(MCPAuditRecord.objects.get().outcome, MCPAuditRecord.Outcome.SUCCESS)

    def test_idempotency_claim_exists_before_callback_side_effects(self):
        callback_calls = []

        def callback():
            callback_calls.append("called")
            self.assertTrue(
                MCPIdempotencyRecord.objects.filter(
                    client=self.client, operation="probe", key="claimed-first"
                ).exists()
            )
            return {"ok": True}

        first = idempotent_result(self.client, "probe", "claimed-first", {"value": 1}, callback)
        second = idempotent_result(self.client, "probe", "claimed-first", {"value": 1}, callback)
        self.assertEqual(first, second)
        self.assertEqual(callback_calls, ["called"])

    def test_all_failed_bulk_audit_retains_single_authorized_domain(self):
        result = bulk_upsert_items(
            self.client,
            [self.payload("invalid", datetime_created="not-a-datetime")],
            "failed-domain",
        )
        self.assertEqual(result["failed_count"], 1)
        failed_audit = MCPAuditRecord.objects.get(operation="bulk_upsert_items")
        self.assertEqual(failed_audit.domain, self.domain)
        self.assertEqual(failed_audit.details["domain_ids"], [self.domain.id])

    def test_read_scopes_are_enforced_for_each_operation_family(self):
        self.client.scopes = []
        self.client.save(update_fields=["scopes"])
        token = current_client_id.set(self.client.id)
        try:
            results = [
                async_to_sync(list_domains)(),
                async_to_sync(get_domain)(self.domain.id),
                async_to_sync(list_services)(),
                async_to_sync(get_service)(self.service.id),
                async_to_sync(item_search)(),
                async_to_sync(get_item)(999),
            ]
        finally:
            current_client_id.reset(token)
        self.assertTrue(all(result["error"]["code"] == "forbidden" for result in results))

    def test_get_operations_do_not_reveal_other_domain_records(self):
        hidden = RVItem.objects.create(
            service=self.other_service,
            domain=self.other_domain,
            item_id="hidden-get",
            date_created=datetime(2024, 1, 1).date(),
            datetime_created=datetime(2024, 1, 1, tzinfo=datetime_timezone.utc),
        )
        token = current_client_id.set(self.client.id)
        try:
            service_result = async_to_sync(get_service)(self.other_service.id)
            item_result = async_to_sync(get_item)(hidden.id)
        finally:
            current_client_id.reset(token)
        self.assertEqual(service_result["error"]["code"], "not_found")
        self.assertEqual(item_result["error"]["code"], "not_found")

    def test_service_tool_never_exposes_legacy_documents(self):
        token = current_client_id.set(self.client.id)
        try:
            result = async_to_sync(get_service)(self.service.id)
        finally:
            current_client_id.reset(token)
        serialized = json.dumps(result)
        self.assertTrue(result["ok"])
        self.assertNotIn("credentials", serialized)
        self.assertNotIn("must-never-leak", serialized)
        self.assertNotIn("visible-but-legacy", serialized)


class MCPAuthenticationMiddlewareTests(MCPTestMixin, TestCase):
    def run_request(self, headers=None, enabled=True, downstream_headers=None):
        messages = []

        async def downstream(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 204,
                    "headers": downstream_headers or [],
                }
            )
            await send({"type": "http.response.body", "body": b""})

        async def execute():
            received = False

            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                messages.append(message)

            middleware = MCPAuthenticationMiddleware(downstream)
            await middleware(
                {"type": "http", "method": "POST", "path": "/", "headers": headers or []},
                receive,
                send,
            )

        with override_settings(MCP_ENABLED=enabled):
            async_to_sync(execute)()
        return messages[0]["status"], dict(messages[0].get("headers", []))

    def test_disabled_server_is_not_discoverable(self):
        status, headers = self.run_request(enabled=False)
        self.assertEqual(status, 404)
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertEqual(headers[b"x-accel-buffering"], b"no")

    def test_requires_bearer_token(self):
        status, headers = self.run_request()
        self.assertEqual(status, 401)
        self.assertIn(b"www-authenticate", headers)
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertEqual(headers[b"x-accel-buffering"], b"no")

    def test_rejects_unlisted_browser_origin(self):
        status, _ = self.run_request(
            headers=[
                (b"authorization", f"Bearer {self.token}".encode()),
                (b"origin", b"https://untrusted.example"),
            ]
        )
        self.assertEqual(status, 403)

    @override_settings(MCP_ALLOWED_ORIGINS=["https://trusted.example"])
    def test_accepts_authenticated_allowed_origin(self):
        status, headers = self.run_request(
            headers=[
                (b"authorization", f"Bearer {self.token}".encode()),
                (b"origin", b"https://trusted.example"),
            ],
            downstream_headers=[
                (b"cache-control", b"public"),
                (b"x-accel-buffering", b"yes"),
            ],
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertEqual(headers[b"x-accel-buffering"], b"no")


class MCPTransportContractTests(MCPTestMixin, TransactionTestCase):
    def test_streamable_http_initializes_and_publishes_versioned_tools(self):
        from rearvue.asgi import application

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
        }
        with TestClient(application) as transport:
            with override_settings(MCP_ENABLED=False):
                self.assertEqual(transport.post("/mcp").status_code, 404)
            initialized = transport.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "RearVue tests", "version": "1"},
                    },
                },
            )
            self.assertEqual(initialized.status_code, 200)
            protocol_version = initialized.json()["result"]["protocolVersion"]
            listed = transport.post(
                "/mcp",
                headers={**headers, "MCP-Protocol-Version": protocol_version},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            discovered = transport.post(
                "/mcp",
                headers={**headers, "MCP-Protocol-Version": protocol_version},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "rearvue_v1_discover", "arguments": {}},
                },
            )

        self.assertEqual(listed.status_code, 200)
        tools = listed.json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        self.assertEqual(
            names,
            {
                "rearvue_v1_discover",
                "rearvue_v1_list_domains",
                "rearvue_v1_get_domain",
                "rearvue_v1_list_services",
                "rearvue_v1_get_service",
                "rearvue_v1_search_items",
                "rearvue_v1_get_item",
                "rearvue_v1_create_item",
                "rearvue_v1_upsert_item",
                "rearvue_v1_update_item",
                "rearvue_v1_bulk_upsert_items",
                "rearvue_v1_list_links",
                "rearvue_v1_get_link",
                "rearvue_v1_create_link",
                "rearvue_v1_update_link",
                "rearvue_v1_list_media",
                "rearvue_v1_get_media",
                "rearvue_v1_create_media",
                "rearvue_v1_update_media",
                "rearvue_v1_begin_media_upload",
                "rearvue_v1_append_media_upload",
                "rearvue_v1_commit_media_upload",
                "rearvue_v1_finalize_item_media",
                "rearvue_v1_create_service",
                "rearvue_v1_update_service",
                "rearvue_v1_list_jobs",
                "rearvue_v1_get_job",
                "rearvue_v1_submit_processing",
                "rearvue_v1_export_json",
                "rearvue_v1_submit_export",
                "rearvue_v1_submit_twitter_archive",
                "rearvue_v1_submit_facebook_archive",
                "rearvue_v1_preview_delete",
                "rearvue_v1_confirm_delete",
            },
        )
        create_schema = next(tool for tool in tools if tool["name"] == "rearvue_v1_create_item")["inputSchema"]
        self.assertEqual(
            set(create_schema["$defs"]["ItemCreateInput"]["required"]),
            {"service_id", "item_id", "datetime_created"},
        )
        self.assertEqual(discovered.status_code, 200)
        structured = discovered.json()["result"]["structuredContent"]
        self.assertEqual(structured["contract_version"], "1.1")
        self.assertEqual(structured["available_scopes"], ["domain:owner"])
        self.assertEqual(structured["limits"]["maximum_request_body_bytes"], 3 * 1024 * 1024)
        self.assertEqual(structured["limits"]["maximum_archive_bytes"], 2 * 1024 * 1024)
        self.assertEqual(structured["limits"]["maximum_export_snapshot_records"], 10_000)
        self.assertEqual(structured["importers"], ["twitter_tweets_js", "facebook_posts_json"])
        self.assertEqual(structured["export_formats"], ["json", "ndjson"])
        self.assertTrue(structured["deletion"]["preview_required"])


class DroppedDatabaseConnection:
    """Stands in for a raw DB connection that the database server has closed."""

    def __init__(self, database):
        self.database = database
        self.closed = False

    def _lost(self, *args, **kwargs):
        raise self.database.OperationalError("Lost connection to database server during query")

    cursor = commit = rollback = _lost

    def close(self):
        self.closed = True


@override_settings(MCP_ENABLED=True, MCP_ALLOWED_HOSTS=["testserver"])
class MCPStaleConnectionTests(MCPTestMixin, TransactionTestCase):
    def rpc(self, transport, headers, request_id, method, params=None):
        response = transport.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def initialize(self, transport, headers):
        result = self.rpc(
            transport,
            headers,
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "RearVue tests", "version": "1"},
            },
        )
        return {**headers, "MCP-Protocol-Version": result["protocolVersion"]}

    def list_domains(self, transport, headers):
        result = self.rpc(transport, headers, 2, "tools/call", {"name": "rearvue_v1_list_domains", "arguments": {}})
        return result["structuredContent"]

    def test_worker_recovers_after_server_closes_idle_connection(self):
        from rearvue.asgi import RearVueASGIApplication, django_application

        from .server import build_application

        # The SDK's session manager runs once per app, so use a fresh production stack.
        application = RearVueASGIApplication(django_application, build_application())

        def drop_worker_connection():
            connection = connections[DEFAULT_DB_ALIAS]
            connection.ensure_connection()
            original = connection.connection
            dropped = DroppedDatabaseConnection(connection.Database)
            connection.connection = dropped
            # In-memory SQLite ignores close(); let the dropped connection be
            # discarded the way a server-backed connection would be.
            connection.is_in_memory_db = lambda: False
            return original, dropped

        def restore_worker_connection(original):
            connection = connections[DEFAULT_DB_ALIAS]
            del connection.is_in_memory_db
            original.close()

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
        }
        with TestClient(application) as transport:
            # Requests share one long-lived executor thread, as in a production worker.
            on_worker = transport.portal.call
            on_worker(sync_to_async(connections[DEFAULT_DB_ALIAS].ensure_connection, thread_sensitive=True))
            session_headers = self.initialize(transport, headers)
            self.assertTrue(self.list_domains(transport, session_headers)["ok"])

            original, dropped = on_worker(sync_to_async(drop_worker_connection, thread_sensitive=True))
            self.addCleanup(on_worker, sync_to_async(restore_worker_connection, thread_sensitive=True), original)
            try:
                missing = transport.post("/mcp", headers={"Accept": headers["Accept"]}, json={})
                invalid = transport.post(
                    "/mcp",
                    headers={**headers, "Authorization": "Bearer rvmcp_unknown_secret"},
                    json={},
                )
                session_headers = self.initialize(transport, headers)
                listed = self.rpc(transport, session_headers, 3, "tools/list")
                domains = self.list_domains(transport, session_headers)
            finally:
                self.doCleanups()

        self.assertTrue(dropped.closed)
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(invalid.status_code, 401)
        self.assertIn("rearvue_v1_list_domains", {tool["name"] for tool in listed["tools"]})
        self.assertEqual(domains["ok"], True)
        self.assertEqual([domain["id"] for domain in domains["domains"]], [self.domain.id])


class MCPJobTests(MCPTestMixin, TestCase):
    def test_registry_rejects_arbitrary_execution_targets_and_other_domains(self):
        with self.assertRaisesMessage(ValueError, "Unsupported"):
            enqueue_job(self.client, self.domain, "os.system", {"command": "whoami"})
        with self.assertRaisesMessage(ValueError, "not granted"):
            enqueue_job(self.client, self.other_domain, "domain_metadata_refresh")

    def test_worker_claims_and_completes_registered_job(self):
        job = enqueue_job(self.client, self.domain, "domain_metadata_refresh")

        self.assertTrue(run_one_job("test-worker"))

        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(job.attempt_count, 1)
        self.assertEqual(job.progress_current, 1)
        self.assertEqual(job.progress_total, 1)
        self.assertEqual(job.result, {"ok": True, "domain_id": self.domain.id, "refreshed": True})
        self.assertEqual(job.lease_token, "")

    def test_claim_is_atomic_and_returns_each_job_once(self):
        job = enqueue_job(self.client, self.domain, "domain_metadata_refresh")
        first = claim_next_job("worker-one")
        second = claim_next_job("worker-two")
        self.assertEqual(first.id, job.id)
        self.assertIsNone(second)

    @override_settings(MCP_JOB_RETRY_BASE_SECONDS=0)
    def test_retry_is_bounded_and_records_sanitized_failures(self):
        calls = []

        def failing(job, report):
            calls.append(job.attempt_count)
            raise JobExecutionError("safe failure", retryable=True, code="temporary")

        JOB_REGISTRY["test_failure"] = failing
        try:
            job = MCPJob.objects.create(
                client=self.client,
                domain=self.domain,
                operation="test_failure",
                max_attempts=2,
            )
            self.assertTrue(run_one_job("worker"))
            self.assertTrue(run_one_job("worker"))
        finally:
            JOB_REGISTRY.pop("test_failure", None)

        job.refresh_from_db()
        self.assertEqual(calls, [1, 2])
        self.assertEqual(job.status, MCPJob.Status.FAILED)
        self.assertEqual(len(job.failures), 2)
        self.assertEqual(job.result["error"]["code"], "temporary")

    def test_expired_lease_is_recovered_or_terminal_after_attempt_limit(self):
        expired = timezone.now() - timedelta(seconds=1)
        retryable = MCPJob.objects.create(
            client=self.client,
            domain=self.domain,
            operation="domain_metadata_refresh",
            status=MCPJob.Status.RUNNING,
            attempt_count=1,
            max_attempts=2,
            leased_until=expired,
            lease_owner="dead-worker",
            lease_token="dead-token",
        )
        exhausted = MCPJob.objects.create(
            client=self.client,
            domain=self.domain,
            operation="domain_metadata_refresh",
            status=MCPJob.Status.RUNNING,
            attempt_count=2,
            max_attempts=2,
            leased_until=expired,
            lease_owner="dead-worker",
            lease_token="dead-token-2",
        )

        self.assertEqual(recover_expired_jobs(), (1, 1))
        retryable.refresh_from_db()
        exhausted.refresh_from_db()
        self.assertEqual(retryable.status, MCPJob.Status.QUEUED)
        self.assertEqual(exhausted.status, MCPJob.Status.FAILED)
        self.assertEqual(exhausted.result["error"]["code"], "lease_expired")

    def test_worker_rejects_jobs_after_client_authorization_is_revoked(self):
        original_revision = self.domain.revision
        disabled = enqueue_job(self.client, self.domain, "domain_metadata_refresh")
        self.client.enabled = False
        self.client.save(update_fields=["enabled"])

        self.assertTrue(run_one_job("disabled-client-worker"))
        disabled.refresh_from_db()
        self.domain.refresh_from_db()
        self.assertEqual(disabled.status, MCPJob.Status.FAILED)
        self.assertEqual(disabled.result["error"]["code"], "authorization_revoked")
        self.assertEqual(self.domain.revision, original_revision)

        self.client.enabled = True
        self.client.save(update_fields=["enabled"])
        ungranted = enqueue_job(self.client, self.domain, "domain_metadata_refresh")
        self.client.domains.remove(self.domain)

        self.assertTrue(run_one_job("ungranted-client-worker"))
        ungranted.refresh_from_db()
        self.domain.refresh_from_db()
        self.assertEqual(ungranted.status, MCPJob.Status.FAILED)
        self.assertEqual(ungranted.result["error"]["code"], "authorization_revoked")
        self.assertEqual(self.domain.revision, original_revision)

    def test_worker_rejects_jobs_after_owner_scope_is_revoked(self):
        job = enqueue_job(self.client, self.domain, "domain_metadata_refresh")
        self.client.scopes = []
        self.client.save(update_fields=["scopes"])

        self.assertTrue(run_one_job("scope-revoked-worker"))

        job.refresh_from_db()
        self.assertEqual(job.status, MCPJob.Status.FAILED)
        self.assertEqual(job.result["error"]["code"], "authorization_revoked")

    def test_management_command_once_does_not_poll_forever(self):
        enqueue_job(self.client, self.domain, "domain_metadata_refresh")
        call_command("run_mcp_jobs", once=True, worker_id="command-test")
        self.assertEqual(MCPJob.objects.get().status, MCPJob.Status.SUCCEEDED)


class MCPConcurrencyTests(MCPTestMixin, TransactionTestCase):
    reset_sequences = True

    def run_concurrently(self, callback):
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                results.append(callback())
            except Exception as exc:  # captured for assertion in the main test thread
                errors.append(exc)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        return results

    def test_same_key_concurrent_requests_execute_callback_once(self):
        callback_calls = []
        callback_lock = threading.Lock()

        def request():
            client = MCPClient.objects.get(pk=self.client.pk)

            def callback():
                with callback_lock:
                    callback_calls.append("called")
                return {"ok": True, "winner": "stable"}

            return idempotent_result(
                client,
                "concurrent_probe",
                "same-key",
                {"value": 1},
                callback,
            )

        results = self.run_concurrently(request)
        self.assertEqual(results, [{"ok": True, "winner": "stable"}] * 2)
        self.assertEqual(callback_calls, ["called"])
        self.assertEqual(
            MCPIdempotencyRecord.objects.filter(operation="concurrent_probe", key="same-key").count(),
            1,
        )

    @override_settings(MCP_JOB_LEASE_SECONDS=5)
    def test_independent_lease_renewal_prevents_slow_job_reclaim(self):
        observed = {}

        def slow_handler(job, report):
            initial_heartbeat = job.heartbeat_at
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                current = MCPJob.objects.get(pk=job.pk)
                if current.heartbeat_at > initial_heartbeat:
                    break
                time.sleep(0.01)
            else:
                self.fail(
                    "Lease renewer did not heartbeat while the handler was blocked"
                )
            observed["second_claim"] = claim_next_job(
                "second-worker",
                now=job.leased_until + timedelta(microseconds=1),
            )
            return {"slow": True}

        JOB_REGISTRY["test_slow_handler"] = slow_handler
        try:
            job = MCPJob.objects.create(
                client=self.client,
                domain=self.domain,
                operation="test_slow_handler",
            )
            claimed = claim_next_job("first-worker")
            with patch("rvmcp.jobs._lease_renewal_interval", return_value=0.01):
                execute_claimed_job(claimed)
        finally:
            JOB_REGISTRY.pop("test_slow_handler", None)

        job.refresh_from_db()
        self.assertIsNone(observed["second_claim"])
        self.assertEqual(job.status, MCPJob.Status.SUCCEEDED)
        self.assertEqual(job.attempt_count, 1)

    def test_confirm_delete_blocks_new_dependents_after_impact_is_locked(self):
        item = RVItem.objects.create(
            service=self.service,
            domain=self.domain,
            item_id="delete-race",
            date_created="2025-01-01",
            datetime_created="2025-01-01T00:00:00Z",
        )
        preview = preview_delete(self.client, self.domain.id, "items", [item.id])
        locked = threading.Event()
        writer_started = threading.Event()
        writer_done = threading.Event()
        writer_succeeded = []

        def writer():
            close_old_connections()
            try:
                locked.wait(timeout=5)
                writer_started.set()
                RVLink.objects.create(item_id=item.id, url="https://example.com/race")
                writer_succeeded.append(True)
            except (IntegrityError, OperationalError):
                pass
            finally:
                writer_done.set()
                close_old_connections()

        thread = threading.Thread(target=writer)
        thread.start()

        def pause_after_lock(domain_id, selector, *, lock=False):
            impact = calculate_impact(domain_id, selector, lock=lock)
            if lock:
                locked.set()
                self.assertTrue(writer_started.wait(timeout=5))
                time.sleep(0.1)
                self.assertEqual(writer_succeeded, [])
            return impact

        with patch("rvmcp.destruction.calculate_impact", side_effect=pause_after_lock):
            confirm_delete(self.client, preview["id"], preview["confirmation_token"])

        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(writer_succeeded, [])
        self.assertFalse(RVItem.objects.filter(pk=item.id).exists())

    def test_concurrent_upserts_create_one_identity_and_share_winner(self):
        payload = self.payload("concurrent-item")

        def request():
            client = MCPClient.objects.get(pk=self.client.pk)
            item, created = upsert_item(client, payload)
            return item.id, created

        results = self.run_concurrently(request)
        self.assertEqual(sorted(created for _, created in results), [False, True])
        self.assertEqual(len({item_id for item_id, _ in results}), 1)
        self.assertEqual(
            RVItem.objects.filter(service=self.service, item_id="concurrent-item").count(),
            1,
        )
