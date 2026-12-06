import unittest

from service.application import Application
from service.domain import screening, workflow
from service.errors import ServiceError
from tests.caption_fixture import CaptionCase, permission, search

CHECKSUM = "c" * 64


class ScreeningCase(CaptionCase):
    """Three published, licensed captions sharing one searchable English title."""

    assets = ("a1", "a2", "a3")
    grants = ("grant-a1", "grant-a2", "grant-a3")

    def setUp(self):
        super().setUp()
        for index, asset in enumerate(self.assets):
            self.live(asset=asset, quality=80 + index, checksum=CHECKSUM)
            workflow.record_permission(self.db, permission(
                grant_id=self.grants[index], asset=asset))

    def list_query(self, **kwargs):
        return dict(search(), **kwargs)

    def create(self, list_id="L1", **kwargs):
        return workflow.ACTIONS["create-screening-list"](
            self.db, self.list_query(list_id=list_id, **kwargs))

    def tickets(self, rows):
        return workflow.ACTIONS["submit-screening-tickets"](
            self.db, {"list_id": "L1", "tickets": rows})

    def claim(self, ticket_id, list_id="L1"):
        return workflow.ACTIONS["claim-screening-copy"](
            self.db, {"list_id": list_id, "ticket_id": ticket_id})

    def read(self, list_id="L1"):
        return workflow.ACTIONS["read-screening-list"](self.db, {"list_id": list_id})

    def asset_at(self, position):
        return self.read()["candidates"][position - 1]["asset"]

    def position_of(self, asset):
        for candidate in self.read()["candidates"]:
            if candidate["asset"] == asset:
                return candidate["position"]
        raise KeyError(asset)


class MatcherTests(unittest.TestCase):
    def test_max_cardinality_beats_greedy_preference(self):
        edges = {"t1": [(1, 9.0), (2, 1.0)], "t2": [(1, 9.0), (2, 8.0)]}
        self.assertEqual(screening.assign_ballots(edges, {1, 2}), {"t1": 1, "t2": 2})

    def test_relevance_breaks_cardinality_tie(self):
        # Both ballots can take either copy; the higher-score copy still gets used.
        edges = {"a": [(1, 9.0), (2, 1.0)], "b": [(1, 9.0), (2, 8.0)]}
        assignment = screening.assign_ballots(edges, {1, 2})
        self.assertEqual(set(assignment.values()), {1, 2})
        self.assertEqual(assignment["b"], 2)

    def test_deterministic_when_everything_ties(self):
        edges = {"a": [(1, 5.0), (2, 5.0)], "b": [(1, 5.0), (2, 5.0)]}
        first = screening.assign_ballots(edges, {1, 2})
        second = screening.assign_ballots(edges, {1, 2})
        self.assertEqual(first, second)
        self.assertEqual(first, {"a": 1, "b": 2})

    def test_disabled_and_missing_positions_are_ignored(self):
        edges = {"a": [(1, 5.0), (2, 5.0)], "b": [(2, 5.0), (3, 5.0)]}
        self.assertEqual(screening.assign_ballots(edges, {3}), {"b": 3})
        self.assertEqual(screening.assign_ballots(edges, set()), {})


