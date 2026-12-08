import unittest

from cableway_ops_rag.license_acl_pruner import (
    LicenseAclPruner,
    PolicyWindow,
    TechnicianCredential,
    parse_utc_timestamp,
)


class TestLicenseAclPruner(unittest.TestCase):
    def setUp(self) -> None:
        self.pruner = LicenseAclPruner()
        self.clauses = [
            {
                "clause_id": "CW-GRIP-102",
                "subsystem": "DETACHABLE_GRIP",
                "station_scope": ["SUMMIT_ST", "MID_ST"],
                "min_role": "JUNIOR_TECH",
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_until": "2027-01-01T00:00:00Z",
            },
            {
                "clause_id": "CW-BRAKE-301",
                "subsystem": "HYDRAULIC_BRAKE",
                "station_scope": ["SUMMIT_ST"],
                "min_role": "SENIOR_TECH",
                "effective_from": "2026-01-01T00:00:00+08:00",
                "effective_until": "2027-01-01T00:00:00+08:00",
            },
        ]

    def test_half_open_utc_boundary_and_window_overlap(self) -> None:
        # 2026-06-15T16:00:00+08:00 == 2026-06-15T08:00:00Z exactly
        cred = TechnicianCredential(
            tech_id="T-EXP",
            name="李峰",
            cert_no="CERT-01",
            role_level="SENIOR_TECH",
            endorsed_stations=("SUMMIT_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP", "HYDRAULIC_BRAKE"),
            valid_from="2025-01-01T00:00:00Z",
            valid_until="2026-06-15T16:00:00+08:00",
        )
        at_end = self.pruner.prune_clauses(
            clauses=self.clauses,
            credential=cred,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            edition_id="ED-1",
            config_hash="H-1",
        )
        self.assertFalse(at_end.credential_valid)
        self.assertEqual(at_end.credential_status_code, "CERT_EXPIRED")
        self.assertEqual(at_end.eligible_clause_ids, ())

        # One second earlier is valid, and start instant is inclusive
        one_sec_before = self.pruner.prune_clauses(
            clauses=self.clauses,
            credential=cred,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T07:59:59Z",
            edition_id="ED-1",
            config_hash="H-1",
        )
        self.assertTrue(one_sec_before.credential_valid)
        self.assertEqual(one_sec_before.eligible_clause_ids, ("CW-GRIP-102", "CW-BRAKE-301"))

        windows = [
            PolicyWindow("W1", "HYDRAULIC_BRAKE", "SENIOR_TECH", "2026-06-01T00:00:00Z", "2026-07-01T00:00:00Z"),
            PolicyWindow("W2", "HYDRAULIC_BRAKE", "SENIOR_TECH", "2026-07-01T00:00:00Z", "2026-08-01T00:00:00Z"),
            PolicyWindow("W3", "HYDRAULIC_BRAKE", "SENIOR_TECH", "2026-06-20T00:00:00+08:00", "2026-07-10T00:00:00Z"),
        ]
        overlaps = self.pruner.detect_window_overlaps(windows)
        pairs = {(o.window_a, o.window_b) for o in overlaps}
        self.assertNotIn(("W1", "W2"), pairs)
        self.assertIn(("W1", "W3"), pairs)
        self.assertIn(("W2", "W3"), pairs)

    def test_junior_role_cannot_access_senior_brake_clause(self) -> None:
        junior = TechnicianCredential(
            tech_id="T-JR",
            name="张林",
            cert_no="CERT-JR",
            role_level="JUNIOR_TECH",
            endorsed_stations=("SUMMIT_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP", "HYDRAULIC_BRAKE"),
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
        )
        res = self.pruner.prune_clauses(
            clauses=self.clauses,
            credential=junior,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            edition_id="ED-1",
            config_hash="H-2",
        )
        self.assertEqual(res.eligible_clause_ids, ("CW-GRIP-102",))
        denied_map = {d.clause_id: d.reason_code for d in res.denied_decisions}
        self.assertEqual(denied_map["CW-BRAKE-301"], "ROLE_LEVEL_INSUFFICIENT")

    def test_suspended_credential_blocks_all_clauses(self) -> None:
        suspended = TechnicianCredential(
            tech_id="T-SUS",
            name="周航",
            cert_no="CERT-SUS",
            role_level="SAFETY_DIRECTOR",
            endorsed_stations=("SUMMIT_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP", "HYDRAULIC_BRAKE"),
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
            suspended=True,
        )
        res = self.pruner.prune_clauses(
            clauses=self.clauses,
            credential=suspended,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            edition_id="ED-1",
            config_hash="H-3",
        )
        self.assertEqual(res.credential_status_code, "CERT_SUSPENDED")
        self.assertEqual(res.eligible_clause_ids, ())

    def test_station_and_subsystem_endorsement_pruning(self) -> None:
        tech = TechnicianCredential(
            tech_id="T-SUB",
            name="陈铭",
            cert_no="CERT-SUB",
            role_level="SENIOR_TECH",
            endorsed_stations=("MID_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP",),
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
        )
        res = self.pruner.prune_clauses(
            clauses=self.clauses,
            credential=tech,
            station_id="MID_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            edition_id="ED-1",
            config_hash="H-4",
        )
        self.assertEqual(res.eligible_clause_ids, ("CW-GRIP-102",))
        denied_map = {d.clause_id: d.reason_code for d in res.denied_decisions}
        self.assertEqual(denied_map["CW-BRAKE-301"], "STATION_SCOPE_DENIED")

    def test_timezone_equivalence_and_inclusive_start(self) -> None:
        self.assertEqual(
            parse_utc_timestamp("2026-06-15T08:00:00Z"),
            parse_utc_timestamp("2026-06-15T16:00:00+08:00"),
        )
        cred = TechnicianCredential(
            tech_id="T-START",
            name="刘涛",
            cert_no="CERT-ST",
            role_level="JUNIOR_TECH",
            endorsed_stations=("SUMMIT_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP",),
            valid_from="2026-06-15T16:00:00+08:00",
            valid_until="2026-06-16T16:00:00+08:00",
        )
        at_start = self.pruner.prune_clauses(
            clauses=self.clauses,
            credential=cred,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            edition_id="ED-1",
            config_hash="H-5",
        )
        self.assertTrue(at_start.credential_valid)
        self.assertEqual(at_start.eligible_clause_ids, ("CW-GRIP-102",))

    def test_cache_invalidation_on_config_hash_change(self) -> None:
        cred = TechnicianCredential(
            tech_id="T-CACHE",
            name="吴宇",
            cert_no="CERT-C",
            role_level="SENIOR_TECH",
            endorsed_stations=("SUMMIT_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP",),
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
        )
        first = self.pruner.prune_clauses(self.clauses, cred, "SUMMIT_ST", "2026-06-15T08:00:00Z", "ED-1", "H-A")
        second = self.pruner.prune_clauses(self.clauses, cred, "SUMMIT_ST", "2026-06-15T08:00:00Z", "ED-1", "H-A")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        cleared = self.pruner.invalidate_edition("H-B", edition_id="ED-2", reason="TEST")
        self.assertEqual(cleared, 1)
        third = self.pruner.prune_clauses(self.clauses, cred, "SUMMIT_ST", "2026-06-15T08:00:00Z", "ED-2", "H-B")
        self.assertFalse(third.cache_hit)


if __name__ == "__main__":
    unittest.main()
