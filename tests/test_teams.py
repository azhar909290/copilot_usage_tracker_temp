import unittest
from collections import Counter
import tempfile

from sqlalchemy import select

from tracker.db import create_db_engine, sqlite_url, team_members
from tracker.store import UsageStore
from tracker.teams import TeamDirectory, TEAM_NAMES
from tracker.team_assignments import TEAM_ASSIGNMENTS
from tests.test_store import event


class TeamDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.engine = create_db_engine(sqlite_url(self.temp_dir.name))
        self.addCleanup(self.engine.dispose)

    def test_team_assignments_loaded_from_python_module(self):
        teams = TeamDirectory(self.engine)
        self.assertGreater(len(TEAM_ASSIGNMENTS), 25)
        # Verify all assigned teams are valid team names
        self.assertTrue(all(team in TEAM_NAMES for team in TEAM_ASSIGNMENTS.values()))
        # Check canonical users mapped correctly
        result = teams.for_users(["azhar909290", "AnirudhTrivedi"])
        self.assertEqual(result["assignments"]["azhar909290"], "Innovation")
        self.assertEqual(result["assignments"]["AnirudhTrivedi"], "AI")
        self.assertTrue(result["demo"])
        self.assertEqual(result["organization"], "tth-cto-innovation")
        self.assertEqual(result["names"], list(TEAM_NAMES))

    def test_aliases_share_membership_and_unknown_is_unassigned(self):
        teams = TeamDirectory(self.engine)
        result = teams.for_users(["2860041", "EswaraGollangi", "eswarasai-25", "unknown", "azureuser", ""])
        self.assertEqual(list(result["assignments"]), ["eswarasai-25"])
        self.assertEqual(result["assignments"]["eswarasai-25"], "Data")

    def test_dynamic_users_are_balanced_and_stable(self):
        teams = TeamDirectory(self.engine)
        users = [f"custom-user-{i}" for i in range(20)]
        result = teams.for_users(users)
        self.assertEqual(set(result["assignments"]), set(users))
        # All teams have assignments
        self.assertEqual(len(Counter(result["assignments"].values())), 5)
        # Total team memberships remain balanced across the organization
        with self.engine.connect() as connection:
            total_counts = Counter(connection.scalars(select(team_members.c.team)))
        self.assertLessEqual(max(total_counts.values()) - min(total_counts.values()), 1)
        # Assignments are persisted, so other instances and restarts agree
        self.assertEqual(TeamDirectory(self.engine).for_users(list(reversed(users))), result)

    def test_store_assigns_all_observed_users_and_removes_deleted_membership(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(sqlite_url(directory))
            store.add_events([
                event("a", "alice", 100),
                event("b", "bob", 50),
                event("u", "unknown", 20),
                event("c", "azhar909290", 10),
            ])
            teams = store.get_teams()
            self.assertEqual(set(teams["assignments"]), {"alice", "bob", "azhar909290"})
            self.assertEqual(teams["assignments"]["azhar909290"], "Innovation")
            self.assertEqual(UsageStore(sqlite_url(directory)).get_teams(), teams)

            # Deleting a user removes them from team assignments
            store.delete_user("alice")
            self.assertEqual(set(store.get_teams()["assignments"]), {"bob", "azhar909290"})


if __name__ == "__main__":
    unittest.main()
