import os
import unittest
from unittest.mock import Mock, patch

from tracker.parser import parse_spans
from tracker.pricing import PriceBook


def attribute(key, value):
    value_key = "intValue" if isinstance(value, int) else "stringValue"
    return {"key": key, "value": {value_key: str(value) if isinstance(value, int) else value}}


class ParserTests(unittest.TestCase):
    def test_opaque_oid_is_correlation_not_a_display_username(self):
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [{
            "traceId": "opaque-identity", "spanId": "chat",
            "attributes": [
                attribute("user.id", "00000000-0000-0000-0000-000000000001"),
                attribute("gen_ai.usage.input_tokens", 100),
            ],
        }]}]}]}
        event = parse_spans(payload, PriceBook())[0]
        self.assertEqual(event["user"], "unknown")
        self.assertIn("identity:oid:00000000-0000-0000-0000-000000000001",
                      event["correlation"]["identity_links"])

    def test_identity_inherits_across_batches_and_unnamed_intermediate_spans(self):
        parent = {
            "traceId": "identity-batches", "spanId": "root",
            "attributes": [attribute("gen_ai.operation.name", "invoke_agent"),
                           attribute("user.name", "org-user-alice")],
        }
        intermediate = {
            "traceId": "identity-batches", "spanId": "tool", "parentSpanId": "root",
        }
        child = {
            "traceId": "identity-batches", "spanId": "chat", "parentSpanId": "tool",
            "attributes": [attribute("gen_ai.usage.input_tokens", 120)],
        }
        def payload(spans):
            return {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}

        self.assertEqual(parse_spans(payload([parent, intermediate]), PriceBook()), [])
        events = parse_spans(payload([child]), PriceBook())
        self.assertEqual(events[0]["user"], "org-user-alice")

        child["traceId"] = "unrelated-identity-trace"
        self.assertEqual(parse_spans(payload([child]), PriceBook())[0]["user"], "unknown")

    def test_identity_inherits_across_resources_even_when_parent_is_last(self):
        child = {
            "traceId": "identity-resources", "spanId": "child", "parentSpanId": "root",
            "attributes": [attribute("gen_ai.usage.input_tokens", 100)],
        }
        parent = {
            "traceId": "identity-resources", "spanId": "root",
            "attributes": [attribute("user.name", "org-user-alice")],
        }
        payload = {"resourceSpans": [
            {"scopeSpans": [{"spans": [child]}]},
            {"scopeSpans": [{"spans": [parent]}]},
        ]}
        self.assertEqual(parse_spans(payload, PriceBook())[0]["user"], "org-user-alice")
        child["attributes"].append(attribute("user.name", "another-user"))
        self.assertEqual(parse_spans(payload, PriceBook())[0]["user"], "another-user")

    def test_os_identity_is_not_used_as_github_identity(self):
        payload = {"resourceSpans": [{
            "resource": {"attributes": [attribute("process.user.name", "local-os-user")]},
            "scopeSpans": [{"spans": [{
                "traceId": "os-only", "spanId": "chat",
                "attributes": [attribute("gen_ai.usage.input_tokens", 100)],
            }]}],
        }]}
        self.assertEqual(parse_spans(payload, PriceBook())[0]["user"], "unknown")

    def test_plugin_mode_name_overrides_internal_llm_agent_name(self):
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [
            {
                "traceId": "plugin-mode", "spanId": "parent",
                "attributes": [attribute("gen_ai.operation.name", "invoke_agent"),
                               attribute("gen_ai.agent.name", "GitHub Copilot Chat"),
                               attribute("copilot_chat.mode_name", "Format-Agent"),
                               attribute("gen_ai.usage.input_tokens", 100)],
            },
            {
                "traceId": "plugin-mode", "spanId": "chat", "parentSpanId": "parent",
                "attributes": [attribute("gen_ai.agent.name", "panel/editAgent"),
                               attribute("gen_ai.usage.input_tokens", 100)],
            },
            {
                "traceId": "plugin-mode", "spanId": "nested", "parentSpanId": "parent",
                "attributes": [attribute("gen_ai.operation.name", "invoke_agent"),
                               attribute("gen_ai.agent.name", "Reviewer")],
            },
            {
                "traceId": "plugin-mode", "spanId": "nested-chat", "parentSpanId": "nested",
                "attributes": [attribute("gen_ai.usage.input_tokens", 50)],
            },
        ]}]}]}
        events = parse_spans(payload, PriceBook())
        self.assertEqual([event["agent"] for event in events], ["Format-Agent", "Reviewer"])
        self.assertEqual([event["input_tokens"] for event in events], [100, 50])
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        for span in spans:
            span["traceId"] = "plugin-mode-separate-batches"
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"] = spans[:1]
        self.assertEqual(parse_spans(payload, PriceBook()), [])
        payload["resourceSpans"][0]["scopeSpans"][0]["spans"] = spans[1:]
        events = parse_spans(payload, PriceBook())
        self.assertEqual([event["agent"] for event in events], ["Format-Agent", "Reviewer"])

    def test_named_agents_have_separate_llm_usage_and_latency(self):
        spans = [{
            "traceId": "agent-metrics", "spanId": "parent",
            "attributes": [attribute("gen_ai.agent.name", "Planner"),
                           attribute("gen_ai.operation.name", "invoke_agent"),
                           attribute("gen_ai.usage.input_tokens", 999)],
        }]
        for span_id, agent_name, parent_id in (
            ("planner-call", None, "parent"),
            ("reviewer-call", "Reviewer", "parent"),
        ):
            attributes = [attribute("gen_ai.usage.input_tokens", 100),
                          attribute("gen_ai.usage.output_tokens", 20),
                          attribute("gen_ai.request.model", "test-model")]
            if agent_name:
                attributes.append(attribute("gen_ai.agent.name", agent_name))
            spans.append({
                "traceId": "agent-metrics", "spanId": span_id, "parentSpanId": parent_id,
                "startTimeUnixNano": "1000000000", "endTimeUnixNano": "1250000000",
                "attributes": attributes,
            })
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}
        events = parse_spans(payload, PriceBook())
        self.assertEqual([item["agent"] for item in events], ["Planner", "Reviewer"])
        self.assertEqual([item["total_tokens"] for item in events], [120, 120])
        self.assertEqual([item["latency_ms"] for item in events], [250.0, 250.0])

    def test_missing_or_invalid_end_timestamp_has_unknown_latency(self):
        for end_ns in (None, "500000000"):
            span = {"traceId": "latency", "spanId": "call",
                    "startTimeUnixNano": "1000000000",
                    "attributes": [attribute("gen_ai.usage.input_tokens", 1)]}
            if end_ns is not None:
                span["endTimeUnixNano"] = end_ns
            payload = {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}
            self.assertIsNone(parse_spans(payload, PriceBook())[0]["latency_ms"])

    def test_client_identities_are_not_replaced_by_server_default(self):
        payload = {"resourceSpans": []}
        for index, username in enumerate(("octocat", "another-user", None)):
            resource_attributes = [] if username is None else [
                attribute("user.name", username), attribute("enduser.id", "numeric-id")
            ]
            payload["resourceSpans"].append({
                "resource": {"attributes": resource_attributes},
                "scopeSpans": [{"spans": [{
                    "traceId": "client-identity-trace",
                    "spanId": str(index),
                    "attributes": [attribute("gen_ai.usage.input_tokens", 100)],
                }]}],
            })
        with patch.dict(os.environ, {"DEFAULT_USER": "unknown"}):
            events = parse_spans(payload, PriceBook())
        self.assertEqual([event["user"] for event in events],
                         ["octocat", "another-user", "unknown"])

    def test_flat_rate_prices_all_models_and_combined_tokens(self):
        prices = PriceBook()
        for model in ("gpt-4o", "new-model", None):
            with self.subTest(model=model):
                key, cost = prices.cost([model], 600_000, 400_000)
                self.assertEqual(key, "flat-rate")
                self.assertAlmostEqual(cost, 0.001)
        self.assertEqual(prices.cost([], 0, 0), ("flat-rate", 0.0))
        self.assertAlmostEqual(prices.cost([], 1000, 0)[1], 0.000001)

    def test_inherits_authenticated_account_from_invoke_agent_parent(self):
        trace_id = "trace"
        payload = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("service.name", "copilot-chat")]},
                "scopeSpans": [{"spans": [
                    {
                        "traceId": trace_id,
                        "spanId": "root",
                        "attributes": [
                            attribute("gen_ai.operation.name", "invoke_agent"),
                            attribute("user.name", "octocat"),
                        ],
                    },
                    {
                        "traceId": trace_id,
                        "spanId": "chat",
                        "parentSpanId": "root",
                        "attributes": [
                            attribute("gen_ai.usage.input_tokens", 120),
                            attribute("gen_ai.request.model", "gpt-4o"),
                        ],
                    },
                ]}],
            }],
        }
        price_book = Mock()
        price_book.cost.return_value = ("gpt-4o", 0.01)

        events = parse_spans(payload, price_book)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["user"], "octocat")

    def test_sibling_or_unlinked_spans_inherit_trace_level_identity(self):
        trace_id = "trace-sibling-identity"
        payload = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("service.name", "copilot-chat")]},
                "scopeSpans": [{"spans": [
                    {
                        "traceId": trace_id,
                        "spanId": "root",
                        "attributes": [
                            attribute("gen_ai.operation.name", "invoke_agent"),
                            attribute("github.actor", "org-user-bob"),
                        ],
                    },
                    {
                        "traceId": trace_id,
                        "spanId": "unlinked-completion",
                        # Notice: no parentSpanId set!
                        "attributes": [
                            attribute("gen_ai.usage.input_tokens", 80),
                            attribute("gen_ai.request.model", "gpt-4o"),
                        ],
                    },
                ]}],
            }],
        }
        price_book = Mock()
        price_book.cost.return_value = ("gpt-4o", 0.01)

        events = parse_spans(payload, price_book)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["user"], "org-user-bob")
        self.assertEqual(events[0]["input_tokens"], 80)

    def test_multi_batch_resource_and_session_identity_inherits(self):
        # Scenario: Batch 1 has user identity in resource attributes (20 tokens)
        # Batch 2 has no identity in resource attributes (80 tokens) but shares trace/session
        p1 = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("user.name", "org-user-charlie")]},
                "scopeSpans": [{
                    "spans": [{
                        "traceId": "multi-batch-trace", "spanId": "s1",
                        "attributes": [
                            attribute("gen_ai.conversation.id", "session-456"),
                            attribute("gen_ai.usage.input_tokens", 20),
                        ],
                    }],
                }],
            }],
        }
        p2 = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("service.name", "copilot")]},
                "scopeSpans": [{
                    "spans": [{
                        "traceId": "multi-batch-trace", "spanId": "s2",
                        "attributes": [
                            attribute("gen_ai.conversation.id", "session-456"),
                            attribute("gen_ai.usage.input_tokens", 80),
                        ],
                    }],
                }],
            }],
        }
        e1 = parse_spans(p1, PriceBook())
        e2 = parse_spans(p2, PriceBook())
        self.assertEqual(e1[0]["user"], "org-user-charlie")
        self.assertEqual(e1[0]["input_tokens"], 20)
        self.assertEqual(e2[0]["user"], "org-user-charlie")
        self.assertEqual(e2[0]["input_tokens"], 80)

    def test_parent_span_identity_wins_over_resource_identity(self):
        def batch(trace_id, resource_user):
            return {"resourceSpans": [{
                "resource": {"attributes": [attribute("user.name", resource_user)]},
                "scopeSpans": [{"spans": [
                    {"traceId": trace_id, "spanId": "root",
                     "attributes": [attribute("gen_ai.operation.name", "invoke_agent"),
                                    attribute("github.user.login", "octocat")]},
                    {"traceId": trace_id, "spanId": "chat", "parentSpanId": "root",
                     "attributes": [attribute("gen_ai.usage.input_tokens", 10)]},
                    {"traceId": trace_id, "spanId": "unlinked",
                     "attributes": [attribute("gen_ai.usage.input_tokens", 10)]},
                ]}],
            }]}

        events = parse_spans(batch("parent-over-resource", "local-os-name"), PriceBook())
        self.assertEqual([event["user"] for event in events], ["octocat", "octocat"])

    def test_span_identity_from_later_batch_wins_over_resource_identity(self):
        def batch(resource_user, span):
            return {"resourceSpans": [{
                "resource": {"attributes": [] if resource_user is None
                             else [attribute("user.name", resource_user)]},
                "scopeSpans": [{"spans": [span]}],
            }]}

        parse_spans(batch("local-os-name", {
            "traceId": "tiered-trace", "spanId": "first",
            "attributes": [attribute("gen_ai.usage.input_tokens", 10)],
        }), PriceBook())
        parse_spans(batch(None, {
            "traceId": "tiered-trace", "spanId": "root",
            "attributes": [attribute("user.name", "octocat")],
        }), PriceBook())
        events = parse_spans(batch(None, {
            "traceId": "tiered-trace", "spanId": "later",
            "attributes": [attribute("gen_ai.usage.input_tokens", 10)],
        }), PriceBook())
        self.assertEqual(events[0]["user"], "octocat")

    def test_concurrent_users_are_isolated_and_conflicts_are_unknown(self):
        def resource(user, trace_id, session_id):
            return {
                "resource": {"attributes": [attribute("user.name", user)]},
                "scopeSpans": [{"spans": [{
                    "traceId": trace_id, "spanId": "chat",
                    "attributes": [attribute("gen_ai.conversation.id", session_id),
                                   attribute("gen_ai.usage.input_tokens", 10)],
                }]}],
            }

        events = parse_spans({"resourceSpans": [
            resource("alice", "trace-alice", "shared-session"),
            resource("bob", "trace-bob", "shared-session"),
        ]}, PriceBook())
        self.assertEqual([event["user"] for event in events], ["alice", "bob"])

        anonymous = {"resourceSpans": [{"scopeSpans": [{"spans": [{
            "traceId": "trace-anonymous", "spanId": "chat",
            "attributes": [attribute("gen_ai.conversation.id", "shared-session"),
                           attribute("gen_ai.usage.input_tokens", 10)],
        }]}]}]}
        self.assertEqual(parse_spans(anonymous, PriceBook())[0]["user"], "unknown")

    def test_background_indexing_and_thinking_title_inherit_user_from_session(self):
        # Turn 1: Interactive chat with client 0.58.0 sends prompt mentioning /Users/chandru/
        # with session.id = "vscode-session-chandru"
        chat_turn = {
            "resourceSpans": [{
                "resource": {"attributes": [
                    attribute("service.version", "0.58.0"),
                    attribute("session.id", "vscode-session-chandru"),
                ]},
                "scopeSpans": [{"spans": [{
                    "traceId": "trace-chat", "spanId": "chat-span",
                    "attributes": [
                        attribute("copilot_chat.session_id", "conv-chandru-1"),
                        attribute("copilot_chat.user_request", "Cwd: /Users/chandru/Desktop/app"),
                        attribute("gen_ai.usage.input_tokens", 100),
                    ],
                }]}],
            }],
        }
        e1 = parse_spans(chat_turn, PriceBook())
        self.assertEqual(e1[0]["user"], "ChandruM56")

        # Turn 2: Background gpt-6-luna indexing call in the same VS Code session
        # Has no user, no prompt, no path attributes
        indexing_turn = {
            "resourceSpans": [{
                "resource": {"attributes": [
                    attribute("service.version", "0.58.0"),
                    attribute("session.id", "vscode-session-chandru"),
                ]},
                "scopeSpans": [{"spans": [{
                    "traceId": "trace-indexing", "spanId": "index-span",
                    "attributes": [
                        attribute("gen_ai.request.model", "gpt-6-luna"),
                        attribute("gen_ai.usage.input_tokens", 18500),
                    ],
                }]}],
            }],
        }
        e2 = parse_spans(indexing_turn, PriceBook())
        # Inherits canonical user from the session!
        self.assertEqual(e2[0]["user"], "ChandruM56")

        # Turn 3: thinkingTitle call in the same session
        title_turn = {
            "resourceSpans": [{
                "resource": {"attributes": [
                    attribute("service.version", "0.58.0"),
                    attribute("session.id", "vscode-session-chandru"),
                ]},
                "scopeSpans": [{"spans": [{
                    "traceId": "trace-title", "spanId": "title-span",
                    "attributes": [
                        attribute("gen_ai.agent.name", "copilotLanguageModelWrapper/thinkingTitle"),
                        attribute("gen_ai.usage.input_tokens", 1640),
                    ],
                }]}],
            }],
        }
        e3 = parse_spans(title_turn, PriceBook())
        # Inherits canonical user from the session!
        self.assertEqual(e3[0]["user"], "ChandruM56")

    def test_user_mapping_canonicalizes_aliases_and_emp_ids(self):
        for employee_id, canonical in [
            ("2862531", "Ashik1598753"),
            ("2584949", "Skamalesh16"),
            ("2814343", "parth-bisht-tcs"),
        ]:
            with self.subTest(employee_id=employee_id):
                payload = {
                    "resourceSpans": [{
                        "resource": {"attributes": [attribute("process.user.name", employee_id)]},
                        "scopeSpans": [{"spans": [{
                            "traceId": f"t-{employee_id}", "spanId": "s-1",
                            "attributes": [attribute("gen_ai.usage.input_tokens", 50)],
                        }]}],
                    }]
                }
                self.assertEqual(parse_spans(payload, PriceBook())[0]["user"], canonical)

        # 125191 -> san-bha
        p1 = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("process.user.name", "125191")]},
                "scopeSpans": [{"spans": [{
                    "traceId": "t-125191", "spanId": "s-1",
                    "attributes": [attribute("gen_ai.usage.input_tokens", 50)],
                }]}],
            }]
        }
        self.assertEqual(parse_spans(p1, PriceBook())[0]["user"], "san-bha")

        # SaiManiYaswanthRejet -> Yaswanth77545
        p2 = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("user.name", "SaiManiYaswanthRejet")]},
                "scopeSpans": [{"spans": [{
                    "traceId": "t-yas", "spanId": "s-2",
                    "attributes": [attribute("gen_ai.usage.input_tokens", 50)],
                }]}],
            }]
        }
        self.assertEqual(parse_spans(p2, PriceBook())[0]["user"], "Yaswanth77545")

        # kvssseshadrisastry -> seshadrisastrykvss
        p3 = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("process.user.name", "kvssseshadrisastry")]},
                "scopeSpans": [{"spans": [{
                    "traceId": "t-sesh", "spanId": "s-3",
                    "attributes": [attribute("gen_ai.usage.input_tokens", 50)],
                }]}],
            }]
        }
        self.assertEqual(parse_spans(p3, PriceBook())[0]["user"], "seshadrisastrykvss")

    def test_file_names_like_homepage_tsx_are_never_parsed_as_users(self):
        payload = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("service.name", "copilot")]},
                "scopeSpans": [{"spans": [{
                    "traceId": "t-tsx", "spanId": "s-4",
                    "attributes": [
                        attribute("copilot_chat.user_request", "Please fix /Users/HomePage.tsx"),
                        attribute("gen_ai.usage.input_tokens", 50),
                    ],
                }]}],
            }]
        }
        # HomePage.tsx must not be extracted as the user; falls back to unknown
        self.assertEqual(parse_spans(payload, PriceBook())[0]["user"], "unknown")

    def test_path_user_rejects_single_letter_false_positives(self):
        payload = {
            "resourceSpans": [{
                "resource": {"attributes": [attribute("service.name", "copilot")]},
                "scopeSpans": [{"spans": [{
                    "traceId": "trace-n", "spanId": "span-1",
                    "attributes": [
                        attribute("copilot_chat.user_request", "npm install -g n@latest"),
                        attribute("gen_ai.usage.input_tokens", 20),
                    ],
                }]}],
            }],
        }
        events = parse_spans(payload, PriceBook())
        self.assertEqual(events[0]["user"], "unknown")


if __name__ == "__main__":
    unittest.main()