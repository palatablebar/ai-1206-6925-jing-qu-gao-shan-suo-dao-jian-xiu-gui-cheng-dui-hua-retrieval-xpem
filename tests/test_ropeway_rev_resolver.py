import unittest

from cableway_ops_rag.ropeway_rev_resolver import RevisionCycleError, RopewayRevResolver


class TestRopewayRevResolver(unittest.TestCase):
    def setUp(self) -> None:
        self.resolver = RopewayRevResolver()

    def test_tarjan_scc_cycle_breaking_and_revoked_block(self) -> None:
        clauses = [
            {
                "clause_id": "CW-A",
                "title": "条文A",
                "subsystem": "HYDRAULIC_BRAKE",
                "min_role": "SENIOR_TECH",
                "status": "ACTIVE",
                "supersedes": ["CW-C"],
                "updated_at_utc": "2026-01-01T00:00:00Z",
            },
            {
                "clause_id": "CW-B",
                "title": "条文B",
                "subsystem": "HYDRAULIC_BRAKE",
                "min_role": "SENIOR_TECH",
                "status": "ACTIVE",
                "supersedes": ["CW-A"],
                "updated_at_utc": "2026-02-01T00:00:00Z",
            },
            {
                "clause_id": "CW-C",
                "title": "条文C",
                "subsystem": "HYDRAULIC_BRAKE",
                "min_role": "SENIOR_TECH",
                "status": "ACTIVE",
                "supersedes": ["CW-B"],
                "updated_at_utc": "2026-03-01T00:00:00Z",
            },
            {
                "clause_id": "CW-REV",
                "title": "废止旧条文",
                "subsystem": "HYDRAULIC_BRAKE",
                "min_role": "SAFETY_DIRECTOR",
                "status": "REVOKED",
                "supersedes": [],
                "updated_at_utc": "2026-01-10T00:00:00Z",
            },
        ]
        res = self.resolver.resolve_revisions(clauses, "ED-CYC", "H-CYC", strict_cycles=False)
        self.assertFalse(res.is_dag_clean)
        self.assertEqual(len(res.cycle_diagnostics), 1)
        self.assertEqual(res.cycle_diagnostics[0].broken_edge, ("CW-C", "CW-A"))
        self.assertEqual(len(res.topological_order), 4)
        self.assertNotIn("CW-REV", res.active_clause_ids)
        self.assertIn("CW-C", res.active_clause_ids)

    def test_strict_cycles_raises_revision_cycle_error_with_path(self) -> None:
        clauses = [
            {"clause_id": "X1", "status": "ACTIVE", "supersedes": ["X2"], "updated_at_utc": "2026-01-01T00:00:00Z"},
            {"clause_id": "X2", "status": "ACTIVE", "supersedes": ["X1"], "updated_at_utc": "2026-02-01T00:00:00Z"},
        ]
        with self.assertRaises(RevisionCycleError) as ctx:
            self.resolver.resolve_revisions(clauses, "ED-STRICT", "H-STRICT", strict_cycles=True)
        self.assertTrue(len(ctx.exception.cycles) >= 1)
        self.assertEqual(ctx.exception.cycles[0][0], ctx.exception.cycles[0][-1])

    def test_self_loop_detection_and_removal(self) -> None:
        clauses = [
            {
                "clause_id": "CW-SELF",
                "title": "自引用条文",
                "status": "ACTIVE",
                "supersedes": ["CW-SELF"],
                "updated_at_utc": "2026-01-05T00:00:00Z",
            }
        ]
        res = self.resolver.resolve_revisions(clauses, "ED-SELF", "H-SELF", strict_cycles=False)
        self.assertFalse(res.is_dag_clean)
        self.assertEqual(res.cycle_diagnostics[0].broken_edge, ("CW-SELF", "CW-SELF"))
        self.assertEqual(res.active_clause_ids, ("CW-SELF",))

    def test_linear_revision_chain_blocks_older_superseded_clauses(self) -> None:
        clauses = [
            {"clause_id": "R1", "status": "ACTIVE", "supersedes": [], "updated_at_utc": "2026-01-01T00:00:00Z"},
            {"clause_id": "R2", "status": "ACTIVE", "supersedes": ["R1"], "updated_at_utc": "2026-02-01T00:00:00Z"},
            {"clause_id": "R3", "status": "ACTIVE", "supersedes": ["R2"], "updated_at_utc": "2026-03-01T00:00:00Z"},
        ]
        res = self.resolver.resolve_revisions(clauses, "ED-LIN", "H-LIN")
        self.assertTrue(res.is_dag_clean)
        self.assertEqual(res.active_clause_ids, ("R3",))
        blocked_ids = {b.clause_id for b in res.blocked_clauses}
        self.assertEqual(blocked_ids, {"R1", "R2"})

    def test_draft_and_archived_clauses_blocked(self) -> None:
        clauses = [
            {"clause_id": "D1", "status": "DRAFT", "supersedes": []},
            {"clause_id": "A1", "status": "ARCHIVED", "supersedes": []},
            {"clause_id": "LIVE", "status": "ACTIVE", "supersedes": []},
        ]
        res = self.resolver.resolve_revisions(clauses, "ED-STAT", "H-STAT")
        self.assertEqual(res.active_clause_ids, ("LIVE",))
        reasons = {b.clause_id: b.reason_code for b in res.blocked_clauses}
        self.assertEqual(reasons["D1"], "BLOCKED_DRAFT_CLAUSE")
        self.assertEqual(reasons["A1"], "BLOCKED_ARCHIVED_CLAUSE")

    def test_cache_hit_and_edition_invalidation(self) -> None:
        clauses = [{"clause_id": "C1", "status": "ACTIVE", "supersedes": []}]
        r1 = self.resolver.resolve_revisions(clauses, "ED-1", "HASH-1")
        r2 = self.resolver.resolve_revisions(clauses, "ED-1", "HASH-1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        cleared = self.resolver.invalidate_edition("HASH-2", edition_id="ED-2", reason="VAULT_PUBLISH")
        self.assertEqual(cleared, 1)
        r3 = self.resolver.resolve_revisions(clauses, "ED-2", "HASH-2")
        self.assertFalse(r3.cache_hit)


if __name__ == "__main__":
    unittest.main()
