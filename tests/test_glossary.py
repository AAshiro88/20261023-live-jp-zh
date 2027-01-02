#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""術語表「常見誤辨」欄位單元與回歸測試。"""
from __future__ import annotations

import json
import queue
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_translate import (
    BASE_DIR,
    AsrWorker,
    FinalGate,
    Glossary,
    SegmentMerger,
    Translator,
)


class _DummyConsole:
    """測試用 Console，收集寫入的訊息。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, line: str, to_file: bool = True) -> None:
        self.lines.append(line)


class TestGlossary(unittest.TestCase):
    def test_legacy_glossary_file_backward_compatible(self) -> None:
        """載入專案既有舊格式 glossary.json 時，固定譯法保留且誤辨為空、句子逐字不變。"""
        console = _DummyConsole()
        cfg = {
            "translate": {"glossary_path": str(BASE_DIR / "glossary.json")},
        }
        g = Glossary.from_config(cfg, console=console)
        self.assertGreaterEqual(len(g.translations), 8)
        self.assertEqual(g.translations["推しの子"], "我推的孩子")
        self.assertEqual(g.misheard_map, {})

        sample = "今日は推しの子と生放送のコメントを見ます"
        fixed, hits = g.apply_misheard(sample)
        self.assertEqual(fixed, sample)
        self.assertEqual(hits, [])

    def test_legacy_top_level_dict_format(self) -> None:
        """頂層 key-value 舊格式也能正確載入。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "legacy.json"
            p.write_text(
                json.dumps({"_comment": "ignore", "配信": "直播"}, ensure_ascii=False),
                encoding="utf-8",
            )
            g = Glossary.from_config({"translate": {"glossary_path": str(p)}})
            self.assertEqual(g.translations, {"配信": "直播"})
            self.assertEqual(g.misheard_map, {})

    def test_new_array_and_wrapper_formats_and_empty_translation(self) -> None:
        """新陣列與物件包裝格式支援空 translation（只修辨識不進固定譯法）。"""
        entries = [
            {"term": "船長", "translation": "瑪琳船長", "misheard": ["戦中"]},
            {"term": "あずにゃん", "translation": "", "misheard": ["アズニャン"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            arr_path = Path(tmp) / "arr.json"
            arr_path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")

            wrap_path = Path(tmp) / "wrap.json"
            wrap_path.write_text(
                json.dumps({"_comment": "v2", "terms": entries}, ensure_ascii=False),
                encoding="utf-8",
            )

            for path in (arr_path, wrap_path):
                g = Glossary.from_config({"translate": {"glossary_path": str(path)}})
                self.assertEqual(g.translations, {"船長": "瑪琳船長"})
                self.assertNotIn("あずにゃん", g.translations)
                self.assertEqual(g.misheard_map, {"戦中": "船長", "アズニャン": "あずにゃん"})
                self.assertEqual(g.hotwords, ["船長", "あずにゃん"])

                fixed, hits = g.apply_misheard("戦中とアズニャン")
                self.assertEqual(fixed, "船長とあずにゃん")
                self.assertEqual(hits, [("戦中", "船長"), ("アズニャン", "あずにゃん")])

                # 確認 Translator system prompt 只包含有固定譯法的詞條
                tr = Translator(
                    {"context_enabled": False},
                    {},
                    _DummyConsole(),
                    queue.Queue(),
                    lambda *_a: None,
                    FinalGate(),
                    glossary=g,
                )
                self.assertIn("船長 -> 瑪琳船長", tr.system_prompt)
                self.assertNotIn("あずにゃん", tr.system_prompt)

    def test_longest_match_first_and_single_pass(self) -> None:
        """長詞優先匹配，且單次掃描不會對替換結果做二次鏈式替換。"""
        g = Glossary([
            {"term": "梓", "translation": "", "misheard": ["アズ"]},
            {"term": "あずにゃん", "translation": "", "misheard": ["アズニャン"]},
            {"term": "最終目標", "translation": "", "misheard": ["あずにゃん"]},
        ])
        fixed, hits = g.apply_misheard("アズニャンとアズ")
        self.assertEqual(fixed, "あずにゃんと梓")
        self.assertEqual(hits, [("アズニャン", "あずにゃん"), ("アズ", "梓")])

    def test_duplicate_misheard_conflict_warning_uses_first(self) -> None:
        """同一誤辨詞對應不同 term 時發出警告並保留第一筆。"""
        console = _DummyConsole()
        g = Glossary(
            [
                {"term": "船長", "translation": "", "misheard": ["せんちゅう"]},
                {"term": "戦中", "translation": "", "misheard": ["せんちゅう"]},
            ],
            console=console,
        )
        self.assertTrue(any("警告" in line and "せんちゅう" in line for line in console.lines))
        fixed, _ = g.apply_misheard("せんちゅうです")
        self.assertEqual(fixed, "船長です")

    def test_config_flags_and_defaults(self) -> None:
        """驗證 misheard_enabled、apply_to_partial、term_as_hotwords 與預設值。"""
        # 缺 glossary 區塊時的預設值
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "g.json"
            p.write_text(
                json.dumps([{"term": "船長", "translation": "", "misheard": ["戦中"]}]),
                encoding="utf-8",
            )
            g_default = Glossary.from_config({"translate": {"glossary_path": str(p)}})
            self.assertTrue(g_default.misheard_enabled)
            self.assertFalse(g_default.apply_to_partial)
            self.assertFalse(g_default.term_as_hotwords)

            # final 套用、partial 預設不套用
            self.assertEqual(g_default.apply_misheard("戦中", is_partial=False)[0], "船長")
            self.assertEqual(g_default.apply_misheard("戦中", is_partial=True)[0], "戦中")

            # misheard_enabled=False 時停用
            g_off = Glossary.from_config({
                "translate": {"glossary_path": str(p)},
                "glossary": {"misheard_enabled": False},
            })
            self.assertEqual(g_off.apply_misheard("戦中", is_partial=False)[0], "戦中")

            # apply_to_partial=True 時 partial 也套用
            g_partial = Glossary.from_config({
                "translate": {"glossary_path": str(p)},
                "glossary": {"apply_to_partial": True},
            })
            self.assertEqual(g_partial.apply_misheard("戦中", is_partial=True)[0], "船長")

        # AsrWorker hotwords 合併與去重
        worker_no_extra = AsrWorker(
            {"hotwords": ["歌名A", "船長"]},
            _DummyConsole(),
            queue.Queue(),
            lambda *_a: None,
            FinalGate(),
        )
        self.assertEqual(worker_no_extra._kw_final()["hotwords"], "歌名A 船長")

        worker_with_extra = AsrWorker(
            {"hotwords": ["歌名A", "船長"]},
            _DummyConsole(),
            queue.Queue(),
            lambda *_a: None,
            FinalGate(),
            extra_hotwords=["船長", "あずにゃん"],
        )
        self.assertEqual(worker_with_extra._kw_final()["hotwords"], "歌名A 船長 あずにゃん")

    def test_cross_segment_merge_then_misheard(self) -> None:
        """短句合併完成後再替換，能命中跨片段的誤辨寫法。"""
        g = Glossary([{"term": "船長", "translation": "瑪琳船長", "misheard": ["戦中"]}])
        emitted: list[dict] = []
        merger = SegmentMerger(
            {"enabled": True, "short_seconds": 1.5, "max_gap_seconds": 0.8},
            on_emit=emitted.append,
            use_timer=False,
        )
        merger.push({"seq": 1, "ja": "今日は戦", "dur": 0.8, "decode": 0.2, "start_ts": 0.0, "end_ts": 0.8}, now_wall=1.0)
        merger.push({"seq": 2, "ja": "中が来た", "dur": 1.3, "decode": 0.2, "start_ts": 1.0, "end_ts": 2.3}, now_wall=2.5)
        merger.flush()

        self.assertEqual(len(emitted), 1)
        fixed, hits = g.apply_misheard(emitted[0]["ja"], is_partial=False)
        self.assertEqual(fixed, "今日は船長が来た")
        self.assertEqual(hits, [("戦中", "船長")])

    def test_misheard_replacement_latency_negligible(self) -> None:
        """字串替換延遲對定稿總延遲無可感增加（平均單句遠低於 1ms）。"""
        entries = [
            {"term": f"詞{i}", "translation": "", "misheard": [f"誤辨{i}"]}
            for i in range(50)
        ]
        g = Glossary(entries)
        samples = [f"これは誤辨{i % 50}のテスト文です。" for i in range(1000)]
        t0 = time.perf_counter()
        for s in samples:
            g.apply_misheard(s)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        avg_ms = elapsed_ms / len(samples)
        self.assertLess(avg_ms, 1.0)


if __name__ == "__main__":
    unittest.main()
