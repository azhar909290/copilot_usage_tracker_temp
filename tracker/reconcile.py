"""Reconcile usage against retained, content-free span identity evidence."""
from collections import defaultdict
from datetime import datetime

from tracker.user_mapping import normalize_user


def reconcile(events: list[dict], contexts: list[dict]) -> list[dict]:
    identities = defaultdict(lambda: defaultdict(set))
    by_key = {c["key"]: c for c in contexts}
    for context in contexts:
        for tier, field in ((2, "span_user"), (1, "resource_user")):
            user = normalize_user(context.get(field))
            if user:
                for link in context.get("identity_links", []):
                    identities[link][tier].add(user)

    resolved = []
    for raw in events:
        event = dict(raw)
        context = by_key.get(event["key"], event.get("correlation", {}))
        if context:
            event["correlation"] = context
            direct = normalize_user(context.get("span_user"))
            parent = context.get("parent_key")
            visited = set()
            while not direct and parent and parent not in visited:
                visited.add(parent)
                ancestor = by_key.get(parent, {})
                direct = normalize_user(ancestor.get("span_user"))
                parent = ancestor.get("parent_key")
            user = direct
            for tier in (2, 1):
                if user:
                    break
                if tier == 1:
                    user = normalize_user(context.get("resource_user"))
                    if user:
                        break
                candidates = set()
                for link in context.get("identity_links", []):
                    candidates.update(identities[link][tier])
                if len(candidates) == 1:
                    user = next(iter(candidates))
                elif candidates:
                    # Contradictory evidence must not fall through to a weaker identity.
                    break
            event["user"] = user or "unknown"
        else:
            event["user"] = normalize_user(event.get("user")) or "unknown"
        resolved.append(event)

    buckets = defaultdict(list)
    for index, event in enumerate(resolved):
        model = str(event.get("model", "")).rsplit("/", 1)[-1].strip().lower()
        signature = (model, event["input_tokens"], event["output_tokens"])
        context = event.get("correlation", {})
        links = set(context.get("call_links", []))
        if event["user"] != "unknown":
            links.add(f"user:{event['user'].lower()}")
        for link in links:
            buckets[(link, signature)].append(index)

    def is_wrapper(event):
        return (event["agent"] == "copilotLanguageModelWrapper"
                or event.get("correlation", {}).get("span_agent") == "copilotLanguageModelWrapper")

    pairs = set()
    for indexes in buckets.values():
        wrappers = [i for i in indexes if is_wrapper(resolved[i])]
        others = [i for i in indexes if not is_wrapper(resolved[i])]
        for wrapper in wrappers:
            for other in others:
                a, b = resolved[wrapper], resolved[other]
                if (a["user"] != "unknown" and b["user"] != "unknown"
                        and a["user"].lower() != b["user"].lower()):
                    continue
                ca, cb = a.get("correlation", {}), b.get("correlation", {})
                related = (
                    ca.get("parent_key") == b["key"]
                    or cb.get("parent_key") == a["key"]
                )
                request_links = {
                    link for link in ca.get("call_links", []) if link.startswith("request:")
                }
                related = related or bool(request_links.intersection(cb.get("call_links", [])))
                if not related:
                    try:
                        start_a = datetime.fromisoformat(a["timestamp"]).timestamp()
                        start_b = datetime.fromisoformat(b["timestamp"]).timestamp()
                        end_a = start_a + a["latency_ms"] / 1000
                        end_b = start_b + b["latency_ms"] / 1000
                    except (KeyError, TypeError, ValueError):
                        continue
                    # One instrumentation span nests in the other and they start together;
                    # the provider span may keep streaming after the wrapper ends.
                    related = (
                        (start_a <= start_b <= end_b <= end_a + 1
                         or start_b <= start_a <= end_a <= end_b + 1)
                        and abs(start_b - start_a) <= 2
                    )
                if related:
                    pairs.add((wrapper, other))

    partners = defaultdict(set)
    for wrapper, other in pairs:
        partners[wrapper].add(other)
        partners[other].add(wrapper)
    removed = set()
    for wrapper, other in pairs:
        if len(partners[wrapper]) == len(partners[other]) == 1:
            removed.add(wrapper)
            kept = resolved[other]
            kept["duplicate_keys"] = sorted(set(
                kept.get("duplicate_keys", []) + [resolved[wrapper]["key"]]
            ))
            if kept["user"] == "unknown":
                kept["user"] = resolved[wrapper]["user"]
    return [e for i, e in enumerate(resolved) if i not in removed]
