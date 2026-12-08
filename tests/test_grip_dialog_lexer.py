import unittest

from cableway_ops_rag.grip_dialog_lexer import DialogTurn, GripDialogLexer, normalize_with_alignment


class TestGripDialogLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = GripDialogLexer()

    def test_zero_width_and_emoji_byte_offset_restoration(self) -> None:
        raw = "抱\u200b索器🔧Ｔ８２６钳口间隙０．８ｍｍ"
        res = self.lexer.lex_query(raw)
        self.assertEqual(res.stripped_zero_width_count, 1)
        self.assertIn("T826", res.part_codes)
        raw_bytes = raw.encode("utf-8")
        for tok in res.tokens:
            sliced_chars, b_start, b_end = res.slice_raw_by_norm(tok.span.norm_start, tok.span.norm_end)
            self.assertEqual(sliced_chars, tok.raw_slice)
            self.assertEqual(raw_bytes[b_start:b_end].hex(), tok.raw_bytes_hex)
            self.assertEqual(raw_bytes[b_start:b_end].decode("utf-8"), tok.raw_slice)

    def test_combining_accent_and_bom_preservation(self) -> None:
        raw = "\ufeffCa\u0301ble钢丝绳\u200d断丝"
        res = self.lexer.lex_query(raw)
        self.assertGreaterEqual(res.stripped_zero_width_count, 2)
        cable_tok = next(t for t in res.tokens if t.surface == "Cable")
        self.assertEqual(cable_tok.raw_slice, "Ca\u0301ble")
        self.assertEqual(cable_tok.span.raw_char_start, 1)
        self.assertIn("钢丝绳", res.domain_terms)
        self.assertIn("断丝", res.domain_terms)

    def test_full_width_space_and_metric_spec_extraction(self) -> None:
        raw = "主压紧螺母扭矩　１８５Ｎ·ｍ复测"
        res = self.lexer.lex_query(raw)
        self.assertIn("扭矩", res.domain_terms)
        self.assertIn("185n·m", res.metric_specs)

    def test_multiturn_pronoun_coreference_expansion(self) -> None:
        turns = [
            DialogTurn(role="user", text="山顶站T826脱挂抱索器碟形弹簧裂纹如何拆检？", turn_index=0),
            DialogTurn(role="assistant", text="请先释放液压卸载缸残压。", turn_index=1),
        ]
        res = self.lexer.lex_query("它的紧固扭矩标准是多少？", turns=turns)
        self.assertIn("抱索器", res.domain_terms)
        self.assertIn("碟形弹簧", res.domain_terms)
        self.assertIn("T826", res.part_codes)
        self.assertIn("抱索器", res.resolved_query)

    def test_empty_or_zero_width_only_query_safety(self) -> None:
        norm, cmap, stripped = normalize_with_alignment("\u200b\ufeff\u200d")
        self.assertEqual(norm, "")
        self.assertEqual(cmap, ())
        self.assertEqual(stripped, 3)
        res = self.lexer.lex_query("\u200b\ufeff")
        self.assertEqual(res.tokens, ())
        self.assertEqual(res.slice_raw_by_norm(0, 0), ("", 6, 6))

    def test_extract_text_terms_and_bigrams(self) -> None:
        terms, parts, bigrams = self.lexer.extract_text_terms("测RPD脱索开关与CW101碟簧间隙")
        self.assertIn("RPD", terms)
        self.assertIn("碟形弹簧", terms)
        self.assertIn("CW101", parts)
        self.assertTrue(len(bigrams) > 3)


if __name__ == "__main__":
    unittest.main()
