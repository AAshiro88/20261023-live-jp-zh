#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""離線收集 transcript/*.log 中的疑似專有名詞／未命中候選詞（唯讀工具）。"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

from live_translate import BASE_DIR, Glossary, load_config
from replay_log import ASR_PAT

# 連續漢字、片假名、長音符號與中點（用來擷取純片假名與漢字＋片假名混合詞）
TOKEN_PAT = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\u3005\u30A1-\u30F6\u30FC\u30FB]+")
KANJI_PAT = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\u3005]")
KATAKANA_CORE_PAT = re.compile(r"[\u30A1-\u30F6]")
LAUGHTER_PAT = re.compile(r"^[アウエオワギャ]?[ハヒフヘホ]+[ーッ]*$")

# 常見高頻日常外來語、單位、語氣詞與擬聲詞（可用 --stopwords 擴充或 --no-default-stopwords 停用）
DEFAULT_STOPWORDS: frozenset[str] = frozenset({
    "ゲーム", "アニメ", "テレビ", "スマホ", "ライブ", "ネット", "トイレ", "コンビニ",
    "カメラ", "マイク", "サイズ", "レベル", "タイプ", "シーン", "テーマ", "チャンス",
    "バランス", "ポイント", "タイミング", "テンション", "イメージ", "リアクション",
    "パターン", "バージョン", "メッセージ", "タイトル", "スタート", "クリア", "リセット",
    "チェック", "テスト", "メニュー", "ページ", "ボタン", "アイコン",
    "センチ", "メートル", "キロ", "グラム", "パーセント", "プラス", "マイナス", "ゼロ",
    "ホント", "ホントニ", "マジ", "マジデ", "ヤバイ", "スゴイ", "カワイイ", "カッコイイ",
    "オッケー", "オーケー", "ダメ", "ムリ", "ウソ", "バイバイ", "オハヨウ", "コンバンワ",
    "アリガトウ", "ゴメン", "スミマセン", "ミンナ", "チョット", "メッチャ", "メチャクチャ",
    "ゼッタイ", "タブン", "キット", "ドキドキ", "ワクワク", "ギリギリ", "ボロボロ",
    "キラキラ", "フワフワ", "ガチガチ", "ブチブチ", "カチカチ", "パチパチ", "ドンドン",
    "ガンガン", "バンバン", "ポンポン", "トントン", "ピンポン", "モヤモヤ", "ペコペコ",
    "バリバリ", "ワンチャン", "コメント", "チャンネル", "リスナー", "イベント",
    "アンケート", "ランキング", "カウント", "パソコン", "タブレット", "イヤホン",
    "ヘッドホン", "キーボード", "マウス", "モニター", "バッテリー", "アプリ", "アカウント",
    "パスワード", "ログイン", "ダウンロード", "アップロード", "アップデート", "サーバー",
    "エラー", "バグ", "フリーズ", "ラグ", "ミュート", "ボリューム", "チャット", "スタンプ",
    "プロフィール", "フォロワー", "ツイート", "リツイート", "ポスト", "DM",
})


def _canonical_norm(path: Path) -> str:
    """回傳標準化後的實體路徑字串（供唯讀防覆寫比對）。"""
    return os.path.normcase(os.path.realpath(str(path)))


def extract_candidates_from_text(
    text: str,
    *,
    min_katakana_len: int = 3,
    min_mixed_len: int = 3,
    max_len: int = 20,
) -> list[tuple[str, str]]:
    """從單句日文萃取出 (候選詞, 類型) 清單，類型為 'katakana' 或 'mixed'。"""
    results: list[tuple[str, str]] = []
    if not text:
        return results

    for match in TOKEN_PAT.finditer(text):
        token = match.group(0).strip("・").lstrip("ー")
        if not token or len(token) > max_len:
            continue

        has_kanji = bool(KANJI_PAT.search(token))
        kana_cores = KATAKANA_CORE_PAT.findall(token)

        if not has_kanji:
            if len(token) < min_katakana_len or len(kana_cores) < 2:
                continue
            # 排除單字元重複雜訊（如 アアア、ハハハ）與笑聲
            if len(set(kana_cores)) <= 1 or LAUGHTER_PAT.match(token):
                continue
            results.append((token, "katakana"))
        else:
            # 至少 2 個實片假名字元可避免「一ヶ月」「三ヶ所」等量詞誤判
            if len(kana_cores) >= 2 and len(token) >= min_mixed_len:
                results.append((token, "mixed"))

    return results


