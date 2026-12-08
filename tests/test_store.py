import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from tracker.db import sqlite_url
from tracker.store import UsageStore
from tracker.parser import parse_spans, span_contexts
from tracker.pricing import PriceBook
from tests.test_parser import attribute


def event(key, username, input_tokens):
    return {
        "key": key,
        "date": "2026-10-09",
        "user": username,
        "agent": "copilot-chat",
        "model": "test-model",
        "input_tokens": input_tokens,
        "output_tokens": 10,
        "cost": 0.01,
        "priced": True,
    }


class UsageStoreTests(unittest.TestCase):
    def test_workspace_query_subdivides_partial_results_and_reads_all_telemetry(self):
        from scripts.reconcile_workspace import query_records

        partial = Mock()
        partial.json.return_value = {"error": {"code": "PartialError"}, "tables": []}
        complete = Mock()
        complete.json.return_value = {
            "tables": [{"columns": [{"name": "message"}], "rows": [["gen_ai_span_context"]]}]
        }
        with patch("scripts.reconcile_workspace.subprocess.run",
                   return_value=Mock(stdout="test-token")), patch(
                       "scripts.reconcile_workspace.requests.post",
                       side_effect=[partial, complete, complete]) as post:
            rows = query_records("test-app", datetime(2026, 11, 26, tzinfo=timezone.utc),
                                 datetime(2026, 11, 26, 1, tzinfo=timezone.utc))
        self.assertEqual(len(rows), 2)
        self.assertEqual(post.call_count, 3)
        query = post.call_args_list[0].kwargs["json"]["query"]
        self.assertIn("union traces, dependencies, requests", query)
        self.assertNotIn("user", query)

    def test_workspace_query_rejects_incomplete_one_second_interval(self):
        from scripts.reconcile_workspace import query_records

        response = Mock()
        response.json.return_value = {"error": {"code": "PartialError"}, "tables": []}
        with patch("scripts.reconcile_workspace.subprocess.run",
                   return_value=Mock(stdout="test-token")), patch(
                       "scripts.reconcile_workspace.requests.post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "partial"):
                query_records("test-app", datetime(2026, 11, 26, tzinfo=timezone.utc),
                              datetime(2026, 11, 26, 0, 0, 1, tzinfo=timezone.utc))

    def test_wrapper_duplicate_reconciles_across_batches_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            wrapper = event("duplicate:wrapper", "alice", 77005)
            wrapper.update(agent="copilotLanguageModelWrapper", model="claude-opus-4-6",
                           timestamp="2026-10-09T06:00:00.050+00:00", latency_ms=71080)
            provider = event("duplicate:provider", "alice", 77005)
            provider.update(agent="copilot", model="Azure Anthro/claude-opus-4-6",
                            timestamp="2026-10-09T06:00:00+00:00", latency_ms=71210)
            store.add_events([wrapper, wrapper])
            store.add_events([provider])
            self.assertEqual(store.event_count(), 1)
            self.assertEqual(store.get_events()[0]["key"], provider["key"])
            self.assertEqual(store.get_events()[0]["duplicate_keys"], [wrapper["key"]])
            self.assertEqual(store.summary()[0]["total_tokens"], 77015)
            self.assertEqual(UsageStore(sqlite_url(directory)).get_events(), store.get_events())
            self.assertEqual(len(store.ledger()[0]), 2)
            self.assertEqual(store.delete_user("alice"), 2)
            self.assertEqual(UsageStore(sqlite_url(directory)).event_count(), 0)

    def test_instances_sharing_a_database_see_each_others_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = UsageStore(sqlite_url(directory))
            self.assertEqual(reader.summary(), [])
            writer = UsageStore(sqlite_url(directory))
            writer.add_events([event("a", "alice", 100)])
            self.assertEqual([r["user"] for r in reader.summary()], ["alice"])
            writer.delete_user("alice")
            self.assertEqual(reader.event_count(), 0)

    def test_identical_tokens_do_not_merge_people_calls_or_ambiguous_wrappers(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            wrapper = event("wrapper", "alice", 100)
            wrapper.update(agent="copilotLanguageModelWrapper",
                           timestamp="2026-10-09T06:00:00+00:00", latency_ms=1000)
            other_user = dict(wrapper, key="bob", user="bob", agent="copilot")
            later = dict(wrapper, key="later", agent="copilot",
                         timestamp="2026-10-09T06:00:02+00:00")
            store.add_events([wrapper, other_user, later])
            self.assertEqual(store.event_count(), 3)
            store.add_events([dict(wrapper, key="provider1", agent="copilot"),
                              dict(wrapper, key="provider2", agent="copilot")])
            self.assertEqual(store.event_count(), 5)

    def test_late_identity_only_span_repairs_oid_calls_and_conflicts_on_replay(self):
        def batch(trace, span, attributes):
            return {"resourceSpans": [{"scopeSpans": [{"spans": [{
                "traceId": trace, "spanId": span, "attributes": attributes,
            }]}]}]}

        anonymous = batch("anonymous-oid", "chat", [
            attribute("user.oid", "account-123"),
            attribute("gen_ai.usage.input_tokens", 100),
        ])
        known = batch("authenticated-oid", "root", [
            attribute("enduser.oid", "account-123"), attribute("user.name", "alice"),
        ])
        unrelated = batch("unrelated-oid", "chat", [
            attribute("gen_ai.usage.input_tokens", 100),
        ])
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            for payload in (anonymous, unrelated):
                store.add_events(parse_spans(payload, PriceBook()), span_contexts(payload))
            store = UsageStore(sqlite_url(directory))
            self.assertEqual([e["user"] for e in store.get_events()], ["unknown", "unknown"])
            self.assertEqual(store.add_events([], span_contexts(known)), 0)
            self.assertEqual([e["user"] for e in store.get_events()], ["alice", "unknown"])
            self.assertEqual(UsageStore(sqlite_url(directory)).get_events(), store.get_events())
            conflicting = batch("conflicting-oid", "root", [
                attribute("oid", "account-123"), attribute("user.name", "bob"),
            ])
            store.add_events([], span_contexts(conflicting))
            self.assertEqual([e["user"] for e in store.get_events()], ["unknown", "unknown"])
            self.assertEqual(UsageStore(sqlite_url(directory)).get_events(), store.get_events())

    def test_workspace_replay_is_idempotent_and_reports_unrepairable_legacy_rows(self):
        from scripts.reconcile_workspace import replay_records

        call = event("export-call", "unknown", 100)
        context = {"key": call["key"], "span_user": None, "resource_user": None,
                   "identity_links": ["identity:oid:export-oid"], "call_links": []}
        call["correlation"] = context
        root = dict(context, key="export-root", span_user="alice")
        rows = [
            {"message": "gen_ai_usage_record", "customDimensions": {"record": json.dumps(call)}},
            {"message": "gen_ai_span_context", "customDimensions": {"record": json.dumps(root)}},
            {"message": "gen_ai_agent_call", "customDimensions": {"user": "unknown"}},
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            result = replay_records(store, rows)
            self.assertEqual(result["raw_events_added"], 1)
            self.assertEqual(result["legacy_rows_without_replay_record"], 1)
            self.assertEqual(result["unknown_calls_remaining"], 0)
            self.assertEqual(store.get_events()[0]["user"], "alice")
            self.assertEqual(replay_records(store, rows)["raw_events_added"], 0)

    def test_timing_match_requires_nested_spans_starting_within_two_seconds(self):
        for gap, expected in ((2.0, 1), (2.001, 2)):
            with self.subTest(gap=gap), tempfile.TemporaryDirectory() as directory:
                store = UsageStore(sqlite_url(directory))
                provider = event("provider", "alice", 100)
                provider.update(agent="copilot", timestamp="2026-10-09T06:00:00+00:00",
                                latency_ms=10_000)
                wrapper = dict(provider, key="wrapper", agent="copilotLanguageModelWrapper",
                               timestamp=f"2026-10-09T06:00:0{gap:.3f}+00:00",
                               latency_ms=4000)
                store.add_events([wrapper, provider])
                self.assertEqual(store.event_count(), expected)

    def test_request_match_preserves_named_agent_and_repairs_unknown_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            wrapper = event("request:wrapper", "alice", 100)
            wrapper.update(agent="Reviewer", correlation={
                "key": wrapper["key"], "span_agent": "copilotLanguageModelWrapper",
                "span_user": "alice", "identity_links": [],
                "call_links": ["request:gen_ai.response.id:req-123"],
            })
            provider = event("request:provider", "unknown", 100)
            provider.update(agent="Reviewer", correlation={
                "key": provider["key"], "span_user": None, "identity_links": [],
                "call_links": ["request:gen_ai.response.id:req-123"],
            })
            store.add_events([provider, wrapper])
            self.assertEqual(store.event_count(), 1)
            self.assertEqual(store.get_events()[0]["user"], "alice")
            self.assertEqual(store.get_events()[0]["agent"], "Reviewer")

    def test_daily_call_times_use_event_timestamps_and_survive_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            first = event("first", "alice", 100)
            first["timestamp"] = "2026-10-09T12:00:00+05:30"
            last = event("last", "alice", 200)
            last["timestamp"] = "2026-10-09T08:00:00+00:00"
            legacy = event("legacy", "alice", 50)
            store.add_events([last, legacy, first])
            row = store.summary()[0]
            self.assertEqual(row["first_seen"], "2026-10-09T06:30:00+00:00")
            self.assertEqual(row["last_seen"], "2026-10-09T08:00:00+00:00")
            self.assertEqual(row["requests"], 3)
            self.assertEqual(row["total_tokens"], 380)
            self.assertEqual(UsageStore(sqlite_url(directory)).summary(), [row])

    def test_legacy_events_do_not_invent_call_times(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            store.add_events([event("legacy", "alice", 100)])
            row = store.summary()[0]
            self.assertIsNone(row["first_seen"])
            self.assertIsNone(row["last_seen"])

    def test_agent_totals_latency_and_legacy_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            planner = event("planner", "alice", 100)
            planner.update(agent="Planner", latency_ms=250.0)
            reviewer = event("reviewer", "alice", 200)
            reviewer.update(agent="Reviewer", latency_ms=500.0)
            legacy = event("legacy", "alice", 50)
            legacy.update(agent="Planner")
            self.assertEqual(store.add_events([planner, reviewer, legacy]), 3)
            self.assertEqual(store.add_events([planner]), 0)
            rows = {row["agent"]: row for row in store.summary()}
            self.assertEqual(rows["Planner"]["total_tokens"], 170)
            self.assertEqual(rows["Planner"]["latency_ms_avg"], 250.0)
            self.assertEqual(rows["Reviewer"]["total_tokens"], 210)
            self.assertEqual(rows["Reviewer"]["latency_ms_avg"], 500.0)
            self.assertEqual(UsageStore(sqlite_url(directory)).summary(), store.summary())

    def test_delete_user_rebuilds_ledger_and_summaries(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            events = [
                event("alice-1", "alice", 100),
                event("alice-2", "alice", 200),
                event("alice-other", "alice2", 300),
                event("bob-1", "bob", 400),
            ]
            self.assertEqual(store.add_events(events), 4)

            self.assertEqual(store.delete_user("alice"), 2)
            self.assertEqual({row["user"] for row in store.summary()}, {"alice2", "bob"})
            self.assertEqual([e["user"] for e in store.ledger()[0]], ["alice2", "bob"])
            self.assertEqual(store.daily_totals()[0]["input_tokens"], 700)

            reloaded = UsageStore(sqlite_url(directory))
            self.assertEqual({row["user"] for row in reloaded.summary()}, {"alice2", "bob"})

    def test_delete_user_returns_zero_when_user_has_no_events(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            store.add_events([event("bob-1", "bob", 100)])

            self.assertEqual(store.delete_user("alice"), 0)
            self.assertEqual({row["user"] for row in store.summary()}, {"bob"})

    def test_get_events_returns_all_individual_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            e1 = event("call-1", "alice", 100)
            e2 = event("call-2", "bob", 200)
            store.add_events([e1, e2])

            events = store.get_events()
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["key"], "call-1")
            self.assertEqual(events[1]["key"], "call-2")

            # Check survival across store reload
            reloaded = UsageStore(sqlite_url(directory))
            self.assertEqual(len(reloaded.get_events()), 2)

    def test_store_normalizes_aliases_and_merges_duplicates_on_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            # Both 125191 and san-bha refer to the same user
            e1 = event("call-emp", "125191", 100)
            e2 = event("call-git", "san-bha", 200)
            store.add_events([e1, e2])

            summary = store.summary()
            # Must merge into a single row under "san-bha"
            self.assertEqual(len(summary), 1)
            self.assertEqual(summary[0]["user"], "san-bha")
            self.assertEqual(summary[0]["requests"], 2)
            self.assertEqual(summary[0]["input_tokens"], 300)

            # Check that replaying from events.jsonl also consolidates
            reloaded = UsageStore(sqlite_url(directory))
            rel_summary = reloaded.summary()
            self.assertEqual(len(rel_summary), 1)
            self.assertEqual(rel_summary[0]["user"], "san-bha")
            self.assertEqual(rel_summary[0]["requests"], 2)

    def test_assigned_user_repairs_legacy_unknowns_in_the_same_session(self):
        def legacy(key, session):
            return {**event(key, "unknown", 10),
                    "span_attributes": {"gen_ai.agent.name": "XtabProvider"},
                    "resource_attributes": {"session.id": session, "process.user.name": "K"}}

        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            store.add_events([legacy("t1:a", "s1"), legacy("t2:b", "s1"),
                              legacy("t3:c", "s2")])
            self.assertEqual(store.assign_users({"t1:a": "125191", "missing": "x"}), 1)
            users = {e["key"]: e["user"] for e in UsageStore(sqlite_url(directory)).get_events()}
        self.assertEqual(users, {"t1:a": "san-bha", "t2:b": "san-bha", "t3:c": "unknown"})

    def test_workspace_attributions_require_a_single_batch_or_ip_user(self):
        from scripts.reconcile_workspace import attributions_from_export

        assignments, ambiguous = attributions_from_export([
            {"ClientIP": "10.0.0.1", "batch_users": '["125191"]', "ip_users": '["bob"]',
             "keys": '["a", "b"]'},
            {"ClientIP": "10.0.0.2", "batch_users": "", "ip_users": '["carol"]', "keys": '["c"]'},
            {"ClientIP": "10.0.0.3", "batch_users": "", "ip_users": '["dan", "erin"]',
             "keys": '["d"]'},
            {"ClientIP": "0.0.0.0", "batch_users": "", "ip_users": '["frank"]', "keys": '["f"]'},
        ])
        self.assertEqual(assignments, {"a": "san-bha", "b": "san-bha", "c": "carol"})
        self.assertEqual([g["candidates"] for g in ambiguous], [["dan", "erin"], []])

    def test_only_new_identity_evidence_is_retained(self):
        payload = {"resourceSpans": [{
            "resource": {"attributes": [attribute("user.name", "alice")]},
            "scopeSpans": [{"spans": [
                {"traceId": "t", "spanId": "a"}, {"traceId": "t", "spanId": "b"},
                {"traceId": "u", "spanId": "c"},
            ]}],
        }]}
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            novel = store.novel_contexts(span_contexts(payload))
            self.assertEqual([c["key"] for c in novel], ["t:a", "u:c"])
            store.add_events([], novel)
            self.assertEqual(store.novel_contexts(span_contexts(payload)), [])


if __name__ == "__main__":
    unittest.main()