"""Team management and assignments for observed telemetry users, stored in the database."""
import hashlib
import os
import threading

from sqlalchemy import delete, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from tracker.db import team_members, teams
from tracker.team_assignments import TEAM_ASSIGNMENTS, TEAM_NAMES
from tracker.user_mapping import normalize_user

TEAM_ORGANIZATION = os.getenv("TEAM_ORGANIZATION", "").strip() or "tth-cto-innovation"


class TeamDirectory:
    """Seeds canonical memberships and balances newly observed users across teams."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self._lock = threading.Lock()
        self._seed()

    def _seed(self) -> None:
        try:
            self._insert_seeds()
        except IntegrityError:
            self._insert_seeds()  # Another instance seeded concurrently; fill any gaps.

    def _insert_seeds(self) -> None:
        with self.engine.begin() as connection:
            existing_teams = set(connection.scalars(select(teams.c.name)))
            missing_teams = [{"name": name, "position": index}
                             for index, name in enumerate(TEAM_NAMES)
                             if name not in existing_teams]
            if missing_teams:
                connection.execute(insert(teams), missing_teams)
            members = set(connection.scalars(select(team_members.c.username)))
            seeds = [{"username": user, "team": team, "source": "seed"}
                     for user, team in TEAM_ASSIGNMENTS.items() if user not in members]
            if seeds:
                connection.execute(insert(team_members), seeds)

    def assign(self, assignments: dict[str, str], source: str = "seed") -> int:
        """Store explicit memberships for canonical users in known teams."""
        rows = {}
        for user, team in assignments.items():
            canonical = normalize_user(user) if isinstance(user, str) else None
            if canonical and team in TEAM_NAMES:
                rows[canonical] = team
        with self._lock, self.engine.begin() as connection:
            if rows:
                connection.execute(delete(team_members).where(
                    team_members.c.username.in_(list(rows))))
                connection.execute(insert(team_members), [
                    {"username": user, "team": team, "source": source}
                    for user, team in rows.items()
                ])
        return len(rows)

    def for_users(self, users: list[str]) -> dict:
        try:
            return self._for_users(users)
        except IntegrityError:
            return self._for_users(users)  # Another instance assigned a user concurrently.

    def _for_users(self, users: list[str]) -> dict:
        canonical_users = sorted({name for user in users if (name := normalize_user(user))})
        with self._lock, self.engine.begin() as connection:
            assignments = dict(connection.execute(
                select(team_members.c.username, team_members.c.team)).all())
            counts = {team: sum(value == team for value in assignments.values())
                      for team in TEAM_NAMES}
            new_rows = []
            for user in canonical_users:
                if user not in assignments:
                    smallest = min(counts[team] for team in TEAM_NAMES)
                    candidates = [team for team in TEAM_NAMES if counts[team] == smallest]
                    team = min(candidates,
                               key=lambda t: hashlib.md5(f"{user}:{t}".encode()).hexdigest())
                    assignments[user] = team
                    counts[team] += 1
                    new_rows.append({"username": user, "team": team, "source": "auto"})
            if new_rows:
                connection.execute(insert(team_members), new_rows)
        return {
            "demo": True,
            "organization": TEAM_ORGANIZATION,
            "names": list(TEAM_NAMES),
            "assignments": {user: assignments[user] for user in canonical_users},
        }

    def remove_user(self, user: str) -> None:
        with self._lock, self.engine.begin() as connection:
            connection.execute(delete(team_members).where(team_members.c.username == user))
