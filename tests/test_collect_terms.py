#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""離線收集未命中候選詞工具 collect_terms.py 的單元測試。"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import collect_terms
from live_translate import Glossary


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestCollectTerms(unittest.TestCase):
    def test_katakana_threshold_and_noise_filter(self) -> None:
        """測試純片假名長度門檻、單字重複與笑聲過濾。"""
        text = "アズ アズニャン ハハハハ アアア テストー"
        res3 = collect_terms.extract_candidates_from_text(text, min_katakana_len=3)
        terms3 = [t for t, _ in res3]
        self.assertNotIn("アズ", terms3)
        self.assertIn("アズニャン", terms3)
        self.assertNotIn("ハハハハ", terms3)
        self.assertNotIn("アアア", terms3)
        self.assertIn("テストー", terms3)

        res4 = collect_terms.extract_candidates_from_text(text, min_katakana_len=4)
        terms4 = [t for t, _ in res4]
        self.assertIn("アズニャン", terms4)

        res5 = collect_terms.extract_candidates_from_text(text, min_katakana_len=5)
        terms5 = [t for t, _ in res5]
        self.assertIn("アズニャン", terms5)

        # 3 字片假名在門檻 3 命中、門檻 4 被排除
        short = collect_terms.extract_candidates_from_text("マリン", min_katakana_len=3)
        self.assertEqual(short, [("マリン", "katakana")])
        short4 = collect_terms.extract_candidates_from_text("マリン", min_katakana_len=4)
        self.assertEqual(short4, [])

    def test_mixed_kanji_katakana_and_exclusions(self) -> None:
        """測試漢字＋片假名混合詞擷取，並排除量詞誤判與純漢字。"""
        text = "宝鐘マリンとマリー選手はシンデレラ体重や初夢バトルを一ヶ月で三ヶ所回った"
        res = collect_terms.extract_candidates_from_text(text)
        terms = [t for t, k in res if k == "mixed"]
        self.assertIn("宝鐘マリン", terms)
        self.assertIn("マリー選手", terms)
        self.assertIn("シンデレラ体重", terms)
        self.assertIn("初夢バトル", terms)
        self.assertNotIn("一ヶ月", terms)
        self.assertNotIn("三ヶ所", terms)

    def test_exclude_existing_glossary_terms_and_misheard(self) -> None:
        """已在 glossary 中的 term 與 misheard 必須完全排除。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            g_old = tmp_dir / "old.json"
            g_old.write_text(
                json.dumps({"terms": {"スパチャ": "斗內", "コメント": "留言"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            g_new = tmp_dir / "new.json"
            g_new.write_text(
                json.dumps([
                    {"term": "あずにゃん", "translation": "", "misheard": ["アズニャン"]},
                    {"term": "宝鐘マリン", "translation": "寶鐘瑪琳", "misheard": ["マリン"]},
                ], ensure_ascii=False),
                encoding="utf-8",
            )
            known_old = collect_terms.build_known_terms(
                Glossary.from_config({"translate": {"glossary_path": str(g_old)}})
            )
            known_new = collect_terms.build_known_terms(
                Glossary.from_config({"translate": {"glossary_path": str(g_new)}})
            )

            log = tmp_dir / "a.log"
            log.write_text(
                "\n".join([
                    "[01:00:01] ASR #1 語音2.0s 解碼0.3s (rtf 0.15) JA スパチャとアズニャン",
                    "[01:00:02] ASR #2 語音2.0s 解碼0.3s (rtf 0.15) JA スパチャとアズニャン",
                    "[01:00:03] ASR #3 語音2.0s 解碼0.3s (rtf 0.15) JA ペコラーとペコラー",
                ]),
                encoding="utf-8",
            )

            cands_old, _ = collect_terms.collect_from_logs(
                [log], known_terms=known_old, stopwords=set(), min_count=2
            )
            names_old = [c["term"] for c in cands_old]
            self.assertNotIn("スパチャ", names_old)
            self.assertIn("アズニャン", names_old)
            self.assertIn("ペコラー", names_old)

            cands_new, _ = collect_terms.collect_from_logs(
                [log], known_terms=known_new, stopwords=set(), min_count=2
            )
            names_new = [c["term"] for c in cands_new]
            self.assertNotIn("アズニャン", names_new)
            self.assertIn("ペコラー", names_new)

    def test_stopwords_default_and_external(self) -> None:
        """驗證內建停用詞、外部 .txt/.json 停用詞與 --no-default-stopwords。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            txt_sw = tmp_dir / "sw.txt"
            txt_sw.write_text("# 註解\n\nカスタム語\n", encoding="utf-8")
            json_sw = tmp_dir / "sw.json"
            json_sw.write_text(json.dumps(["ジェイソン"], ensure_ascii=False), encoding="utf-8")

            sw_txt = collect_terms.load_stopwords(txt_sw, use_default=True)
            self.assertIn("ゲーム", sw_txt)
            self.assertIn("カスタム語", sw_txt)

            sw_json_only = collect_terms.load_stopwords(json_sw, use_default=False)
            self.assertNotIn("ゲーム", sw_json_only)
            self.assertIn("ジェイソン", sw_json_only)

    def test_sorting_examples_and_skip_mrg_fix_lines(self) -> None:
        """依次數排序、保留 1-2 句不重複上下文，且不重複計算 MRG/FIX 行。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log1 = tmp_dir / "20270101_000001.log"
            log2 = tmp_dir / "20270101_000002.log"
            log1.write_text(
                "\n".join([
                    "[01:00:01] ASR #1 語音2.0s 解碼0.3s (rtf 0.15) JA アズニャンが最高",
                    "[01:00:02] MRG #1 (併2段 語音3.0s) JA アズニャンが最高",
                    "[01:00:03] FIX #1 JA アズニャンが最高",
                    "[01:00:04] ASR #2 語音2.0s 解碼0.3s (rtf 0.15) JA アズニャンは最高",
                    "[01:00:05] ASR #3 語音2.0s 解碼0.3s (rtf 0.15) JA マリー選手が登場",
                ]),
                encoding="utf-8",
            )
            log2.write_text(
                "\n".join([
                    "[02:00:01] ASR #1 語音2.0s 解碼0.3s (rtf 0.15) JA アズニャンが再び",
                    "[02:00:02] ASR #2 語音2.0s 解碼0.3s (rtf 0.15) JA マリー選手が勝利",
                ]),
                encoding="utf-8",
            )

            cands, meta = collect_terms.collect_from_logs(
                [log1, log2], known_terms=set(), stopwords=set(), min_count=2, max_examples=2
            )
            self.assertEqual(meta["asr_lines"], 5)
            self.assertEqual(cands[0]["term"], "アズニャン")
            self.assertEqual(cands[0]["count"], 3)
            self.assertEqual(cands[0]["logs"], [log1.name, log2.name])
            self.assertEqual(len(cands[0]["examples"]), 2)
            self.assertEqual(cands[1]["term"], "マリー選手")
            self.assertEqual(cands[1]["count"], 2)

    def test_output_formats_compatible_with_glossary_v1(self) -> None:
        """驗證 md / text / json 輸出均包含合法的 §1 glossary 格式。"""
        cands = [{
            "term": "アズニャン",
            "kind": "katakana",
            "count": 3,
            "logs": ["a.log"],
            "examples": [("a.log", "再びアズニャンになりました")],
        }]
        meta = {
            "log_count": 1,
            "asr_lines": 5,
            "known_excluded": 1,
            "stopword_excluded": 2,
            "total_candidates": 1,
        }
        md_out = collect_terms.format_markdown(cands, meta)
        self.assertIn("`アズニャン`", md_out)
        self.assertIn('"misheard": []', md_out)

        txt_out = collect_terms.format_text(cands, meta)
        self.assertIn("アズニャン", txt_out)
        self.assertIn("§1 glossary.json", txt_out)

        json_out = collect_terms.format_json(cands)
        parsed = Glossary._parse_data(json.loads(json_out))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["term"], "アズニャン")
        self.assertEqual(parsed[0]["translation"], "")
        self.assertEqual(parsed[0]["misheard"], [])

    def test_readonly_and_overwrite_protection(self) -> None:
        """執行 CLI 不會修改輸入 log 與 glossary；若 --out 指向輸入檔則拒絕並報錯。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            g_file = tmp_dir / "glossary.json"
            g_file.write_text(json.dumps({"terms": {"スパチャ": "斗內"}}), encoding="utf-8")
            log_file = tmp_dir / "live.log"
            log_file.write_text(
                "[01:00:01] ASR #1 語音2.0s 解碼0.3s (rtf 0.15) JA アズニャン\n"
                "[01:00:02] ASR #2 語音2.0s 解碼0.3s (rtf 0.15) JA アズニャン\n",
                encoding="utf-8",
            )
            out_file = tmp_dir / "out.json"

            g_hash = _sha256(g_file)
            l_hash = _sha256(log_file)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = collect_terms.main([
                    "--log", str(log_file),
                    "--glossary", str(g_file),
                    "--format", "json",
                    "--out", str(out_file),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(_sha256(g_file), g_hash)
            self.assertEqual(_sha256(log_file), l_hash)
            self.assertTrue(out_file.exists())

            # --out 指向輸入 log 或 glossary 時必須拒絕覆寫
            for protected in (log_file, g_file):
                buf_err = io.StringIO()
                with redirect_stdout(buf_err):
                    rc_err = collect_terms.main([
                        "--log", str(log_file),
                        "--glossary", str(g_file),
                        "--out", str(protected),
                    ])
                self.assertNotEqual(rc_err, 0)
                self.assertEqual(_sha256(g_file), g_hash)
                self.assertEqual(_sha256(log_file), l_hash)


if __name__ == "__main__":
    unittest.main()
