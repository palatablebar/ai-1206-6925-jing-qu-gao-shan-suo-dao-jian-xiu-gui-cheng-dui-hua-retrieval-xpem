import unittest

from cableway_ops_rag.cable_clause_fuser import (
    CableClauseFuser,
    ConditionProfile,
    naive_linear_sum_scores,
)


class TestCableClauseFuser(unittest.TestCase):
    def setUp(self) -> None:
        self.fuser = CableClauseFuser(rrf_k=60)
        self.clauses = [
            {
                "clause_id": "CW-GRIP-101",
                "title": "脱挂抱索器碟形弹簧预紧复检",
                "subsystem": "DETACHABLE_GRIP",
                "body": "T826抱索器碟形弹簧裂纹检查与185N·m扭矩紧固及28.5kN静抱索力校验",
                "condition_profile": {
                    "wind_speed_mps": 12.0,
                    "ambient_temp_c": -8.0,
                    "line_load_ratio": 0.75,
                    "icing_risk": 0.6,
                    "altitude_m": 3200.0,
                },
            },
            {
                "clause_id": "CW-ROPE-201",
                "title": "运载索钢丝绳断丝分布检测",
                "subsystem": "WIRE_ROPE",
                "body": "直径42mm运载索单捻距断丝超过6根或绳径减缩6%须停线复核",
                "condition_profile": {
                    "wind_speed_mps": 14.0,
                    "ambient_temp_c": -5.0,
                    "line_load_ratio": 0.85,
                    "icing_risk": 0.4,
                    "altitude_m": 3100.0,
                },
            },
            {
                "clause_id": "CW-SHEAVE-501",
                "title": "支架托索轮衬垫偏磨量校准",
                "subsystem": "TOWER_SHEAVE",
                "body": "托索轮聚氨酯衬垫剩余厚度及RPD脱索开关距离25mm校验",
                "condition_profile": {
                    "wind_speed_mps": 6.0,
                    "ambient_temp_c": 10.0,
                    "line_load_ratio": 0.4,
                    "icing_risk": 0.0,
                    "altitude_m": 2100.0,
                },
            },
        ]

    def test_rrf_scale_invariance_across_channel_scaling(self) -> None:
        q_cond = ConditionProfile(wind_speed_mps=12.0, ambient_temp_c=-8.0, line_load_ratio=0.75, icing_risk=0.6, altitude_m=3200.0)
        base = self.fuser.fuse(
            eligible_clauses=self.clauses,
            query_text="抱索器碟形弹簧185N·m扭矩",
            query_domain_terms=("抱索器", "碟形弹簧", "扭矩"),
            query_part_codes=("T826",),
            query_condition=q_cond,
            top_k=3,
            bm25_scale=1.0,
            condition_scale=1.0,
        )
        scaled_up = self.fuser.fuse(
            eligible_clauses=self.clauses,
            query_text="抱索器碟形弹簧185N·m扭矩",
            query_domain_terms=("抱索器", "碟形弹簧", "扭矩"),
            query_part_codes=("T826",),
            query_condition=q_cond,
            top_k=3,
            bm25_scale=1000.0,
            condition_scale=0.01,
        )
        self.assertEqual(
            [c.clause_id for c in base.candidates],
            [c.clause_id for c in scaled_up.candidates],
        )
        self.assertEqual(base.candidates[0].clause_id, "CW-GRIP-101")

    def test_naive_linear_sum_is_sensitive_to_channel_scale(self) -> None:
        bm25_a = {"D1": 2.0, "D2": 1.0}
        cond_a = {"D1": 0.1, "D2": 0.99}
        # Under 1x, D1 wins; under 10x condition scale, D2 flips to top
        order_1x = [k for k, _ in naive_linear_sum_scores(bm25_a, cond_a)]
        order_10x = [k for k, _ in naive_linear_sum_scores(bm25_a, {k: v * 10 for k, v in cond_a.items()})]
        self.assertNotEqual(order_1x, order_10x)

    def test_empty_eligible_pool_returns_safe_status(self) -> None:
        res = self.fuser.fuse(
            eligible_clauses=[],
            query_text="抱索器检查",
            top_k=5,
        )
        self.assertEqual(res.status_code, "EMPTY_ELIGIBLE_POOL")
        self.assertEqual(res.eligible_count, 0)
        self.assertEqual(res.candidates, ())

    def test_zero_lexical_match_flagged_explicitly(self) -> None:
        res = self.fuser.fuse(
            eligible_clauses=self.clauses,
            query_text="景区缆车餐厅菜单",
            top_k=3,
        )
        self.assertEqual(res.status_code, "ZERO_LEXICAL_MATCH")
        self.assertTrue(all(c.bm25_raw == 0.0 for c in res.candidates))

    def test_ips_position_debiasing_boosts_underexposed_tail(self) -> None:
        ties = [
            {
                "clause_id": "CL-01",
                "title": "抱索器检查",
                "subsystem": "DETACHABLE_GRIP",
                "body": "抱索器夹紧力检查",
                "condition_profile": {"wind_speed_mps": 10.0, "ambient_temp_c": 0.0, "line_load_ratio": 0.5, "icing_risk": 0.2, "altitude_m": 2800.0},
            },
            {
                "clause_id": "CL-02",
                "title": "抱索器检查",
                "subsystem": "DETACHABLE_GRIP",
                "body": "抱索器夹紧力检查",
                "condition_profile": {"wind_speed_mps": 10.0, "ambient_temp_c": 0.0, "line_load_ratio": 0.5, "icing_risk": 0.2, "altitude_m": 2800.0},
            },
        ]
        res = self.fuser.fuse(
            eligible_clauses=ties,
            query_text="抱索器检查",
            exposure_positions={"CL-01": 1, "CL-02": 8},
            top_k=2,
        )
        self.assertEqual(res.candidates[0].clause_id, "CL-02")
        self.assertGreater(res.candidates[0].ips_weight, res.candidates[1].ips_weight)

    def test_invalid_nonpositive_scale_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.fuser.fuse(self.clauses, "抱索器", bm25_scale=0.0)


if __name__ == "__main__":
    unittest.main()
