#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""離線回放 transcript/*.log，對比「短句合併 + 單輪前文翻譯 + 名詞表」前後差異。"""
from __future__ import annotations

import argparse
import queue
import re
import sys
import time
from pathlib import Path

from live_translate import (
    BASE_DIR,
    Console,
    FinalGate,
    SegmentMerger,
    Translator,
    load_config,
)

ASR_PAT = re.compile(
    r"^\[(\d{2}):(\d{2}):(\d{2})\] ASR #(\d+) 語音([\d.]+)s"
    r"(?: 分離[\d.]+s)? 解碼([\d.]+)s \(rtf [\d.]+\) JA (.*)$"
)
ZH_PAT = re.compile(
    r"^\[(\d{2}):(\d{2}):(\d{2})\] ZH\s+(.*?)\s+\(LLM ([\d.]+)s\)$"
)


def parse_log(log_path: Path, limit: int = 0) -> list[dict]:
    """解析 log 檔中的 ASR 與 ZH 紀錄，並估算音訊起訖時間軸。"""
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    segments: list[dict] = []
    unmatched_idx = 0
    day_offset = 0
    prev_raw_sec = -1

    for line in lines:
        m_asr = ASR_PAT.match(line)
        if m_asr:
            hh, mm, ss = int(m_asr[1]), int(m_asr[2]), int(m_asr[3])
            raw_sec = hh * 3600 + mm * 60 + ss
            if prev_raw_sec >= 0 and raw_sec < prev_raw_sec:
                day_offset += 86400
            prev_raw_sec = raw_sec
            log_sec = float(raw_sec + day_offset)
            dur = float(m_asr[5])
            decode = float(m_asr[6])
            est_end = log_sec - decode
            est_start = est_end - dur
            segments.append({
                "seq": int(m_asr[4]),
                "dur": dur,
                "decode": decode,
                "ja": m_asr[7].strip(),
                "log_sec": log_sec,
                "start_ts": est_start,
                "end_ts": est_end,
                "old_zh": "",
                "old_llm_t": 0.0,
            })
            continue

        m_zh = ZH_PAT.match(line)
        if m_zh:
            while unmatched_idx < len(segments) and segments[unmatched_idx]["old_zh"]:
                unmatched_idx += 1
            if unmatched_idx < len(segments):
                segments[unmatched_idx]["old_zh"] = m_zh[4].strip()
                segments[unmatched_idx]["old_llm_t"] = float(m_zh[5])
                unmatched_idx += 1

    if limit > 0:
        return segments[:limit]
    return segments


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="回放 transcript log 對比合併與翻譯效果")
    ap.add_argument("--log", default="transcript/20261230_200055.log",
                    help="transcript log 路徑")
    ap.add_argument("--config", default="config.all-gpu.json",
                    help="設定檔路徑")
    ap.add_argument("--limit", type=int, default=60,
                    help="只回放前 N 段（0 表示全部，預設 60）")
    ap.add_argument("--no-llm", action="store_true",
                    help="只測試短句合併，不載入 LLM 翻譯")
    ap.add_argument("--out", default="",
                    help="選用：將對比報告額外寫入指定檔案")
    args = ap.parse_args()

    log_path = Path(args.log)
    if not log_path.is_absolute():
        log_path = BASE_DIR / log_path
    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = BASE_DIR / cfg_path

    if not log_path.exists():
        print(f"找不到 log 檔: {log_path}")
        return 1
    if not cfg_path.exists():
        print(f"找不到設定檔: {cfg_path}")
        return 1

    cfg = load_config(cfg_path)
    segments = parse_log(log_path, limit=args.limit)
    if not segments:
        print("log 內沒有解析到任何 ASR 段落")
        return 1

    seq_map = {s["seq"]: s for s in segments}
    merged_items: list[dict] = []

    merger = SegmentMerger(
        cfg.get("merge") or {},
        on_emit=merged_items.append,
        use_timer=False,
    )
    for seg in segments:
        merger.push(
            {
                "seq": seg["seq"],
                "ja": seg["ja"],
                "dur": seg["dur"],
                "decode": seg["decode"],
                "start_ts": seg["start_ts"],
                "end_ts": seg["end_ts"],
            },
            now_wall=seg["log_sec"],
        )
    merger.flush()

    translator = None
    if not args.no_llm:
        console = Console(None)
        translator = Translator(
            cfg["translate"],
            cfg["output"],
            console,
            queue.Queue(),
            lambda *_a: None,
            FinalGate(),
        )
        if not translator._load():
            return 1

    short_thresh = float((cfg.get("merge") or {}).get("short_seconds", 1.5))
    short_cnt = sum(1 for s in segments if s["dur"] < short_thresh)
    merged_groups = sum(1 for m in merged_items if m["merged_count"] > 1)
    old_llm_times = [s["old_llm_t"] for s in segments if s["old_llm_t"] > 0]
    new_llm_times: list[float] = []

    out_lines: list[str] = []
    out_lines.append("=" * 72)
    out_lines.append(f"回放來源: {log_path.name}（前 {len(segments)} 段）")
    out_lines.append(f"使用設定: {cfg_path.name} | LLM: {'停用' if args.no_llm else '啟用'}")
    out_lines.append(
        f"統計: 原始 {len(segments)} 段（<{short_thresh}s 短段 {short_cnt} 個）"
        f" -> 合併後 {len(merged_items)} 段（發生合併 {merged_groups} 組）"
    )
    out_lines.append("=" * 72)

    for idx, item in enumerate(merged_items, start=1):
        src_seqs = item["source_seqs"]
        src_segs = [seq_map[s] for s in src_seqs if s in seq_map]
        tag = f"[合併 x{item['merged_count']}]" if item["merged_count"] > 1 else "[單段]"
        seq_desc = ", ".join(f"#{s['seq']}({s['dur']:.1f}s)" for s in src_segs)

        new_zh = ""
        new_dt = 0.0
        if translator is not None:
            t0 = time.time()
            new_zh = translator._translate(item["ja"])
            new_dt = time.time() - t0
            if new_zh:
                translator.hist.append((item["ja"], new_zh))
            new_llm_times.append(new_dt)

        out_lines.append(f"\n[{idx:02d}] {tag} {seq_desc} -> 總語音 {item['dur']:.1f}s")
        for s in src_segs:
            out_lines.append(f"  原日文 #{s['seq']}: {s['ja']}")
            out_lines.append(f"  舊譯文 #{s['seq']}: {s['old_zh']}  (LLM {s['old_llm_t']:.2f}s)")
        if item["merged_count"] > 1:
            out_lines.append(f"  合併日文   : {item['ja']}")
        if translator is not None:
            out_lines.append(f"  新譯文     : {new_zh}  (LLM {new_dt:.2f}s)")

    out_lines.append("\n" + "=" * 72)
    if old_llm_times:
        out_lines.append(f"舊版 LLM 平均耗時: {sum(old_llm_times) / len(old_llm_times):.3f}s")
    if new_llm_times:
        out_lines.append(f"新版 LLM 平均耗時: {sum(new_llm_times) / len(new_llm_times):.3f}s")
    out_lines.append("=" * 72)

    report = "\n".join(out_lines)
    print(report)
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = BASE_DIR / out_path
        out_path.write_text(report + "\n", encoding="utf-8")
        print(f"\n已寫入對比報告: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