class ScreeningListTests(ScreeningCase):
    def test_list_caps_licensed_candidates_at_ten(self):
        result = self.create()
        self.assertEqual(result["candidate_count"], 3)
        self.assertEqual(result["search_status"], "ok")
        self.assertEqual(len(result["assets"]), 3)

    def test_caller_limit_cannot_raise_the_ten_copy_cap(self):
        for index in range(12):
            asset = f"bulk{index:02d}"
            self.live(asset=asset, quality=70 + index, checksum=f"{index:x}" * 64)
            workflow.record_permission(self.db, permission(
                grant_id=f"grant-bulk{index:02d}", asset=asset))
        capped = workflow.ACTIONS["create-screening-list"](
            self.db, self.list_query(list_id="BIG", limit=50))
        self.assertEqual(capped["candidate_count"], screening.MAX_CANDIDATES)
        self.assertEqual(len(self.read("BIG")["candidates"]), screening.MAX_CANDIDATES)

    def test_duplicate_list_identifier_conflicts(self):
        self.create()
        with self.assertRaises(ValueError):
            self.create()

    def test_two_choice_ballots_maximize_fulfilled_count(self):
        self.create()
        p1, p2 = self.position_of("a1"), self.position_of("a2")
        result = self.tickets([
            {"ticket_id": "T1", "choices": ["a1", "a2"]},
            {"ticket_id": "T2", "choices": ["a1", "a2"]},
        ])
        self.assertEqual(len(result["newly_arranged"]), 2)
        arranged = {row["ticket_id"]: row["position"] for row in result["newly_arranged"]}
        self.assertEqual(set(arranged.values()), {p1, p2})

    def test_rejected_ballots_are_reported_with_reasons(self):
        self.create()
        result = self.tickets([
            {"ticket_id": "T1", "choices": ["a1", "a1"]},
            {"ticket_id": "T2", "choices": ["a1", "ghost"]},
            {"ticket_id": "T3", "choices": ["a1", "a2"]},
            {"ticket_id": "T3", "choices": ["a2", "a3"]},
        ])
        reasons = {row["ticket_id"]: row["reason"] for row in result["unarranged"]}
        self.assertIn("distinct", reasons["T1"])
        self.assertIn("not a candidate", reasons["T2"])
        self.assertEqual(reasons["T3"], "duplicate_ticket")
        # Rejected ballots never enter the stored list; only accepted ballots are read back.
        readback = self.read()
        stored = {row["ticket_id"] for row in readback["tickets"]}
        self.assertEqual(stored, {"T3"})
        self.assertEqual(readback["arranged_count"], 1)
        self.assertEqual(readback["unarranged"], [])

    def test_unmatched_and_skipped_ballots_are_read_back(self):
        self.create()
        self.tickets([
            {"ticket_id": "T1", "choices": ["a1", "a2"]},
            {"ticket_id": "T2", "choices": ["a1", "a2"]},
            {"ticket_id": "T3", "choices": ["a1", "a2"]},
        ])
        unmatched = next(row for row in self.read()["unarranged"]
                         if row["ticket_id"] == "T3")
        self.assertEqual(unmatched["reason"], "not_satisfied")
        ticket = next(row for row in self.read()["tickets"] if row["ticket_id"] == "T1")
        candidate = next(row for row in self.read()["candidates"]
                         if row["position"] == ticket["assigned_position"])
        workflow.revoke_permission(self.db, {
            "grant_id": candidate["grant_id"],
            "expected_version": candidate["grant_version"], "reference": "withdraw"})
        reasons = {row["ticket_id"]: row["reason"] for row in self.read()["unarranged"]}
        self.assertEqual(reasons["T3"], "not_satisfied")
        self.assertEqual(reasons["T1"], "copy_withdrawn")

    def test_makeup_tickets_never_rearrange_frozen_assignments(self):
        self.create()
        p1, p2, p3 = (self.position_of(asset) for asset in self.assets)
        first = self.tickets([{"ticket_id": "T1", "choices": ["a1", "a2"]}])
        frozen = first["newly_arranged"][0]["position"]
        self.assertIn(frozen, {p1, p2})
        # Both later ballots want a1 first; the frozen T1 keeps its copy, so only
        # the remaining open copies are assigned and the frozen copy never moves.
        second = self.tickets([
            {"ticket_id": "T2", "choices": ["a1", "a2"]},
            {"ticket_id": "T3", "choices": ["a1", "a3"]},
        ])
        owners = {row["ticket_id"]: row["position"] for row in second["newly_arranged"]}
        self.assertEqual(
            self.read()["tickets"][0]["assigned_position"], frozen)
        self.assertEqual(set(owners.values()), {p1, p2, p3} - {frozen})
        self.assertNotIn(frozen, owners.values())

    def test_unmatched_ticket_when_all_copies_taken(self):
        self.create()
        choices = [
            {"ticket_id": "T1", "choices": ["a1", "a2"]},
            {"ticket_id": "T2", "choices": ["a1", "a2"]},
            {"ticket_id": "T3", "choices": ["a1", "a2"]},
        ]
        result = self.tickets(choices)
        self.assertEqual(len(result["newly_arranged"]), 2)
        unmatched = [row for row in result["unarranged"] if row["reason"] == "no_open_copy"]
        self.assertEqual([row["ticket_id"] for row in unmatched], ["T3"])

    def test_claim_returns_asset_and_prepared_next_copy(self):
        self.create()
        self.tickets([
            {"ticket_id": "T1", "choices": ["a1", "a2"]},
            {"ticket_id": "T2", "choices": ["a2", "a3"]},
        ])
        claim = self.claim("T1")
        self.assertEqual(claim["status"], "claimed")
        self.assertFalse(claim["replayed"])
        order = self.read()["running_order"]
        index = next(i for i, row in enumerate(order) if row["position"] == claim["position"])
        self.assertIsNotNone(claim["next_copy"])
        self.assertEqual(claim["next_copy"]["position"], order[index + 1]["position"])

    def test_retrying_same_claim_does_not_reissue(self):
        self.create()
        self.tickets([{"ticket_id": "T1", "choices": ["a1", "a2"]}])
        first = self.claim("T1")
        retry = self.claim("T1")
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["position"], first["position"])
        with self.db:
            count = self.db.execute("SELECT count(*) FROM screening_claim").fetchone()[0]
        self.assertEqual(count, 1)

    def test_revoke_first_skips_waiting_lead(self):
        self.create()
        self.tickets([{"ticket_id": "T1", "choices": ["a1", "a2"]}])
        ticket = next(row for row in self.read()["tickets"] if row["ticket_id"] == "T1")
        position = ticket["assigned_position"]
        candidate = next(row for row in self.read()["candidates"]
                         if row["position"] == position)
        workflow.revoke_permission(self.db, {
            "grant_id": candidate["grant_id"],
            "expected_version": candidate["grant_version"], "reference": "withdraw"})
        candidate = next(row for row in self.read()["candidates"] if row["position"] == position)
        self.assertTrue(candidate["disabled"])
        claim = self.claim("T1")
        self.assertEqual(claim["status"], "skipped")
        self.assertEqual(claim["reason"], "copy_withdrawn")
        self.assertIn("copy_withdrawn",
                      [row["reason"] for row in self.read()["unarranged"]])

    def test_claim_first_keeps_place_after_revocation(self):
        self.create()
        self.tickets([{"ticket_id": "T1", "choices": ["a1", "a2"]}])
        claimed = self.claim("T1")
        candidate = next(row for row in self.read()["candidates"]
                         if row["position"] == claimed["position"])
        effect = workflow.revoke_permission(self.db, {
            "grant_id": candidate["grant_id"],
            "expected_version": candidate["grant_version"],
            "reference": "withdraw"})["screening"]
        self.assertEqual(effect["claimed_copies_held"][0]["position"], claimed["position"])
        self.assertEqual(effect["disabled_copies"], [])
        readback = self.read()
        held = next(row for row in readback["candidates"]
                    if row["position"] == claimed["position"])
        self.assertFalse(held["disabled"])
        self.assertTrue(held["claimed"])
        # Retrying the lead still resolves to the held copy.
        self.assertEqual(self.claim("T1")["position"], claimed["position"])

    def test_readback_reports_running_order_and_permission_freshness(self):
        self.create()
        self.tickets([{"ticket_id": "T1", "choices": ["a1", "a2"]}])
        self.claim("T1")
        readback = self.read()
        scores = [row["score"] for row in readback["running_order"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(row["permission_valid"] for row in readback["candidates"]))
        workflow.revoke_permission(self.db, {
            "grant_id": "grant-a2", "expected_version": 1, "reference": "withdraw"})
        readback = self.read()
        a2 = next(row for row in readback["candidates"] if row["asset"] == "a2")
        self.assertFalse(a2["permission_valid"])


class ScreeningApplicationTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "screen.sqlite"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def seed(self):
        # Replay the in-memory fixture against the file-backed application.
        for index, asset in enumerate(ScreeningCase.assets):
            self.app.dispatch("stage-caption", {
                "asset": asset, "film": "reed", "language": "fr", "script": "latin",
                "source": "archive", "cue_count": 40, "quality": 80 + index,
                "checksum": CHECKSUM})
            self.app.dispatch("publish-caption", {"asset": asset, "revision": 1})
            self.app.dispatch("add-titles", {"asset": asset, "titles": [
                {"locale": "en", "title": "Reed Bank"},
                {"locale": "fr", "title": "Rive aux Roseaux"}]})
            self.app.dispatch("record-permission", permission(
                grant_id=ScreeningCase.grants[index], asset=asset))

    def test_idempotent_claim_applies_once_through_application(self):
        self.seed()
        query = dict(search(), list_id="L1")
        self.app.dispatch("create-screening-list", query, "list-key")
        self.app.dispatch("submit-screening-tickets", {
            "list_id": "L1", "tickets": [{"ticket_id": "T1", "choices": ["a1", "a2"]}]},
            "ticket-key")
        payload = {"list_id": "L1", "ticket_id": "T1"}
        first, replayed_first = self.app.dispatch("claim-screening-copy", payload, "claim-key")
        second, replayed_second = self.app.dispatch("claim-screening-copy", payload, "claim-key")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(second["position"], first["position"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM screening_claim").fetchone()[0], 1)

    def test_claim_without_idempotency_key_still_dedupes_by_state(self):
        self.seed()
        self.app.dispatch("create-screening-list", dict(search(), list_id="L1"))
        self.app.dispatch("submit-screening-tickets", {
            "list_id": "L1", "tickets": [{"ticket_id": "T1", "choices": ["a1", "a2"]}]})
        first = self.app.dispatch("claim-screening-copy",
                                  {"list_id": "L1", "ticket_id": "T1"})[0]
        second = self.app.dispatch("claim-screening-copy",
                                   {"list_id": "L1", "ticket_id": "T1"})[0]
        self.assertEqual(second["position"], first["position"])
        self.assertTrue(second["replayed"])

    def test_replay_key_conflict_raises_409(self):
        self.seed()
        self.app.dispatch("create-screening-list", dict(search(), list_id="L1"), "k")
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("create-screening-list",
                              dict(search(), list_id="OTHER"), "k")
        self.assertEqual(caught.exception.status, 409)

    def test_state_survives_restart_and_readback_lists_unarranged(self):
        self.seed()
        self.app.dispatch("create-screening-list", dict(search(), list_id="L1"))
        self.app.dispatch("submit-screening-tickets", {
            "list_id": "L1",
            "tickets": [{"ticket_id": "T1", "choices": ["a1", "a2"]},
                        {"ticket_id": "T2", "choices": ["a1", "a2"]},
                        {"ticket_id": "T3", "choices": ["a1", "a2"]}]})
        reopened = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        readback = reopened.dispatch("read-screening-list", {"list_id": "L1"})[0]
        self.assertEqual(readback["arranged_count"], 2)
        self.assertEqual([row["ticket_id"] for row in readback["unarranged"]], ["T3"])


if __name__ == "__main__":
    unittest.main()
