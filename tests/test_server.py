import asyncio
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from tracker import server
from tracker.db import sqlite_url
from tracker.store import UsageStore
from tracker.telemetry import AgentTelemetry
from tracker.teams import TEAM_NAMES
from tests.test_store import event


class AgentTelemetryTests(unittest.TestCase):
    def test_receiver_retains_late_identity_and_does_not_reexport_duplicate_usage(self):
        from tests.test_parser import attribute

        def request(spans):
            return Mock(headers={"content-type": "application/json"}, body=AsyncMock(
                return_value=json.dumps({"resourceSpans": [
                    {"scopeSpans": [{"spans": spans}]}
                ]}).encode()
            ))

        child = {"traceId": "late-server-user", "spanId": "chat", "parentSpanId": "root",
                 "attributes": [attribute("gen_ai.usage.input_tokens", 100)]}
        parent = {"traceId": "late-server-user", "spanId": "root",
                  "attributes": [attribute("user.name", "alice")]}
        with tempfile.TemporaryDirectory() as directory:
            usage_store = UsageStore(sqlite_url(directory))
            with patch.object(server, "store", usage_store), patch.object(server, "log") as log:
                asyncio.run(server.traces(request([child, child])))
                self.assertEqual(usage_store.get_events()[0]["user"], "unknown")
                asyncio.run(server.traces(request([parent])))
                self.assertEqual(usage_store.get_events()[0]["user"], "alice")
                asyncio.run(server.traces(request([child])))
            messages = [call.args[0] for call in log.info.call_args_list]
            self.assertEqual(messages.count("gen_ai_usage_record"), 1)
            self.assertEqual(messages.count("gen_ai_agent_call"), 1)
            self.assertEqual(UsageStore(sqlite_url(directory)).get_events()[0]["user"], "alice")

    def test_sdk_exports_agent_metrics_through_protobuf_receiver(self):
        batches = []

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                batches.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        collector = HTTPServer(("127.0.0.1", 0), Receiver)
        worker = threading.Thread(target=collector.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(collector.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(collector.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            usage_store = UsageStore(sqlite_url(directory))
            with patch.object(server, "store", usage_store):
                endpoint = f"http://127.0.0.1:{collector.server_port}/v1/traces"
                with AgentTelemetry(endpoint=endpoint) as telemetry:
                    for name in ("Planner", "Reviewer"):
                        with telemetry.llm_call(name, "test-model", "alice") as span:
                            span.set_attribute("gen_ai.usage.input_tokens", 100)
                            span.set_attribute("gen_ai.usage.output_tokens", 20)
                            span.set_attribute("gen_ai.response.model", "resolved-model")
                    self.assertTrue(telemetry.flush())
                self.assertEqual(len(batches), 1)
                request = Mock(
                    headers={"content-type": "application/x-protobuf"},
                    body=AsyncMock(return_value=batches[0]),
                )
                response = asyncio.run(server.traces(request))
                self.assertEqual(response.status_code, 200)
                rows = server.usage()["rows"]
                self.assertEqual([row["agent"] for row in rows], ["Planner", "Reviewer"])
                for row in rows:
                    self.assertEqual(row["user"], "alice")
                    self.assertEqual(row["model"], "resolved-model")
                    self.assertEqual(row["input_tokens"], 100)
                    self.assertEqual(row["output_tokens"], 20)
                    self.assertEqual(row["total_tokens"], 120)
                    self.assertIsNotNone(row["first_seen"])
                    self.assertEqual(row["first_seen"], row["last_seen"])
                    self.assertGreaterEqual(row["latency_ms_avg"], 0)
                    self.assertAlmostEqual(row["cost"], 0.00000012)
                self.assertNotIn("events", server.usage())
                payload = server.activity_events()
                self.assertEqual(payload["total"], 2)
                events = payload["events"]
                self.assertEqual(len(events), 2)
                self.assertEqual(events[0]["agent"], "Planner")
                self.assertEqual(events[1]["agent"], "Reviewer")
                asyncio.run(server.traces(request))
                self.assertEqual(usage_store.summary(), rows)

    def test_empty_agent_name_is_rejected(self):
        with AgentTelemetry() as telemetry:
            with self.assertRaises(ValueError):
                with telemetry.llm_call(" ", "test-model"):
                    self.fail("An unnamed agent must not produce a span")


class DeleteUserUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_store = server.store
        server.store = UsageStore(sqlite_url(self.temp_dir.name))

    def tearDown(self):
        server.store = self.original_store
        self.temp_dir.cleanup()

    def test_delete_requires_separate_configured_bearer_token(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(HTTPException) as error:
                server.delete_user_usage("alice", "Bearer secret")
        self.assertEqual(error.exception.status_code, 503)

        with patch.dict(os.environ, {"USER_DATA_DELETE_TOKEN": "admin-secret"}):
            with self.assertRaises(HTTPException) as error:
                server.delete_user_usage("alice", "Bearer wrong-secret")
            self.assertEqual(error.exception.status_code, 401)

            result = server.delete_user_usage("alice", "Bearer admin-secret")
        self.assertEqual(result, {"user": "alice", "deleted_events": 0})


class TeamUsageApiTests(unittest.TestCase):
    def test_events_endpoint_returns_all_events_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            usage_store = UsageStore(sqlite_url(directory))
            usage_store.add_events([event(f"k{i}", "alice", 1) for i in range(10_001)])
            with patch.object(server, "store", usage_store):
                payload = server.activity_events()
        self.assertEqual(payload["total"], 10_001)
        self.assertEqual(len(payload["events"]), 10_001)

    def test_usage_includes_stable_canonical_demo_memberships(self):
        with tempfile.TemporaryDirectory() as directory:
            usage_store = UsageStore(sqlite_url(directory))
            usage_store.add_events([
                event("alias", "2860041", 100),
                event("canonical", "eswarasai-25", 200),
                event("unknown", "unknown", 50),
            ])
            with patch.object(server, "store", usage_store):
                payload = server.usage()
                self.assertEqual(payload["teams"]["names"], list(TEAM_NAMES))
                self.assertTrue(payload["teams"]["demo"])
                self.assertEqual(list(payload["teams"]["assignments"]), ["eswarasai-25"])
                self.assertEqual(server.usage()["teams"], payload["teams"])


class UsageHttpApiTests(unittest.TestCase):
    def test_typed_endpoints_serve_reconciled_data_from_the_database(self):
        from fastapi.testclient import TestClient

        today = server.datetime.now(server.DAILY_TZ).date().isoformat()
        with tempfile.TemporaryDirectory() as directory:
            usage_store = UsageStore(sqlite_url(directory))
            calls = [dict(event(f"k{i}", "alice", 100), date=today, latency_ms=10.0)
                     for i in range(3)]
            calls.append(dict(event("old", "bob", 50), date="2020-01-01"))
            usage_store.add_events(calls)
            with patch.object(server, "store", usage_store):
                client = TestClient(server.app)
                totals = client.get("/api/v1/usage/daily-totals", params={"days": 7}).json()
                page = client.get("/api/v1/events", params={"limit": 2}).json()
                usage = client.get("/api/v1/usage", params={"days": 7}).json()
                invalid = client.get("/api/v1/events", params={"days": 0})
                health = client.get("/api/v1/health").json()

        self.assertEqual(totals["rows"], [{
            "date": today, "requests": 3, "input_tokens": 300, "output_tokens": 30,
            "total_tokens": 330, "cost": 0.03,
        }])
        self.assertEqual(page["total"], 4)
        self.assertEqual([e["key"] for e in page["events"]], ["k2", "old"])
        self.assertEqual(page["events"][0]["duplicate_keys"], [])
        self.assertEqual([(r["user"], r["requests"], r["latency_ms_avg"]) for r in usage["rows"]],
                         [("alice", 3, 10.0)])
        self.assertEqual(list(usage["teams"]["assignments"]), ["alice", "bob"])
        self.assertEqual(invalid.status_code, 422)
        self.assertTrue(health["ok"])


if __name__ == "__main__":
    unittest.main()
