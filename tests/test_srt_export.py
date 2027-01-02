#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SRT 字幕匯出單元與整合測試。"""
from __future__ import annotations

import queue
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_translate import (
    FinalGate,
    SegmentMerger,
    SrtWriter,
    Translator,
    format_srt_timestamp,
)


def _parse_srt(text: str) -> list[tuple[int, str, str, list[str]]]:
    """簡易 SRT 解析器，驗證區塊結構、序號與起訖時間格式。"""
    blocks = [b.strip() for b in re.split(r"\r?\n\r?\n", text.strip()) if b.strip()]
    parsed = []
    ts_pat = re.compile(r"^(\d{2}:\d{2}:\d{2},\d{3}) --> (\d{2}:\d{2}:\d{2},\d{3})$")
    for b in blocks:
        lines = b.splitlines()
        idx = int(lines[0])
        m = ts_pat.match(lines[1])
        if not m:
            raise AssertionError(f"無效 SRT 時間軸行: {lines[1]}")
        parsed.append((idx, m.group(1), m.group(2), lines[2:]))
    return parsed


def _ts_to_ms(ts: str) -> int:
    hh, mm, rest = ts.split(":")
    ss, ms = rest.split(",")
    return ((int(hh) * 60 + int(mm)) * 60 + int(ss)) * 1000 + int(ms)


class _DummyConsole:
    def write(self, line: str, to_file: bool = True) -> None:
        pass


class _DummyTranslator(Translator):
    """不載入真實 GGUF 模型，用於測試 3-tuple / 4-tuple metadata 傳遞。"""

    def _load(self) -> bool:
        return True

    def _translate(self, text: str, max_tokens: int | None = None,
                   use_history: bool = True) -> str:
        return f"譯:{text}"