def build_known_terms(glossary: Glossary) -> set[str]:
    """收集術語表中所有已存在的 term 與 misheard 詞彙。"""
    known: set[str] = set()
    for entry in glossary.entries:
        term = str(entry.get("term") or "").strip()
        if term:
            known.add(term)
        for m in entry.get("misheard") or []:
            ms = str(m).strip()
            if ms:
                known.add(ms)
    for k in glossary.translations.keys():
        if k.strip():
            known.add(k.strip())
    for k in glossary.misheard_map.keys():
        if k.strip():
            known.add(k.strip())
    return known


def load_stopwords(path: Path | None, use_default: bool = True) -> set[str]:
    """載入內建及選用外部停用詞表（支援 .txt 逐行與 .json 陣列）。"""
    words: set[str] = set(DEFAULT_STOPWORDS) if use_default else set()
    if path is None:
        return words

    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError(f"JSON 停用詞檔必須為字串陣列: {path}")
        for item in data:
            if isinstance(item, str) and item.strip():
                words.add(item.strip())
    else:
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            words.add(s)
    return words


def resolve_log_paths(
    log_args: list[str] | None,
    log_dir: str,
    latest: int = 0,
) -> list[Path]:
    """展開 --log（支援多路徑與 glob）與 --log-dir；皆未指定時預設掃描 transcript/。"""
    paths: list[Path] = []
    seen: set[str] = set()

    def add_path(p: Path) -> None:
        norm = _canonical_norm(p)
        if p.exists() and p.is_file() and norm not in seen:
            seen.add(norm)
            paths.append(p.resolve())

    effective_dir = log_dir
    if not log_args and not log_dir:
        effective_dir = "transcript"

    if effective_dir:
        d = Path(effective_dir)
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

    paths.sort(key=lambda p: p.name)
    if latest > 0 and len(paths) > latest:
        paths = paths[-latest:]
    return paths


def collect_from_logs(
    log_paths: list[Path],
    *,
    known_terms: set[str],
    stopwords: set[str],
    min_katakana_len: int = 3,
    min_mixed_len: int = 3,
    max_len: int = 20,
    min_count: int = 2,
    max_examples: int = 2,
) -> tuple[list[dict], dict]:
    """掃描 log 清單並彙總未命中候選詞與統計資訊。"""
    buckets: dict[str, dict] = {}
    asr_lines = 0
    known_excluded = 0
    stopword_excluded = 0

    for lp in log_paths:
        lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            m = ASR_PAT.match(line)
            if not m:
                continue
            asr_lines += 1
            sentence = m.group(7).strip()
            if not sentence:
                continue

            tokens = extract_candidates_from_text(
                sentence,
                min_katakana_len=min_katakana_len,
                min_mixed_len=min_mixed_len,
                max_len=max_len,
            )
            for term, kind in tokens:
                if term in known_terms:
                    known_excluded += 1
                    continue
                if term in stopwords:
                    stopword_excluded += 1
                    continue

                b = buckets.get(term)
                if b is None:
                    b = {
                        "term": term,
                        "kind": kind,
                        "count": 0,
                        "logs": [],
                        "_log_set": set(),
                        "examples": [],
                        "_ex_set": set(),
                    }
                    buckets[term] = b
                b["count"] += 1
                if lp.name not in b["_log_set"]:
                    b["_log_set"].add(lp.name)
                    b["logs"].append(lp.name)
                if len(b["examples"]) < max_examples and sentence not in b["_ex_set"]:
                    b["_ex_set"].add(sentence)
                    b["examples"].append((lp.name, sentence))

    candidates: list[dict] = []
    for b in buckets.values():
        if b["count"] >= min_count:
            candidates.append({
                "term": b["term"],
                "kind": b["kind"],
                "count": b["count"],
                "logs": b["logs"],
                "examples": b["examples"],
            })

    candidates.sort(key=lambda c: (-c["count"], -len(c["logs"]), -len(c["term"]), c["term"]))
    meta = {
        "log_count": len(log_paths),
        "asr_lines": asr_lines,
        "known_excluded": known_excluded,
        "stopword_excluded": stopword_excluded,
        "total_candidates": len(candidates),
    }
    return candidates, meta


