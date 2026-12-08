"""Print daily cost per day / agent / model from the usage database."""
from collections import defaultdict

from tracker.db import database_url
from tracker.store import UsageStore

rows = UsageStore(database_url()).summary()
by_day = defaultdict(float)
by_agent = defaultdict(float)
for r in rows:
    by_day[r["date"]] += r["cost"]
    by_agent[(r["date"], r["agent"], r["model"])] += r["cost"]
for d in sorted(by_day):
    print(f"{d}  total ${by_day[d]:.4f}")
    for (dd, agent, model), c in sorted(by_agent.items()):
        if dd == d:
            print(f"    {agent:<28} {model:<28} ${c:.4f}")