class TestSrtExport(unittest.TestCase):
    def test_format_srt_timestamp(self) -> None:
        self.assertEqual(format_srt_timestamp(0.0), "00:00:00,000")
        self.assertEqual(format_srt_timestamp(-1.5), "00:00:00,000")
        self.assertEqual(format_srt_timestamp(1.9996), "00:00:02,000")
        self.assertEqual(format_srt_timestamp(3661.25), "01:01:01,250")

    def test_modes_and_newline_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            bi_path = tmp_dir / "bi.srt"
            w_bi = SrtWriter(bi_path, mode="bilingual")
            w_bi.add(0.5, 2.0, "こんにちは\n世界", "你好\r\n世界")
            w_bi.close()
            cues_bi = _parse_srt(bi_path.read_text(encoding="utf-8"))
            self.assertEqual(len(cues_bi), 1)
            self.assertEqual(cues_bi[0][3], ["こんにちは 世界", "你好 世界"])

            zh_path = tmp_dir / "zh.srt"
            w_zh = SrtWriter(zh_path, mode="zh")
            w_zh.add(0.5, 2.0, "こんにちは", "你好")
            w_zh.add(2.5, 3.5, "無譯文", "")
            w_zh.close()
            cues_zh = _parse_srt(zh_path.read_text(encoding="utf-8"))
            self.assertEqual(len(cues_zh), 1)
            self.assertEqual(cues_zh[0][3], ["你好"])

            ja_path = tmp_dir / "ja.srt"
            w_ja = SrtWriter(ja_path, mode="ja")
            w_ja.add(0.5, 2.0, "こんにちは", "你好")
            w_ja.close()
            cues_ja = _parse_srt(ja_path.read_text(encoding="utf-8"))
            self.assertEqual(cues_ja[0][3], ["こんにちは"])

    def test_no_overlap_and_sequential_indices(self) -> None:
        """上一句終點不得晚於下一句起點，且序號嚴格遞增。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "seq.srt"
            w = SrtWriter(p, mode="bilingual")
            # 第 2 句起點早於第 1 句終點（2.2 < 3.0）
            w.add(1.0, 3.0, "一句目", "第一句")
            w.add(2.2, 4.0, "二句目", "第二句")
            # 極端情況：第 3 句起點與第 2 句相同（2.2 == 2.2）
            w.add(2.2, 5.0, "三句目", "第三句")
            w.close()

            cues = _parse_srt(p.read_text(encoding="utf-8"))
            self.assertEqual([c[0] for c in cues], [1, 2, 3])
            for i, (_idx, st, en, _lines) in enumerate(cues):
                st_ms = _ts_to_ms(st)
                en_ms = _ts_to_ms(en)
                self.assertLess(st_ms, en_ms)
                if i > 0:
                    prev_end_ms = _ts_to_ms(cues[i - 1][2])
                    self.assertLessEqual(prev_end_ms, st_ms)
            # 第 1 句應被截斷到第 2 句起點 2.200s
            self.assertEqual(cues[0][2], "00:00:02,200")

    def test_lazy_file_creation_and_incremental_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            empty_path = tmp_dir / "empty.srt"
            w_empty = SrtWriter(empty_path)
            w_empty.close()
            self.assertFalse(empty_path.exists())

            live_path = tmp_dir / "live.srt"
            w_live = SrtWriter(live_path)
            w_live.add(0.0, 1.5, "一", "1")
            w_live.add(2.0, 3.5, "二", "2")
            # 第 1 句在加入第 2 句後應已即時落盤
            self.assertTrue(live_path.exists())
            partial_cues = _parse_srt(live_path.read_text(encoding="utf-8"))
            self.assertEqual(len(partial_cues), 1)
            w_live.close()
            all_cues = _parse_srt(live_path.read_text(encoding="utf-8"))
            self.assertEqual(len(all_cues), 2)

    def test_segment_merger_preserves_span_for_srt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "merged.srt"
            w = SrtWriter(p, mode="bilingual")
            emitted: list[dict] = []
            merger = SegmentMerger(
                {"enabled": True, "short_seconds": 1.5, "max_gap_seconds": 0.8},
                on_emit=emitted.append,
                use_timer=False,
            )
            merger.push({"seq": 1, "ja": "今日は", "dur": 0.8, "decode": 0.2, "start_ts": 1.2, "end_ts": 2.0}, now_wall=1.0)
            merger.push({"seq": 2, "ja": "いい天気です。", "dur": 1.4, "decode": 0.2, "start_ts": 2.3, "end_ts": 3.7}, now_wall=2.5)
            merger.flush()

            self.assertEqual(len(emitted), 1)
            w.add(emitted[0]["start_ts"], emitted[0]["end_ts"], emitted[0]["ja"], "今天天氣真好。")
            w.close()
            cues = _parse_srt(p.read_text(encoding="utf-8"))
            self.assertEqual(cues[0][1], "00:00:01,200")
            self.assertEqual(cues[0][2], "00:00:03,700")

    def test_translator_passes_timestamps_on_final_zh(self) -> None:
        q_in: queue.Queue = queue.Queue()
        events: list[tuple[str, dict]] = []
        gate = FinalGate()
        tr = _DummyTranslator(
            {"context_enabled": False},
            {"opencc_config": "s2twp"},
            _DummyConsole(),
            q_in,
            lambda st, data: events.append((st, data)),
            gate,
        )
        gate.add()
        q_in.put(("final_ja", 1, "こんにちは", {"start_ts": 0.5, "end_ts": 1.8}))
        q_in.put(("partial", 2, "えっと"))
        q_in.put(("final_ja", 3, "ありがとう"))  # 3-tuple 向後相容
        q_in.put(None)
        tr.start()
        tr.join(timeout=5.0)

        self.assertEqual(len(events), 3)
        self.assertEqual(events[0][0], "final_zh")
        self.assertEqual(events[0][1]["start_ts"], 0.5)
        self.assertEqual(events[0][1]["end_ts"], 1.8)
        self.assertEqual(events[1][0], "partial")
        self.assertNotIn("start_ts", events[1][1])
        self.assertEqual(events[2][0], "final_zh")
        self.assertNotIn("start_ts", events[2][1])


if __name__ == "__main__":
    unittest.main()