def _to_glossary_entries(candidates: list[dict]) -> list[dict]:
    return [
        {"term": c["term"], "translation": "", "misheard": []}
        for c in candidates
    ]


def format_markdown(candidates: list[dict], meta: dict) -> str:
    """產出 Markdown 格式候選詞報表（附 §1 glossary JSON 片段）。"""
    lines = [
        "# 未命中詞候選清單",
        "",
        f"- 掃描 log 數：{meta['log_count']} 份（ASR 原始句：{meta['asr_lines']} 句）",
        f"- 排除已知術語：{meta['known_excluded']} 次｜排除停用詞：{meta['stopword_excluded']} 次",
        f"- 符合門檻候選詞：{meta['total_candidates']} 筆（顯示 {len(candidates)} 筆）",
        "- 說明：此工具為唯讀，請人工挑選後手動加入 `glossary.json`。",
        "",
    ]
    if not candidates:
        lines.append("（無符合條件的候選詞）")
        return "\n".join(lines)

    lines.append("| # | 候選詞 | 類型 | 次數 | 出現 log | 上下文範例 |")
    lines.append("|---:|---|---|---:|---|---|")
    for idx, c in enumerate(candidates, start=1):
        kind_label = "片假名" if c["kind"] == "katakana" else "混合詞"
        logs_str = ", ".join(c["logs"][:3])
        if len(c["logs"]) > 3:
            logs_str += f" (+{len(c['logs']) - 3})"
        ex_str = " / ".join(
            f"[{ln}] {sent}".replace("|", "\\|") for ln, sent in c["examples"]
        )
        term_cell = c["term"].replace("|", "\\|")
        lines.append(
            f"| {idx} | `{term_cell}` | {kind_label} | {c['count']} | {logs_str} | {ex_str} |"
        )

    lines.extend([
        "",
        "## 可貼入 glossary.json 的 §1 格式片段（請人工篩選後使用）",
        "",
        "```json",
        json.dumps(_to_glossary_entries(candidates), ensure_ascii=False, indent=2),
        "```",
    ])
    return "\n".join(lines)


def format_text(candidates: list[dict], meta: dict) -> str:
    """產出純文字格式候選詞報表（附 §1 glossary JSON 片段）。"""
    lines = [
        "=" * 72,
        "未命中詞候選清單（唯讀：請人工挑選後手動加入 glossary.json）",
        f"掃描 log：{meta['log_count']} 份 | ASR 原始句：{meta['asr_lines']} 句 | "
        f"排除已知：{meta['known_excluded']} | 排除停用詞：{meta['stopword_excluded']} | "
        f"符合門檻：{meta['total_candidates']}（顯示 {len(candidates)}）",
        "=" * 72,
    ]
    if not candidates:
        lines.append("（無符合條件的候選詞）")
        return "\n".join(lines)

    for idx, c in enumerate(candidates, start=1):
        kind_label = "片假名" if c["kind"] == "katakana" else "混合詞"
        logs_str = ", ".join(c["logs"])
        lines.append(
            f"[{idx:02d}] {c['term']}  ({kind_label}, {c['count']}次, 檔案: {logs_str})"
        )
        for ln, sent in c["examples"]:
            lines.append(f"     例 ({ln}): {sent}")

    lines.extend([
        "",
        "-" * 72,
        "§1 glossary.json 格式片段（請人工篩選後使用）：",
        json.dumps(_to_glossary_entries(candidates), ensure_ascii=False, indent=2),
    ])
    return "\n".join(lines)


