#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""離線回放 transcript/*.log（支援單檔或多檔批次），對比「短句合併 + 單輪前文翻譯 + 名詞表」前後差異。"""
from __future__ import annotations

import argparse
import glob
import queue
import re
import sys
import time
from pathlib import Path

from live_translate import (
    BASE_DIR,
    Console,
    FinalGate,
    Glossary,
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
EN_PAT = re.compile(r"[A-Za-z]{2,}")
KANA_PAT = re.compile(r"[\u3040-\u30ff]")
LEAK_PAT = re.compile(r"(【前文|【當前句)")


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


def resolve_log_paths(log_args: list[str] | None, log_dir: str) -> list[Path]:
    """展開 --log（支援多路徑與 glob）與 --log-dir，回傳排序且不重複的檔案清單。"""
    paths: list[Path] = []
    seen: set[Path] = set()

    def add_path(p: Path):
        rp = p.resolve()
        if rp.exists() and rp.is_file() and rp not in seen:
            seen.add(rp)
            paths.append(rp)

    if log_dir:
        d = Path(log_dir)
        if not d.is_absolute():
            d = BASE_DIR / d
        if d.exists() and d.is_dir():
            for p in sorted(d.glob("*.log")):
                add_path(p)

    if log_args:
        for item in log_args:
            raw = Path(item)
            pattern = str(raw if raw.is_absolute() else (BASE_DIR / raw))
            matched = sorted(glob.glob(pattern))
            if matched:
                for m in matched:
                    add_path(Path(m))
            else:
                add_path(raw if raw.is_absolute() else (BASE_DIR / raw))

    if not log_dir and not log_args:
        add_path(BASE_DIR / "transcript/20261230_200055.log")

    paths.sort(key=lambda p: p.name)
    return paths


def replay_one(
    log_path: Path,
    segments: list[dict],
    cfg: dict,
    translator: Translator | None,
    only_merged: bool,
    summary_only: bool,
    glossary: Glossary | None = None,
) -> tuple[dict, list[str]]:
    """回放單一 log 並回傳 (統計 dict, 輸出行 list)。"""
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

    if translator is not None:
        translator.hist.clear()

    short_thresh = float((cfg.get("merge") or {}).get("short_seconds", 1.5))
    short_cnt = sum(1 for s in segments if s["dur"] < short_thresh)
    merged_groups = sum(1 for m in merged_items if m["merged_count"] > 1)
    old_llm_times = [s["old_llm_t"] for s in segments if s["old_llm_t"] > 0]
    new_llm_times: list[float] = []

    old_en_cnt = sum(1 for s in segments if s["old_zh"] and EN_PAT.search(s["old_zh"]))
    old_kana_cnt = sum(1 for s in segments if s["old_zh"] and KANA_PAT.search(s["old_zh"]))
    new_en_cnt = 0
    new_kana_cnt = 0
    leak_cnt = 0
    misheard_hits = 0

    out_lines: list[str] = []
    if not summary_only:
        out_lines.append("=" * 72)
        out_lines.append(f"回放來源: {log_path.name}（共 {len(segments)} 段）")
        out_lines.append(
            f"統計: 原始 {len(segments)} 段（<{short_thresh}s 短段 {short_cnt} 個）"
            f" -> 合併後 {len(merged_items)} 段（發生合併 {merged_groups} 組）"
        )
        out_lines.append("=" * 72)

    for idx, item in enumerate(merged_items, start=1):
        src_seqs = item["source_seqs"]
        src_segs = [seq_map[s] for s in src_seqs if s in seq_map]
        is_merged = item["merged_count"] > 1
        tag = f"[合併 x{item['merged_count']}]" if is_merged else "[單段]"
        seq_desc = ", ".join(f"#{s['seq']}({s['dur']:.1f}s)" for s in src_segs)

        fixed_ja = item["ja"]
        hits: list[tuple[str, str]] = []
        if glossary is not None:
            fixed_ja, hits = glossary.apply_misheard(item["ja"], is_partial=False)
            if hits:
                misheard_hits += len(hits)

        new_zh = ""
        new_dt = 0.0
        if translator is not None:
            t0 = time.time()
            new_zh = translator._translate(fixed_ja)
            new_dt = time.time() - t0
            if new_zh:
                translator.hist.append((fixed_ja, new_zh))
            new_llm_times.append(new_dt)
            if LEAK_PAT.search(new_zh):
                leak_cnt += 1
            if EN_PAT.search(new_zh):
                new_en_cnt += 1
            if KANA_PAT.search(new_zh):
                new_kana_cnt += 1

        if not summary_only and (not only_merged or is_merged):
            out_lines.append(
                f"\n[{idx:02d}] {tag} {seq_desc} -> 總語音 {item['dur']:.1f}s"
            )
            for s in src_segs:
                out_lines.append(f"  原日文 #{s['seq']}: {s['ja']}")
                out_lines.append(
                    f"  舊譯文 #{s['seq']}: {s['old_zh']}  (LLM {s['old_llm_t']:.2f}s)"
                )
            if is_merged:
                out_lines.append(f"  合併日文   : {item['ja']}")
            if hits:
                hit_desc = ", ".join(f"{m}->{t}" for m, t in hits)
                out_lines.append(f"  修正日文   : {fixed_ja}  (命中: {hit_desc})")
            if translator is not None:
                out_lines.append(f"  新譯文     : {new_zh}  (LLM {new_dt:.2f}s)")

    if not summary_only:
        out_lines.append("\n" + "-" * 72)
        if misheard_hits:
            out_lines.append(f"誤辨修正命中: {misheard_hits} 次")
        if old_llm_times:
            out_lines.append(
                f"舊版 LLM 平均耗時: {sum(old_llm_times) / len(old_llm_times):.3f}s"
            )
        if new_llm_times:
            out_lines.append(
                f"新版 LLM 平均耗時: {sum(new_llm_times) / len(new_llm_times):.3f}s"
            )
        out_lines.append("-" * 72)

    stats = {
        "name": log_path.name,
        "orig": len(segments),
        "short": short_cnt,
        "merged_total": len(merged_items),
        "merged_groups": merged_groups,
        "old_llm_sum": sum(old_llm_times),
        "old_llm_cnt": len(old_llm_times),
        "new_llm_sum": sum(new_llm_times),
        "new_llm_cnt": len(new_llm_times),
        "leak": leak_cnt,
        "old_en": old_en_cnt,
        "new_en": new_en_cnt,
        "old_kana": old_kana_cnt,
        "new_kana": new_kana_cnt,
        "misheard_hits": misheard_hits,
    }
    return stats, out_lines


def format_summary_table(all_stats: list[dict], has_llm: bool) -> list[str]:
    """產生多檔彙總表與總計。"""
    lines: list[str] = []
    lines.append("\n" + "=" * 96)
    lines.append("多檔回放彙總表")
    lines.append("=" * 96)
    if has_llm:
        lines.append(
            f"{'檔名':22s} {'原始':>5s} {'短段':>5s} {'合併後':>6s} {'併組':>5s} "
            f"{'舊LLM':>7s} {'新LLM':>7s} {'外洩':>4s} {'英(舊/新)':>10s} {'假(舊/新)':>10s}"
        )
    else:
        lines.append(
            f"{'檔名':22s} {'原始':>5s} {'短段':>5s} {'合併後':>6s} {'併組':>5s} {'縮減率':>7s}"
        )
    lines.append("-" * 96)

    tot = {
        "orig": 0,
        "short": 0,
        "merged_total": 0,
        "merged_groups": 0,
        "old_llm_sum": 0.0,
        "old_llm_cnt": 0,
        "new_llm_sum": 0.0,
        "new_llm_cnt": 0,
        "leak": 0,
        "old_en": 0,
        "new_en": 0,
        "old_kana": 0,
        "new_kana": 0,
    }
    for st in all_stats:
        for k in tot:
            tot[k] += st[k]
        if has_llm:
            old_avg = (
                f"{st['old_llm_sum'] / st['old_llm_cnt']:.3f}s"
                if st["old_llm_cnt"] else "-"
            )
            new_avg = (
                f"{st['new_llm_sum'] / st['new_llm_cnt']:.3f}s"
                if st["new_llm_cnt"] else "-"
            )
            en_str = f"{st['old_en']}/{st['new_en']}"
            kana_str = f"{st['old_kana']}/{st['new_kana']}"
            lines.append(
                f"{st['name']:22s} {st['orig']:5d} {st['short']:5d} "
                f"{st['merged_total']:6d} {st['merged_groups']:5d} "
                f"{old_avg:>7s} {new_avg:>7s} {st['leak']:4d} "
                f"{en_str:>10s} {kana_str:>10s}"
            )
        else:
            red = (1.0 - st["merged_total"] / max(st["orig"], 1)) * 100.0
            lines.append(
                f"{st['name']:22s} {st['orig']:5d} {st['short']:5d} "
                f"{st['merged_total']:6d} {st['merged_groups']:5d} {red:6.1f}%"
            )

    lines.append("-" * 96)
    if has_llm:
        old_avg = (
            f"{tot['old_llm_sum'] / tot['old_llm_cnt']:.3f}s"
            if tot["old_llm_cnt"] else "-"
        )
        new_avg = (
            f"{tot['new_llm_sum'] / tot['new_llm_cnt']:.3f}s"
            if tot["new_llm_cnt"] else "-"
        )
        en_str = f"{tot['old_en']}/{tot['new_en']}"
        kana_str = f"{tot['old_kana']}/{tot['new_kana']}"
        lines.append(
            f"{'總計 (' + str(len(all_stats)) + ' 檔)':22s} {tot['orig']:5d} {tot['short']:5d} "
            f"{tot['merged_total']:6d} {tot['merged_groups']:5d} "
            f"{old_avg:>7s} {new_avg:>7s} {tot['leak']:4d} "
            f"{en_str:>10s} {kana_str:>10s}"
        )
    else:
        red = (1.0 - tot["merged_total"] / max(tot["orig"], 1)) * 100.0
        lines.append(
            f"{'總計 (' + str(len(all_stats)) + ' 檔)':22s} {tot['orig']:5d} {tot['short']:5d} "
            f"{tot['merged_total']:6d} {tot['merged_groups']:5d} {red:6.1f}%"
        )
    lines.append("=" * 96)
    return lines


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="回放 transcript log 對比合併與翻譯效果")
    ap.add_argument("--log", nargs="+", default=None,
                    help="一或多個 transcript log 路徑（支援 glob，如 transcript/202612*.log）")
    ap.add_argument("--log-dir", default="",
                    help="掃描指定資料夾內全部 *.log（按檔名排序）")
    ap.add_argument("--min-segments", type=int, default=1,
                    help="略過解析出 ASR 段數少於此值的 log（預設 1）")
    ap.add_argument("--latest", type=int, default=0,
                    help="僅取符合條件中最新的 N 份 log（0 表示全部）")
    ap.add_argument("--config", default="config.all-gpu.json",
                    help="設定檔路徑")
    ap.add_argument("--glossary", default="",
                    help="選用：覆寫術語表路徑（方便離線測試不同詞表）")
    ap.add_argument("--limit", type=int, default=60,
                    help="每檔只回放前 N 段（0 表示全部，預設 60）")
    ap.add_argument("--no-llm", action="store_true",
                    help="只測試短句合併，不載入 LLM 翻譯")
    ap.add_argument("--only-merged", action="store_true",
                    help="明細只印有發生合併的組別")
    ap.add_argument("--summary-only", action="store_true",
                    help="只印彙總統計表，不印逐段明細")
    ap.add_argument("--out", default="",
                    help="選用：將對比報告額外寫入指定檔案")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = BASE_DIR / cfg_path
    if not cfg_path.exists():
        print(f"找不到設定檔: {cfg_path}")
        return 1
    cfg = load_config(cfg_path)

    candidate_paths = resolve_log_paths(args.log, args.log_dir)
    if not candidate_paths:
        print("找不到任何符合條件的 log 檔")
        return 1

    targets: list[tuple[Path, list[dict]]] = []
    for lp in candidate_paths:
        all_segs = parse_log(lp, limit=0)
        if len(all_segs) < args.min_segments:
            continue
        segs = all_segs[:args.limit] if args.limit > 0 else all_segs
        if segs:
            targets.append((lp, segs))

    if args.latest > 0 and len(targets) > args.latest:
        targets = targets[-args.latest:]

    if not targets:
        print("過濾後沒有可回放的 log（請檢查 --min-segments 或 log 內容）")
        return 1

    glossary = Glossary.from_config(
        cfg,
        console=Console(None),
        glossary_path_override=args.glossary.strip() or None,
    )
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
            glossary=glossary,
        )
        if not translator._load():
            return 1

    all_stats: list[dict] = []
    all_lines: list[str] = [
        f"設定檔: {cfg_path.name} | 目標檔案數: {len(targets)} | "
        f"每檔上限: {'全部' if args.limit <= 0 else args.limit} 段 | "
        f"LLM: {'停用' if args.no_llm else '啟用'}"
    ]

    for lp, segs in targets:
        st, lines = replay_one(
            lp,
            segs,
            cfg,
            translator,
            only_merged=args.only_merged,
            summary_only=args.summary_only,
            glossary=glossary,
        )
        all_stats.append(st)
        all_lines.extend(lines)

    if len(targets) > 1 or args.summary_only:
        all_lines.extend(format_summary_table(all_stats, has_llm=(translator is not None)))

    report = "\n".join(all_lines)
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