def format_json(candidates: list[dict]) -> str:
    """產出 §1 glossary.json 格式的 JSON 陣列。"""
    return json.dumps(_to_glossary_entries(candidates), ensure_ascii=False, indent=2)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="離線收集 transcript/*.log 中的疑似專有名詞候選（唯讀，不修改 log 與 glossary）"
    )
    ap.add_argument("--log", nargs="+", default=None,
                    help="一或多個 transcript log 路徑（支援 glob）")
    ap.add_argument("--log-dir", default="",
                    help="掃描指定資料夾內全部 *.log（預設與 --log 皆未指定時掃描 transcript/）")
    ap.add_argument("--latest", type=int, default=0,
                    help="僅取最新的 N 份 log（0 表示全部）")
    ap.add_argument("--config", default="config.json",
                    help="設定檔路徑（用來讀取預設 glossary_path）")
    ap.add_argument("--glossary", default="",
                    help="選用：覆寫術語表路徑")
    ap.add_argument("--stopwords", default="",
                    help="選用：外部停用詞檔（.txt 每行一詞或 .json 字串陣列）")
    ap.add_argument("--no-default-stopwords", action="store_true",
                    help="停用內建常見停用詞表")
    ap.add_argument("--min-katakana-len", type=int, default=3,
                    help="純片假名最小字元數（預設 3）")
    ap.add_argument("--min-mixed-len", type=int, default=3,
                    help="漢字＋片假名混合詞最小字元數（預設 3）")
    ap.add_argument("--max-len", type=int, default=20,
                    help="候選詞最大字元數（預設 20）")
    ap.add_argument("--min-count", type=int, default=2,
                    help="最低出現次數（預設 2）")
    ap.add_argument("--top", type=int, default=50,
                    help="最多輸出前 N 筆（0 表示全部，預設 50）")
    ap.add_argument("--examples", type=int, default=2,
                    help="每詞附帶上下文範例句數（1-5，預設 2）")
    ap.add_argument("--format", choices=["md", "text", "json"], default="md",
                    help="輸出格式（md / text / json，預設 md）")
    ap.add_argument("--out", default="",
                    help="選用：將結果寫入指定檔案（不可覆寫輸入檔或詞表）")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    args = parse_args(argv)
    if args.examples < 1 or args.examples > 5:
        print("[ERROR] --examples 必須介於 1 到 5 之間")
        return 1

    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = BASE_DIR / cfg_path
    cfg = load_config(cfg_path) if cfg_path.exists() else {}

    glossary_override = args.glossary.strip() or None
    glossary = Glossary.from_config(
        cfg,
        console=None,
        glossary_path_override=glossary_override,
    )
    known_terms = build_known_terms(glossary)

    sw_path: Path | None = None
    if args.stopwords.strip():
        sw_path = Path(args.stopwords.strip())
        if not sw_path.is_absolute() and not sw_path.exists():
            sw_path = BASE_DIR / sw_path
        if not sw_path.exists():
            print(f"[ERROR] 找不到停用詞檔: {sw_path}")
            return 1

    try:
        stopwords = load_stopwords(sw_path, use_default=not args.no_default_stopwords)
    except Exception as e:
        print(f"[ERROR] 載入停用詞檔失敗: {e}")
        return 1

    log_paths = resolve_log_paths(args.log, args.log_dir, latest=args.latest)
    if not log_paths:
        print("[ERROR] 找不到任何符合條件的 transcript log")
        return 1

    # 防呆：禁止 --out 覆寫任何輸入 log、config 或 glossary
    out_path: Path | None = None
    if args.out.strip():
        out_path = Path(args.out.strip())
        if not out_path.is_absolute():
            out_path = (Path.cwd() / out_path).resolve()
        else:
            out_path = out_path.resolve()

        protected = {_canonical_norm(lp) for lp in log_paths}
        if cfg_path.exists():
            protected.add(_canonical_norm(cfg_path))
        raw_g = (glossary_override
                 or (cfg.get("translate") or {}).get("glossary_path") or "").strip()
        if raw_g:
            gp = Path(raw_g)
            if not gp.is_absolute() and not gp.exists():
                gp = BASE_DIR / gp
            if gp.exists():
                protected.add(_canonical_norm(gp))
        if sw_path is not None:
            protected.add(_canonical_norm(sw_path))

        if _canonical_norm(out_path) in protected:
            print(f"[ERROR] 基於唯讀保護，拒絕覆寫輸入檔或設定／詞表檔: {out_path}")
            return 1

    candidates, meta = collect_from_logs(
        log_paths,
        known_terms=known_terms,
        stopwords=stopwords,
        min_katakana_len=max(1, args.min_katakana_len),
        min_mixed_len=max(1, args.min_mixed_len),
        max_len=max(1, args.max_len),
        min_count=max(1, args.min_count),
        max_examples=args.examples,
    )

    shown = candidates[:args.top] if args.top > 0 else candidates
    if args.format == "json":
        output = format_json(shown)
    elif args.format == "text":
        output = format_text(shown, meta)
    else:
        output = format_markdown(shown, meta)

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output + "\n", encoding="utf-8")
        print(f"已寫入候選詞清單: {out_path}（共 {len(shown)} 筆）")
    else:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
