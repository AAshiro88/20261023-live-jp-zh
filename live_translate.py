#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""live-jp-zh: 即時日文轉繁體中文字幕。

資料流:
  Chrome 擴充 (tabCapture, offscreen) -> WS /ingest (48kHz 16-bit mono PCM)
  -> StreamingResampler -> StreamVAD -> faster-whisper (ja)
  -> LLM 翻譯 (llama.cpp, Qwen3-4B-Instruct) -> OpenCC s2twp
  -> 主控台 / 字幕網頁 (WS /events) / transcript 記錄檔
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import queue
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np
from aiohttp import WSMsgType, web

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.json"

INGEST_SAMPLE_RATE = 48000  # 擴充端強制 48kHz
TARGET_SR = 16000

SYSTEM_PROMPT = (
    "你是專業的即時字幕譯者，把日文翻譯成繁體中文（台灣用語）。規則：\n"
    "- 只輸出當前句的繁體中文譯文，全部用中文字，禁止插入英文、假名或任何說明。\n"
    "- 不要加引號、標籤或任何符號的框。\n"
    "- 若提供【前文參考】，僅用來理解語境與代名詞，絕對不要重複翻譯或混入前文內容。\n"
    "- 口語、簡短、適合字幕。\n"
    "- 數字與人名要正確保留；作品名可用慣用中文譯名。\n"
    "- 內容不完整時依現有資訊直譯，不要補充或改寫。"
)

PARTIAL_EVERY_SEC = 1.0  # 說話期間每隔幾秒解一次 provisional（可由 vad.partial_every_seconds 覆寫）


# --------------------------------------------------------------------------- #
# 組態與工具
# --------------------------------------------------------------------------- #

def load_config(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get(d: dict, *keys, default=None):
    for k in keys:
        d = d[k]
    return d


def now_ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


class Console:
    """主控台與記錄檔共用的輸出。"""

    def __init__(self, transcript_path: Path | None):
        self.file = None
        self.lock = threading.Lock()
        if transcript_path is not None:
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            self.file = open(transcript_path, "a", encoding="utf-8")
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    def write(self, line: str, to_file: bool = True):
        with self.lock:
            print(line, flush=True)
            if self.file and to_file:
                self.file.write(line + "\n")
                self.file.flush()

    def close(self):
        with self.lock:
            if self.file:
                self.file.write(f"[{now_ts()}] session end\n")
                self.file.close()
                self.file = None


# --------------------------------------------------------------------------- #
# SRT 字幕匯出
# --------------------------------------------------------------------------- #

VALID_SRT_MODES = ("bilingual", "zh", "ja")


def format_srt_timestamp(seconds: float) -> str:
    """將秒數轉為 SRT 標準時間戳 HH:MM:SS,mmm。"""
    total_ms = max(0, int(round(float(seconds) * 1000)))
    total_sec, ms = divmod(total_ms, 1000)
    total_min, secs = divmod(total_sec, 60)
    hours, minutes = divmod(total_min, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


class SrtWriter:
    """同步將 final 字幕寫入 SRT 檔，並確保時間軸不重疊、序號連貫。"""

    def __init__(self, path: Path, mode: str = "bilingual"):
        if mode not in VALID_SRT_MODES:
            raise ValueError(f"無效的 SRT 模式: {mode}")
        self.path = Path(path)
        self.mode = mode
        self._lock = threading.Lock()
        self._file = None
        self._index = 0
        self._pending: dict | None = None
        self._closed = False

    @staticmethod
    def _sanitize_line(text: str) -> str:
        return re.sub(r"[\r\n]+", " ", str(text)).strip()

    def _build_lines(self, ja: str, zh: str) -> list[str]:
        ja_line = self._sanitize_line(ja)
        zh_line = self._sanitize_line(zh)
        if self.mode == "zh":
            return [zh_line] if zh_line else []
        if self.mode == "ja":
            return [ja_line] if ja_line else []
        lines: list[str] = []
        if ja_line:
            lines.append(ja_line)
        if zh_line:
            lines.append(zh_line)
        return lines

    def _write_cue_locked(self, cue: dict) -> None:
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = open(self.path, "w", encoding="utf-8", newline="\n")
        self._index += 1
        start_str = format_srt_timestamp(cue["start_ms"] / 1000.0)
        end_str = format_srt_timestamp(cue["end_ms"] / 1000.0)
        body = "\n".join(cue["lines"])
        self._file.write(f"{self._index}\n{start_str} --> {end_str}\n{body}\n\n")
        self._file.flush()

    def add(self, start_ts: float, end_ts: float, ja: str, zh: str) -> None:
        lines = self._build_lines(ja, zh)
        if not lines:
            return
        start_ms = max(0, int(round(float(start_ts) * 1000)))
        raw_end_ms = int(round(float(end_ts) * 1000))
        end_ms = raw_end_ms if raw_end_ms > start_ms else (start_ms + 100)

        with self._lock:
            if self._closed:
                return
            if self._pending is not None:
                prev = self._pending
                if start_ms > prev["start_ms"]:
                    # 終點為定稿時間或下一句開始，取較早者避免時間軸重疊
                    prev["end_ms"] = min(prev["end_ms"], start_ms)
                else:
                    prev["end_ms"] = max(prev["end_ms"], prev["start_ms"] + 1)
                    start_ms = prev["end_ms"]
                    end_ms = max(end_ms, start_ms + 1)
                self._write_cue_locked(prev)
            self._pending = {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "lines": lines,
            }

    def flush(self) -> None:
        with self._lock:
            if self._pending is not None:
                self._write_cue_locked(self._pending)
                self._pending = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._pending is not None:
                self._write_cue_locked(self._pending)
                self._pending = None
            if self._file is not None:
                self._file.close()
                self._file = None

    @property
    def cue_count(self) -> int:
        with self._lock:
            return self._index + (1 if self._pending is not None else 0)


# --------------------------------------------------------------------------- #
# 重取樣：48k -> 16k（整數倍 FIR 抽取；非整數倍用 resample_poly 區塊退化）
# --------------------------------------------------------------------------- #

class StreamingResampler:
    def __init__(self, in_sr: int, out_sr: int = TARGET_SR):
        self.in_sr = int(in_sr)
        self.out_sr = int(out_sr)
        self.exact = (self.in_sr % self.out_sr == 0)
        if self.exact:
            from scipy import signal as sig
            self._lfilter = sig.lfilter
            self.d = self.in_sr // self.out_sr
            self.taps = sig.firwin(65, 0.9 / self.d)
            self.zi = sig.lfilter_zi(self.taps, 1.0) * 0.0
            self.counter = 0
        else:
            from scipy import signal as _sig
            self._sig = _sig
            g = math.gcd(self.in_sr, self.out_sr)
            self.up, self.down = self.out_sr // g, self.in_sr // g
            self.buf = np.zeros(0, dtype=np.float32)
            self.carry = np.zeros(0, dtype=np.float32)

    def push(self, x_int16: np.ndarray) -> np.ndarray:
        x = x_int16.astype(np.float32) / 32768.0
        if self.exact:
            y, self.zi = self._lfilter(self.taps, 1.0, x, zi=self.zi)
            first = (self.d - self.counter % self.d) % self.d
            idx = np.arange(first, len(y), self.d)
            self.counter += len(x)
            return y[idx].astype(np.float32)
        # 非整數倍：區塊 resample_poly（44.1k 等罕見情況）
        self.buf = np.concatenate([self.carry, self.buf, x])
        if len(self.buf) < self.in_sr:
            return np.zeros(0, dtype=np.float32)
        y = self._sig.resample_poly(self.buf, self.up, self.down)
        # 保留一段重疊避免區塊邊界的濾波突刺
        self.carry = np.concatenate([np.zeros(0), self.buf])[-2 * self.down:]
        self.buf = np.zeros(0, dtype=np.float32)
        return y.astype(np.float32)


# --------------------------------------------------------------------------- #
# Silero VAD 串流切句（faster-whisper 內附 ONNX，不需 torch）
# --------------------------------------------------------------------------- #

import onnxruntime  # noqa: E402


class StreamVAD:
    def __init__(self, cfg: dict, on_utterance, on_partial_tick):
        from faster_whisper.utils import get_assets_path
        self.on_utterance = on_utterance
        self.on_partial_tick = on_partial_tick
        path = os.path.join(get_assets_path(), "silero_vad_v6.onnx")
        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.log_severity_level = 4
        self.session = onnxruntime.InferenceSession(
            path, providers=["CPUExecutionProvider"], sess_options=opts)
        self.n_inputs = len(self.session.get_inputs())

        self.h = np.zeros((1, 1, 128), dtype="float32")
        self.c = np.zeros((1, 1, 128), dtype="float32")
        self.context = np.zeros((64,), dtype="float32")

        self.window = 512  # 32 ms @ 16k
        self.threshold = float(cfg.get("threshold", 0.5))
        self.neg = max(self.threshold - 0.15, 0.01)
        self.min_sil_ms = int(cfg.get("min_silence_duration_ms", 500))
        self.min_speech_ms = int(cfg.get("min_speech_duration_ms", 300))
        self.max_samples = int(float(cfg.get("max_utterance_seconds", 12.0)) * TARGET_SR)
        self.preroll_n = int(float(cfg.get("preroll_seconds", 0.3)) * TARGET_SR) // self.window
        self.partial_every = float(
            cfg.get("partial_every_seconds", PARTIAL_EVERY_SEC))

        self.preroll: deque = deque(maxlen=max(self.preroll_n, 1))
        self.buf = np.zeros(0, dtype=np.float32)
        self.triggered = False
        self.speech: list = []
        self.speech_samples = 0
        self.silence_ms = 0
        self.last_partial_tick = 0.0
        # 音訊樣本時鐘：用來計算每段語音實際起訖時間（排除 ASR 解碼耗時）
        self.total_samples = 0
        self.speech_start_sec = 0.0

    def _prob(self, window: np.ndarray) -> float:
        inp = np.concatenate([self.context[-64:], window])[None, :]
        if self.n_inputs == 3:
            out, self.h, self.c = self.session.run(
                None, {"input": inp, "h": self.h, "c": self.c})
        else:
            out = self.session.run(None, {"input": inp})[0]
        self.context = window.copy()
        return float(np.asarray(out).ravel()[0])

    def feed(self, pcm: np.ndarray):
        self.buf = np.concatenate([self.buf, pcm])
        step = self.window
        while len(self.buf) >= step:
            w = self.buf[:step].copy()
            self.buf = self.buf[step:]
            self._process_window(w)

    def _process_window(self, w: np.ndarray):
        win_start_sec = self.total_samples / TARGET_SR
        self.total_samples += self.window
        p = self._prob(w)
        t = time.time()
        if not self.triggered:
            self.preroll.append(w)
            if p >= self.threshold:
                self.triggered = True
                self.speech_start_sec = win_start_sec
                self.speech = list(self.preroll)
                self.preroll.clear()
                self.speech_samples = len(self.speech) * self.window
                self.silence_ms = 0
                self.last_partial_tick = t
        else:
            self.speech.append(w)
            self.speech_samples += self.window
            if p < self.neg:
                self.silence_ms += 32
                if self.silence_ms >= self.min_sil_ms:
                    self.finalize(True)
                    return
            else:
                self.silence_ms = 0
            if self.speech_samples >= self.max_samples:
                self.finalize(False)
                return
            if (t - self.last_partial_tick) >= self.partial_every:
                self.last_partial_tick = t
                self.on_partial_tick(np.concatenate(self.speech))

    def finalize(self, trim_tail: bool):
        n_keep = self.speech_samples
        audio = np.concatenate(self.speech).copy()
        dur = len(audio) / TARGET_SR
        tail_sil_sec = (self.silence_ms / 1000.0) if trim_tail else 0.0
        speech_start_sec = self.speech_start_sec
        speech_end_sec = max(
            speech_start_sec,
            self.total_samples / TARGET_SR - tail_sil_sec,
        )
        self.triggered = False
        self.speech = []
        self.speech_samples = 0
        self.silence_ms = 0
        if trim_tail and n_keep < len(audio):
            audio = audio[:n_keep]
            dur = n_keep / TARGET_SR
        if dur < self.min_speech_ms / 1000.0:
            return  # 太短丟棄
        self.on_utterance(audio, dur, speech_start_sec, speech_end_sec)

    def flush(self):
        """串流結束時送出尚未遇足靜音的最後一段語音。"""
        if self.triggered and self.speech:
            self.finalize(True)


# --------------------------------------------------------------------------- #
# final 優先權：排隊中的 partial 遇到 final 直接讓位（partial 只是過渡顯示）
# --------------------------------------------------------------------------- #

class FinalGate:
    """記錄尚未開始處理的 final 工作數。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._count = 0

    def add(self):
        with self._lock:
            self._count += 1

    def done(self):
        with self._lock:
            if self._count > 0:
                self._count -= 1

    def any(self) -> bool:
        with self._lock:
            return self._count > 0


# --------------------------------------------------------------------------- #
# ASR 執行緒
# --------------------------------------------------------------------------- #

class AsrWorker(threading.Thread):
    def __init__(self, cfg: dict, console: Console, job_q: "queue.Queue", publish,
                 gate: FinalGate, separator=None,
                 extra_hotwords: list[str] | None = None):
        super().__init__(daemon=True, name="asr")
        self.cfg = cfg
        self.console = console
        self.q = job_q
        self.publish = publish
        self.gate = gate
        self.separator = separator
        self.extra_hotwords = list(extra_hotwords) if extra_hotwords else []
        self.model = None
        self.last_final = ""
        self.busy = False
        self.load_failed = False

    def stop(self):
        self.q.put(None)

    def _load(self):
        from faster_whisper import WhisperModel
        w = self.cfg
        path = (w.get("whisper_model_path") or "").strip()
        models_dir = w.get("models_dir", "models")
        root = str(BASE_DIR / models_dir / "faster-whisper")
        if path:
            p = Path(path)
            if not p.is_absolute() and (BASE_DIR / p).exists():
                path = str((BASE_DIR / p).resolve())
            self.console.write(f"[ASR] 載入模型路徑: {path}")
            self.model = WhisperModel(path, device=w.get("device", "cuda"),
                                      compute_type=w.get("compute_type", "auto"))
        else:
            self.console.write(f"[ASR] 載入 {w['model']}（快取 {root}）")
            self.model = WhisperModel(w["model"], download_root=root,
                                      device=w.get("device", "cuda"),
                                      compute_type=w.get("compute_type", "auto"))

    def _kw_final(self):
        w = self.cfg
        kw = dict(
            language=w.get("language", "ja"),
            beam_size=int(w.get("beam_size", 5)),
            temperature=list(w.get("temperature", [0.0])),
            condition_on_previous_text=bool(w.get("condition_on_previous_text", False)),
            no_speech_threshold=float(w.get("no_speech_threshold", 0.6)),
            log_prob_threshold=float(w.get("log_prob_threshold", -1.0)),
            compression_ratio_threshold=float(w.get("compression_ratio_threshold", 2.4)),
            vad_filter=False,
            # 字幕不需要時間戳；關掉可省下不少解碼時間
            without_timestamps=bool(w.get("without_timestamps", True)),
        )
        raw_hw = list(w.get("hotwords") or []) + self.extra_hotwords
        hw: list[str] = []
        seen_hw: set[str] = set()
        for item in raw_hw:
            word = str(item).strip()
            if word and word not in seen_hw:
                seen_hw.add(word)
                hw.append(word)
        if hw:
            kw["hotwords"] = " ".join(hw)
        return kw

    def run(self):
        try:
            self._load()
        except Exception as e:
            self.load_failed = True
            self.publish("fatal", {"stage": "asr_load", "error": str(e)})
            self.console.write(f"[ASR] 模型載入失敗: {e}")
            return
        self.console.write("[ASR] 模型就緒")
        while True:
            job = self.q.get()
            if job is None:
                return
            if len(job) == 6:
                kind, seq, audio, dur, start_ts, end_ts = job
            else:
                kind, seq, audio, dur = job
                start_ts, end_ts = 0.0, 0.0
            self.busy = True
            try:
                if kind == "partial":
                    # 已有 final 在排隊時不做 provisional，直接讓位給定稿
                    if self.gate.any():
                        continue
                    t0 = time.time()
                    segs, _ = self.model.transcribe(
                        audio, language=self.cfg.get("language", "ja"),
                        beam_size=1, best_of=1, temperature=(0.0,),
                        condition_on_previous_text=False, vad_filter=False,
                        without_timestamps=bool(
                            self.cfg.get("without_timestamps", True)))
                    text = "".join(s.text for s in segs).strip()
                    dt = time.time() - t0
                    if text:
                        self.publish("partial", {"seq": seq, "ja": text,
                                                 "t": round(dt, 2)})
                else:
                    self.gate.done()
                    t0 = time.time()
                    sep_note = ""
                    if self.separator is not None:
                        # 定稿前先做人聲分離（唱歌/背景音樂場景）；失敗則用原始音訊
                        try:
                            audio = self.separator.separate(audio)
                            sep_note = f" 分離{time.time() - t0:.1f}s"
                        except Exception as e:
                            self.console.write(f"[SEP] 失敗，改用原始音訊: {e}")
                        t0 = time.time()
                    segs, _ = self.model.transcribe(audio, **self._kw_final())
                    text = "".join(s.text for s in segs).strip()
                    dt = time.time() - t0
                    rtf = dt / max(dur, 1e-6)  # 實時比（越小越快）
                    if self.cfg.get("drop_repeated_segments", True) \
                            and text and text == self.last_final:
                        self.console.write(f"[ASR] 丟棄重複輸出: {text[:24]}")
                        self.publish("drop", {"seq": seq, "end_ts": round(end_ts, 3)})
                        continue
                    self.last_final = text
                    self.console.write(
                        f"[{now_ts()}] ASR #{seq} 語音{dur:.1f}s{sep_note} "
                        f"解碼{dt:.1f}s (rtf {rtf:.2f}) JA {text}")
                    self.publish("final_ja", {"seq": seq, "ja": text,
                                              "dur": round(dur, 2),
                                              "decode": round(dt, 2),
                                              "start_ts": round(start_ts, 3),
                                              "end_ts": round(end_ts, 3)})
            except Exception as e:
                self.console.write(f"[ASR] 轉錄失敗: {e}")
            finally:
                self.busy = False


# --------------------------------------------------------------------------- #
# 短句合併緩衝（ASR final_ja -> 合併後送翻譯與字幕）
# --------------------------------------------------------------------------- #

class SegmentMerger:
    """在 ASR 定稿後合併過短片段，避免碎句誤譯同時控制最大延遲。"""

    def __init__(self, cfg: dict, on_emit, on_preview=None, use_timer: bool = True):
        self.enabled = bool(cfg.get("enabled", True))
        self.short_sec = float(cfg.get("short_seconds", 1.5))
        self.max_gap_sec = float(cfg.get("max_gap_seconds", 0.8))
        self.flush_min_sec = float(cfg.get("flush_min_seconds", 2.0))
        self.max_delay_sec = float(cfg.get("max_delay_seconds", 3.0))
        self.end_chars = str(cfg.get("sentence_end_chars", "。！？!?"))
        self.on_emit = on_emit
        self.on_preview = on_preview
        self.use_timer = use_timer
        self._lock = threading.Lock()
        self._pending: dict | None = None
        self._timer: threading.Timer | None = None
        self._closed = False

    def _ends_sentence(self, text: str) -> bool:
        stripped = text.strip().rstrip("」』\"'）)")
        return bool(stripped) and stripped[-1] in self.end_chars

    @staticmethod
    def _join_ja(parts: list[str]) -> str:
        out = ""
        for p in parts:
            p = p.strip()
            if not p:
                continue
            if out and out[-1].isascii() and out[-1].isalnum() \
                    and p[0].isascii() and p[0].isalnum():
                out += " " + p
            else:
                out += p
        return out

    def _cancel_timer_locked(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _pop_pending_locked(self) -> dict | None:
        self._cancel_timer_locked()
        p = self._pending
        self._pending = None
        if p is None:
            return None
        return {
            "seq": p["seq"],
            "ja": self._join_ja(p["parts"]),
            "dur": round(p["dur"], 2),
            "decode": round(p["decode"], 2),
            "start_ts": round(p["start_ts"], 3),
            "end_ts": round(p["end_ts"], 3),
            "merged_count": p["merged_count"],
            "source_seqs": list(p["source_seqs"]),
        }

    def _on_timeout(self):
        item = None
        with self._lock:
            if self._closed or self._pending is None:
                return
            item = self._pop_pending_locked()
        if item is not None:
            self.on_emit(item)

    def _schedule_timer_locked(self, now_wall: float):
        self._cancel_timer_locked()
        if not self.use_timer or self._closed or self._pending is None:
            return
        elapsed = max(0.0, now_wall - self._pending["created_wall"])
        remaining = max(0.0, self.max_delay_sec - elapsed)
        # 單獨短語不需等滿 max_delay_sec，保留 max_gap_sec + 1.2s 供下段 VAD+ASR 完成
        idle_wait = min(self.max_delay_sec, self.max_gap_sec + 1.2)
        delay = max(0.05, min(idle_wait, remaining))
        t = threading.Timer(delay, self._on_timeout)
        t.daemon = True
        self._timer = t
        t.start()

    def push(self, data: dict, now_wall: float | None = None):
        ja = (data.get("ja") or "").strip()
        if not ja:
            return
        seq = int(data["seq"])
        dur = float(data.get("dur", 0.0))
        decode = float(data.get("decode", 0.0))
        start_ts = float(data.get("start_ts", 0.0))
        end_ts = float(data.get("end_ts", start_ts + dur))

        if not self.enabled:
            self.on_emit({
                **data,
                "ja": ja,
                "merged_count": 1,
                "source_seqs": [seq],
            })
            return

        now = time.monotonic() if now_wall is None else float(now_wall)
        to_emit: list[dict] = []
        preview: tuple[int, str] | None = None

        with self._lock:
            if self._closed:
                return
            merged_into_pending = False
            if self._pending is not None:
                gap = max(0.0, start_ts - self._pending["end_ts"])
                elapsed = now - self._pending["created_wall"]
                if gap <= self.max_gap_sec and elapsed < self.max_delay_sec:
                    self._pending["parts"].append(ja)
                    self._pending["source_seqs"].append(seq)
                    self._pending["seq"] = seq
                    self._pending["dur"] += dur
                    self._pending["decode"] += decode
                    self._pending["end_ts"] = max(self._pending["end_ts"], end_ts)
                    self._pending["merged_count"] += 1
                    self._pending["updated_wall"] = now
                    merged_into_pending = True
                    if self._pending["dur"] >= self.flush_min_sec \
                            or self._ends_sentence(ja) \
                            or (now - self._pending["created_wall"]) >= self.max_delay_sec:
                        item = self._pop_pending_locked()
                        if item is not None:
                            to_emit.append(item)
                    else:
                        self._schedule_timer_locked(now)
                        preview = (
                            self._pending["seq"],
                            self._join_ja(self._pending["parts"]),
                        )
                else:
                    # 間隔過大或已達延遲上限，先送出舊緩衝
                    item = self._pop_pending_locked()
                    if item is not None:
                        to_emit.append(item)

            if not merged_into_pending:
                if dur >= self.short_sec or self._ends_sentence(ja):
                    to_emit.append({
                        "seq": seq,
                        "ja": ja,
                        "dur": round(dur, 2),
                        "decode": round(decode, 2),
                        "start_ts": round(start_ts, 3),
                        "end_ts": round(end_ts, 3),
                        "merged_count": 1,
                        "source_seqs": [seq],
                    })
                else:
                    self._pending = {
                        "seq": seq,
                        "parts": [ja],
                        "source_seqs": [seq],
                        "dur": dur,
                        "decode": decode,
                        "start_ts": start_ts,
                        "end_ts": end_ts,
                        "merged_count": 1,
                        "created_wall": now,
                        "updated_wall": now,
                    }
                    self._schedule_timer_locked(now)
                    preview = (seq, ja)

        # 鎖外執行回呼，避免死鎖或阻塞後續推送
        for item in to_emit:
            self.on_emit(item)
        if preview is not None and self.on_preview is not None:
            self.on_preview(preview[0], preview[1])

    def flush(self):
        with self._lock:
            item = self._pop_pending_locked()
        if item is not None:
            self.on_emit(item)

    def close(self):
        with self._lock:
            self._closed = True
            item = self._pop_pending_locked()
        if item is not None:
            self.on_emit(item)

    def has_pending(self) -> bool:
        with self._lock:
            return self._pending is not None


# --------------------------------------------------------------------------- #
# 術語表管理（固定譯法 + 常見誤辨修正 + 選用 hotwords）
# --------------------------------------------------------------------------- #

class Glossary:
    """管理術語表，支援新陣列格式、物件包裝格式與舊鍵值對格式。"""

    def __init__(
        self,
        entries: list[dict] | None = None,
        *,
        misheard_enabled: bool = True,
        apply_to_partial: bool = False,
        term_as_hotwords: bool = False,
        console: Console | None = None,
    ):
        self.misheard_enabled = bool(misheard_enabled)
        self.apply_to_partial = bool(apply_to_partial)
        self.term_as_hotwords = bool(term_as_hotwords)
        self._console = console

        self.entries: list[dict] = []
        self.translations: dict[str, str] = {}
        self.misheard_map: dict[str, str] = {}
        self.hotwords: list[str] = []
        self._seen_hotwords: set[str] = set()

        for entry in (entries or []):
            self._add_entry(entry)

        self._pattern: re.Pattern | None = None
        if self.misheard_map:
            # 依長度由長到短排序，避免短詞先匹配切壞長詞
            sorted_keys = sorted(self.misheard_map.keys(), key=lambda k: (-len(k), k))
            self._pattern = re.compile("|".join(re.escape(k) for k in sorted_keys))

    def _warn(self, msg: str) -> None:
        if self._console is not None:
            self._console.write(msg)
        else:
            print(msg, flush=True)

    def _add_entry(self, entry: dict) -> None:
        term = str(entry.get("term") or "").strip()
        if not term:
            return
        translation = str(entry.get("translation") or "").strip()
        raw_misheard = entry.get("misheard")
        if isinstance(raw_misheard, str):
            raw_list = [raw_misheard]
        elif isinstance(raw_misheard, list):
            raw_list = raw_misheard
        else:
            raw_list = []

        cleaned_misheard: list[str] = []
        for item in raw_list:
            if not isinstance(item, str):
                continue
            m = item.strip()
            if not m or m == term:
                continue
            existing = self.misheard_map.get(m)
            if existing is not None:
                if existing != term:
                    self._warn(
                        f"[GLOSSARY] 警告：誤辨詞 '{m}' 重複對應 '{existing}' 與 '{term}'，"
                        f"以第一筆 '{existing}' 為準"
                    )
                continue
            self.misheard_map[m] = term
            cleaned_misheard.append(m)

        if translation:
            self.translations[term] = translation
        if term not in self._seen_hotwords:
            self._seen_hotwords.add(term)
            self.hotwords.append(term)

        self.entries.append({
            "term": term,
            "translation": translation,
            "misheard": cleaned_misheard,
        })

    @staticmethod
    def _parse_data(data) -> list[dict]:
        """將新舊格式 JSON 資料正規化為詞條清單。"""
        items: list[dict] = []
        if isinstance(data, list):
            for el in data:
                if isinstance(el, dict):
                    items.append(el)
            return items

        if isinstance(data, dict):
            # 新物件包裝格式：{"terms": [...]} 或 {"entries": [...]}
            for list_key in ("terms", "entries"):
                if isinstance(data.get(list_key), list):
                    for el in data[list_key]:
                        if isinstance(el, dict):
                            items.append(el)
                    return items
            # 舊鍵值對格式：{"terms": {"日": "中"}} 或頂層 {"日": "中"}
            src = data.get("terms") if isinstance(data.get("terms"), dict) else data
            if isinstance(src, dict):
                for k, v in src.items():
                    if isinstance(k, str) and isinstance(v, str) \
                            and not k.startswith("_") \
                            and k.strip() and v.strip():
                        items.append({
                            "term": k.strip(),
                            "translation": v.strip(),
                            "misheard": [],
                        })
        return items

    @classmethod
    def from_config(
        cls,
        cfg: dict,
        console: Console | None = None,
        glossary_path_override: str | None = None,
    ) -> "Glossary":
        t_cfg = cfg.get("translate") or {}
        g_cfg = cfg.get("glossary") or {}
        entries: list[dict] = []

        raw_path = (glossary_path_override if glossary_path_override is not None
                    else (t_cfg.get("glossary_path") or "")).strip()
        if raw_path:
            p = Path(raw_path)
            if not p.is_absolute():
                # 優先檢查相對當前目錄（供覆寫參數用），否則相對於 BASE_DIR
                if glossary_path_override is not None and p.exists():
                    p = p.resolve()
                else:
                    p = BASE_DIR / p
            if p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    entries.extend(cls._parse_data(data))
                except Exception as e:
                    msg = f"[GLOSSARY] 名詞表載入失敗，已略過: {e}"
                    if console is not None:
                        console.write(msg)
                    else:
                        print(msg, flush=True)

        # 允許設定檔內的 translate.glossary 補充或覆寫
        inline = t_cfg.get("glossary")
        if inline is not None:
            entries.extend(cls._parse_data(inline))

        obj = cls(
            entries,
            misheard_enabled=bool(g_cfg.get("misheard_enabled", True)),
            apply_to_partial=bool(g_cfg.get("apply_to_partial", False)),
            term_as_hotwords=bool(g_cfg.get("term_as_hotwords", False)),
            console=console,
        )
        if obj.entries and console is not None:
            console.write(
                f"[GLOSSARY] 已載入名詞表：固定譯法 {len(obj.translations)} 條，"
                f"誤辨規則 {len(obj.misheard_map)} 條"
            )
        return obj

    def apply_misheard(
        self,
        text: str,
        is_partial: bool = False,
    ) -> tuple[str, list[tuple[str, str]]]:
        """將文本中的常見誤辨寫法替換為正確寫法（單次掃描，長詞優先）。"""
        if not text or not self.misheard_enabled:
            return text, []
        if is_partial and not self.apply_to_partial:
            return text, []
        if self._pattern is None:
            return text, []

        hits: list[tuple[str, str]] = []

        def _replace(match: re.Match) -> str:
            matched = match.group(0)
            target = self.misheard_map[matched]
            hits.append((matched, target))
            return target

        fixed = self._pattern.sub(_replace, text)
        return fixed, hits


# --------------------------------------------------------------------------- #
# 翻譯執行緒（llama.cpp + OpenCC）
# --------------------------------------------------------------------------- #

class Translator(threading.Thread):
    def __init__(self, cfg: dict, out_cfg: dict, console: Console, job_q: "queue.Queue",
                 publish, gate: FinalGate, glossary: Glossary | None = None):
        super().__init__(daemon=True, name="llm")
        self.cfg = cfg
        self.out_cfg = out_cfg
        self.console = console
        self.q = job_q
        self.publish = publish
        self.gate = gate
        self.llm = None
        self.busy = False
        self.load_failed = False
        self.context_enabled = bool(cfg.get("context_enabled", True))
        history_turns = max(0, int(cfg.get("history_turns", 3)))
        self.hist: deque = deque(maxlen=history_turns)
        self.converter = None
        if glossary is not None:
            self.glossary = dict(glossary.translations)
        else:
            self.glossary = Glossary.from_config(
                {"translate": cfg}, console=self.console
            ).translations
        self.system_prompt = self._build_system_prompt()

    def _build_system_prompt(self) -> str:
        if not self.glossary:
            return SYSTEM_PROMPT
        lines = [SYSTEM_PROMPT, "", "固定譯法（遇到以下詞彙時務必採用指定譯法）："]
        for ja, zh in self.glossary.items():
            lines.append(f"- {ja} -> {zh}")
        return "\n".join(lines)

    def stop(self):
        self.q.put(None)

    def _load(self) -> bool:
        import llama_cpp
        from opencc import OpenCC
        self.converter = OpenCC(self.out_cfg.get("opencc_config", "s2twp"))
        path = Path(self.cfg["gguf_path"])
        if not path.is_absolute():
            path = BASE_DIR / path
        path = path.resolve()
        if not path.exists():
            self.console.write(f"[LLM] 找不到模型檔: {path}（請先執行 setup_env.bat）")
            self.publish("fatal", {"stage": "llm_load", "error": f"missing {path}"})
            return False
        n_threads = int(self.cfg.get("n_threads", -1))
        if n_threads <= 0:
            n_threads = os.cpu_count() or 4
        n_gpu_layers = int(self.cfg.get("n_gpu_layers", 0))
        if n_gpu_layers > 0:
            # CPU wheel 沒有 GPU offload，n_gpu_layers 會被忽略；先提醒避免誤判
            try:
                if not llama_cpp.llama_supports_gpu_offload():
                    self.console.write(
                        "[LLM] 目前安裝的 llama-cpp-python 不支援 GPU offload"
                        "（CPU wheel），n_gpu_layers 不會生效；"
                        "請參考 README〈全掛 GPU〉")
            except Exception:
                pass
        t0 = time.time()
        self.console.write(
            f"[LLM] 載入 {path.name}（CPU 執行緒 {n_threads}，"
            f"GPU 層 {n_gpu_layers}）…")
        self.llm = llama_cpp.Llama(
            model_path=str(path),
            n_ctx=int(self.cfg.get("n_ctx", 4096)),
            n_threads=n_threads,
            n_gpu_layers=n_gpu_layers,
            verbose=False,
        )
        self.console.write(f"[LLM] 模型就緒（{time.time() - t0:.1f}s）")
        return True

    def _sanitize(self, text: str) -> str:
        text = text.strip()
        text = text.strip("` \t\r\n")
        text = text.strip("「」『』\"'")
        # 常見的說明性前綴丟掉
        for pre in ("譯文：", "译文：", "訳:", "翻譯:", "翻译:",
                    "當前句：", "当前句：", "中：", "中文："):
            if text.startswith(pre):
                text = text[len(pre):].strip()
        return self.converter.convert(text).strip()

    def _build_user_prompt(self, text: str, use_history: bool) -> str:
        if not (use_history and self.context_enabled and len(self.hist) > 0):
            return text
        lines = ["【前文參考（僅供理解語境，不要翻譯）】"]
        for prev_ja, prev_zh in self.hist:
            lines.append(f"日：{prev_ja} / 中：{prev_zh}")
        lines.append("")
        lines.append("【當前句（只翻譯這一句）】")
        lines.append(text)
        return "\n".join(lines)

    def _translate(self, text: str, max_tokens: int | None = None,
                   use_history: bool = True) -> str:
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": self._build_user_prompt(text, use_history)},
        ]
        n_max = int(max_tokens if max_tokens is not None
                    else self.cfg.get("max_tokens", 200))
        resp = self.llm.create_chat_completion(
            messages,
            max_tokens=n_max,
            temperature=float(self.cfg.get("temperature", 0.15)),
            top_p=0.9,
            repeat_penalty=1.05,
        )
        zh = self._sanitize(resp["choices"][0]["message"]["content"] or "")
        if not re.search(r"[\u4e00-\u9fff]", zh):
            # 譯文完全沒有中文字（如輸出英文），加強指令重試一次
            retry = self.llm.create_chat_completion(
                messages + [{"role": "assistant", "content": zh},
                            {"role": "user",
                             "content": "上面不是中文。只用繁體中文重新翻譯原文，"
                                        "其他什麼都不要輸出。"}],
                max_tokens=n_max,
                temperature=0.1,
                top_p=0.9,
                repeat_penalty=1.05,
            )
            cjk = self._sanitize(
                retry["choices"][0]["message"]["content"] or "")
            if re.search(r"[\u4e00-\u9fff]", cjk):
                zh = cjk
        return zh

    def run(self):
        loaded = False
        while True:
            job = self.q.get()
            if job is None:
                return
            if len(job) >= 4:
                kind, seq, text, meta = job[0], job[1], job[2], (job[3] or {})
            else:
                kind, seq, text = job
                meta = {}
            # 有 final 在排隊時，排隊中的 partial 讓位（partial 只是過渡顯示）
            if kind == "partial" and self.gate.any():
                continue
            if kind == "final_ja":
                self.gate.done()
            self.busy = True
            try:
                if not loaded:
                    if not self._load():
                        self.load_failed = True
                        return
                    loaded = True
                    if kind == "warmup":
                        continue
                t0 = time.time()
                if kind == "final_ja":
                    zh = self._translate(text)
                else:
                    # partial 不用歷史、限制長度：省 prefill 時間，反正會被定稿取代
                    zh = self._translate(
                        text, max_tokens=int(self.cfg.get("partial_max_tokens", 96)),
                        use_history=False)
                dt = time.time() - t0
                if kind == "final_ja" and zh:
                    self.hist.append((text, zh))
                out_stage = "final_zh" if kind == "final_ja" else "partial"
                payload = {"seq": seq, "ja": text, "zh": zh, "t": round(dt, 2)}
                if out_stage == "final_zh" and "start_ts" in meta and "end_ts" in meta:
                    payload["start_ts"] = round(float(meta["start_ts"]), 3)
                    payload["end_ts"] = round(float(meta["end_ts"]), 3)
                self.publish(out_stage, payload)
            except Exception as e:
                self.console.write(f"[LLM] 翻譯失敗: {e}")
            finally:
                self.busy = False


# --------------------------------------------------------------------------- #
# 事件廣播（worker 執行緒 -> asyncio WS clients）
# --------------------------------------------------------------------------- #

class Broadcaster:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.clients: dict = {}
        self.captures: set = set()
        self.segments = 0

    async def register(self, ws) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.clients[ws] = q
        return q

    async def unregister(self, ws):
        self.clients.pop(ws, None)

    def publish(self, stage: str, data: dict):
        event = {"stage": stage,
                 "ts": datetime.now().strftime("%H:%M:%S"), **data}
        if stage == "final_zh":
            self.segments += 1
        if not self.clients:
            return
        try:
            self.loop.call_soon_threadsafe(self._push, event)
        except RuntimeError:
            pass

    def _push(self, event: dict):
        for q in list(self.clients.values()):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


# --------------------------------------------------------------------------- #
# 本機影音檔輸入（PyAV 抽音軌與探測）
# --------------------------------------------------------------------------- #

class MediaInputError(Exception):
    """不支援的影音格式、無音軌或無法解碼。"""


def probe_media_audio(path: Path) -> dict:
    """檢查影音檔是否含有可解碼音軌，並取得基本資訊與總時長（秒）。"""
    import av

    if not path.exists() or not path.is_file():
        raise MediaInputError(f"找不到影音檔: {path}")

    container = None
    try:
        container = av.open(str(path))
    except Exception as e:
        raise MediaInputError(f"不支援的影音格式或檔案損毀: {path.name} ({e})") from e

    try:
        if not container.streams.audio:
            raise MediaInputError(f"檔案不含音軌: {path.name}")

        stream = container.streams.audio[0]
        duration_sec: float | None = None
        if stream.duration is not None and stream.time_base is not None:
            dur = float(stream.duration * stream.time_base)
            if dur > 0:
                duration_sec = dur
        elif container.duration is not None:
            dur = float(container.duration / av.time_base)
            if dur > 0:
                duration_sec = dur

        has_frame = False
        try:
            for packet in container.demux(stream):
                for _frame in packet.decode():
                    has_frame = True
                    break
                if has_frame:
                    break
        except Exception as e:
            raise MediaInputError(f"音軌解碼失敗: {path.name} ({e})") from e

        if not has_frame:
            raise MediaInputError(f"音軌無法解碼或內容為空: {path.name}")

        return {
            "duration_sec": duration_sec,
            "sample_rate": int(stream.codec_context.rate or 0),
            "channels": int(stream.codec_context.channels or 0),
            "codec": str(stream.codec_context.name),
            "format": str(container.format.name),
        }
    finally:
        container.close()


def decode_media_audio(
    path: Path,
    target_sr: int,
    sink,
    realtime: bool,
    on_progress=None,
) -> float:
    """使用 PyAV 抽取第一條音軌並轉為 target_sr mono int16，回傳總秒數。"""
    import av

    container = av.open(str(path))
    total_samples = 0
    try:
        if not container.streams.audio:
            raise MediaInputError(f"檔案不含音軌: {path.name}")
        stream = container.streams.audio[0]
        to_sr = av.AudioResampler(format="s16", layout="mono", rate=target_sr)

        def _emit(resampled_frames):
            nonlocal total_samples
            for rf in resampled_frames:
                chunk = rf.to_ndarray().reshape(-1).astype(np.int16)
                if len(chunk) == 0:
                    continue
                sink(chunk)
                total_samples += len(chunk)
                if on_progress is not None:
                    on_progress(total_samples / target_sr)
                if realtime:
                    time.sleep(len(chunk) / target_sr)

        for packet in container.demux(stream):
            for frame in packet.decode():
                _emit(to_sr.resample(frame))
        # 沖出 resampler 殘餘緩衝樣本
        _emit(to_sr.resample(None))
    finally:
        container.close()

    if total_samples <= 0:
        raise MediaInputError(f"音軌內容為空: {path.name}")
    return total_samples / target_sr


def wav_source(path: Path, sr_in: int, sink, realtime: bool):
    """相容包裝：解碼音訊檔 -> s16 mono @sr_in -> 逐塊交給 sink。"""
    decode_media_audio(path, sr_in, sink, realtime)


# --------------------------------------------------------------------------- #
# 主程式
# --------------------------------------------------------------------------- #

HTML = """<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<title>即時日→中字幕</title>
<style>
html,body {{ margin:0; height:100%; overflow:hidden; {bg}; font-family:"Microsoft JhengHei",sans-serif; }}
.wrap {{ display:flex; flex-direction:column; justify-content:flex-end; height:100%; box-sizing:border-box; padding:10px 14px; gap:10px; }}
#partial {{ order:999; }}
.entry {{ {border}; padding:4px 6px; {shadow} }}
.ja {{ color:#9aa0a6; font-size:14px; line-height:1.35; }}
.zh {{ color:#fff; font-size:22px; line-height:1.5; font-weight:600; }}
.partial {{ opacity:.55; }}
.head {{ position:fixed; top:6px; left:16px; color:#7c828a; font-size:12px; }}
a {{ color:#8ab4f8; }}
{extra_style}
</style></head>
<body>
{header}
<div class="wrap" id="wrap">
<div class="entry partial" id="partial" style="display:none">
  <div class="ja" id="pja"></div><div class="zh" id="pzh"></div>
</div>
</div>
<script>
const wrap = document.getElementById('wrap');
const pb = document.getElementById('partial');
const pja = document.getElementById('pja');
const pzh = document.getElementById('pzh');
const MAX = {max_lines};
function clearPartial() {{ pb.style.display = 'none'; }}
function pushEntry(e) {{
  const d = document.createElement('div');
  d.className = 'entry';
  d.innerHTML = '<div class="ja"></div><div class="zh"></div>';
  d.children[0].textContent = e.ja;
  d.children[1].textContent = e.zh;
  wrap.appendChild(d);
  while (wrap.querySelectorAll('.entry:not(.partial)').length > MAX)
    wrap.querySelector('.entry:not(.partial)').remove();
}}
const ws = new WebSocket('ws://' + location.host + '/events');
ws.onmessage = (ev) => {{
  const e = JSON.parse(ev.data);
  if (e.stage === 'final_zh') {{
    pushEntry(e);
    clearPartial();
  }} else if (e.stage === 'partial') {{
    pb.style.display = '';
    pja.textContent = e.ja || '';
    pzh.textContent = e.zh ? e.zh : '（辨識中…）';
  }}
}};
</script></body></html>"""


def push_int16(state, x_int16: np.ndarray):
    """重取樣 -> 16k 交給 VAD 佇列（ingest WS 與 WAV 模擬共用）。"""
    block = state["rs"].push(x_int16)
    if len(block):
        state["pcm_q"].put(block)


def render_page(style: str, max_lines: int) -> str:
    if style == "obs":
        bg = "background:transparent"
        header = ""
        border = "border:none"
        shadow = "text-shadow:0 0 4px rgba(0,0,0,.95),0 1px 2px rgba(0,0,0,.95)"
        extra_style = ""
    elif style == "mini":
        # 迷你視窗：黑底、省空間的字級、無頁首
        bg = "background:#0e0e12"
        header = ""
        border = "border:none"
        shadow = ""
        extra_style = (".wrap{{padding:6px 10px;gap:5px}}"
                       ".zh{{font-size:15px;line-height:1.45}}"
                       ".ja{{font-size:10px}}")
    else:
        bg = "background:#141418"
        header = ('<div class="head">live-jp-zh 即時日→中字幕　'
                  '<a href="/?mini=1" target="_blank">迷你視窗</a>　'
                  '<a href="/?obs=1" target="_blank">OBS 透明版</a></div>')
        border = "border-top:1px solid #26262c"
        shadow = ""
        extra_style = ""
    return HTML.format(bg=bg, header=header, border=border, shadow=shadow,
                       max_lines=max_lines, extra_style=extra_style)


async def ingest_handler(request, state) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
    await ws.prepare(request)
    if state["ingest_ws"] is not None:
        await ws.send_json({"stage": "error", "text": "已有音訊來源連線中"})
        await ws.close()
        return ws
    state["ingest_ws"] = ws
    state["console"].write(f"[S] 音訊來源已連線 {request.remote}")
    hello = None
    resampler = None
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    hello = json.loads(msg.data)
                except Exception:
                    hello = None
                if not hello or hello.get("format") != "pcm_s16le" \
                        or int(hello.get("channels", 0)) != 1:
                    await ws.send_json({"stage": "error",
                                        "text": "hello 需 format=pcm_s16le, channels=1"})
                    await ws.close()
                    return ws
                sr = int(hello.get("sr", 0))
                if sr not in (16000, 24000, 32000, 44100, 48000, 96000):
                    await ws.send_json({"stage": "error", "text": f"不支援取樣率 {sr}"})
                    await ws.close()
                    return ws
                resampler = StreamingResampler(sr, TARGET_SR)
                state["rs"] = resampler
                state["console"].write(
                    f"[S] 音訊輸入 {sr} Hz -> {TARGET_SR} Hz"
                    + ("（整數抽取）" if resampler.exact else "（區塊 resample_poly）"))
            elif msg.type == WSMsgType.BINARY:
                if hello is None or state["rs"] is None:
                    continue
                x = np.frombuffer(msg.data, dtype=np.int16)
                if 0 < len(x) <= INGEST_SAMPLE_RATE * 2:
                    push_int16(state, x)
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        state["ingest_ws"] = None
        state["console"].write("[S] 音訊來源已離線")
    return ws


async def run(args) -> int:
    cfg = load_config(Path(args.config).resolve())
    host = str(get(cfg, "server", "host", default="127.0.0.1"))
    port = args.port if args.port else int(get(cfg, "server", "port", default=8850))
    if args.host:
        host = args.host
    if host not in ("127.0.0.1", "localhost"):
        print("server.host 僅允許 127.0.0.1 / localhost（本機工具不對外開放）")
        return 1

    # 離線影音輸入：先驗證檔案與音軌，失敗即中止，避免載入模型或產生空 log / 空 SRT
    media_path: Path | None = None
    media_info: dict | None = None
    offline_realtime = bool(getattr(args, "realtime", False)) and not bool(args.no_realtime)
    if args.wav:
        media_path = Path(args.wav).resolve()
        try:
            media_info = probe_media_audio(media_path)
        except MediaInputError as e:
            print(f"[ERROR] {e}", flush=True)
            return 1

    loop = asyncio.get_running_loop()
    broadcaster = Broadcaster(loop)

    session_name = datetime.now().strftime("%Y%m%d_%H%M%S")
    transcript_dir = BASE_DIR / str(get(cfg, "output", "transcript_dir",
                                        default="transcript"))
    console = Console(transcript_dir / f"{session_name}.log")
    console.write(f"[S] 即時日→中字幕 HTTP/WS 於 http://{host}:{port}/")
    console.write(f"[S] 記錄檔 {transcript_dir / (session_name + '.log')}")

    max_lines = int(get(cfg, "output", "max_lines_on_page", default=12))

    state = {"console": console, "pcm_q": queue.Queue(), "ingest_ws": None,
             "rs": None}
    asr_q: "queue.Queue" = queue.Queue()
    trans_q: "queue.Queue" = queue.Queue()
    counters = {"seq": 0}
    asr_gate = FinalGate()
    llm_gate = FinalGate()

    # 人聲分離（歌曲模式）：模型缺檔時自動下載並驗證 SHA256
    separator = None
    sep_cfg = cfg.get("separation") or {}
    if bool(sep_cfg.get("enabled", False)):
        try:
            from vocal_sep import VocalSeparator
            model_path = str(BASE_DIR / str(sep_cfg.get(
                "model_path", "models/separation/UVR-MDX-NET-Inst_HQ_3.onnx")))
            VocalSeparator.ensure_model(
                model_path,
                str(sep_cfg.get("model_url",
                                "https://github.com/TRvlvr/model_repo/releases/"
                                "download/all_public_uvr_models/"
                                "UVR-MDX-NET-Inst_HQ_3.onnx")),
                str(sep_cfg.get("model_sha256",
                                "317554b07fe1ea5279a77f2b1520a41ea4b93432560c4ffd"
                                "08792c30fddf9adc")),
                console)
            separator = VocalSeparator(
                model_path, device=str(sep_cfg.get("device", "cpu")),
                overlap=float(sep_cfg.get("overlap", 0.25)),
                compensate=float(sep_cfg.get("compensate", 1.022)),
                console=console)
            console.write(f"[SEP] 人聲分離啟用（{Path(model_path).name}，"
                          f"device={sep_cfg.get('device', 'cpu')}）")
        except Exception as e:
            console.write(f"[SEP] 分離模型載入失敗，已停用: {e}")
            separator = None

    enable_translate = bool(cfg["translate"].get("enabled", True))
    skip_threshold = int(cfg["translate"].get("skip_if_pending", 3))
    glossary = Glossary.from_config(cfg, console=console)
    extra_hw = glossary.hotwords if glossary.term_as_hotwords else []
    if extra_hw:
        console.write(f"[GLOSSARY] 已將 {len(extra_hw)} 個術語加入 ASR hotwords")

    export_cfg = cfg.get("export") or {}
    srt_enabled = bool(export_cfg.get("srt_enabled", False)) or bool(args.srt) or bool(args.srt_out)
    raw_srt_mode = (args.srt_mode or str(export_cfg.get("srt_mode", "bilingual"))).strip().lower()
    if raw_srt_mode not in VALID_SRT_MODES:
        console.write(f"[SRT] 無效的 export.srt_mode '{raw_srt_mode}'，改用預設 'bilingual'")
        srt_mode = "bilingual"
    else:
        srt_mode = raw_srt_mode

    srt_writer: SrtWriter | None = None
    if srt_enabled:
        if args.srt_out:
            srt_path = Path(args.srt_out)
            if not srt_path.is_absolute():
                srt_path = (Path.cwd() / srt_path).resolve()
            else:
                srt_path = srt_path.resolve()
            protected = {os.path.normcase(os.path.realpath(str(Path(args.config).resolve())))}
            if media_path is not None:
                protected.add(os.path.normcase(os.path.realpath(str(media_path))))
            if os.path.normcase(os.path.realpath(str(srt_path))) in protected:
                console.write(f"[SRT] 拒絕覆寫輸入或設定檔: {srt_path}")
                console.close()
                return 1
        else:
            srt_path = transcript_dir / f"{session_name}.srt"
        srt_writer = SrtWriter(srt_path, mode=srt_mode)
        console.write(f"[SRT] 字幕匯出啟用（模式: {srt_mode}），路徑: {srt_path}")
    elif media_path is not None:
        console.write(
            "[SRT] 目前未啟用 SRT 匯出（export.srt_enabled=false）；"
            "若要輸出 .srt 請加上 --srt 或 --srt-out <檔案>"
        )

    progress = {
        "decoded_sec": 0.0,
        "total_sec": media_info["duration_sec"] if media_info else None,
        "asr_sec": 0.0,
        "done_sec": 0.0,
    }

    def on_utterance(audio: np.ndarray, dur: float,
                     start_ts: float = 0.0, end_ts: float = 0.0):
        counters["seq"] += 1
        asr_gate.add()
        asr_q.put(("final", counters["seq"], audio, dur, start_ts, end_ts))

    def on_partial_tick(audio: np.ndarray):
        # 離線全速轉檔不跑 partial，減少無謂解碼與翻譯
        if media_path is not None and not offline_realtime:
            return
        if asr_gate.any():
            return  # 已切句、final 待解，不必再做 provisional
        asr_q.put(("partial", counters["seq"] + 1, audio, 0.0, 0.0, 0.0))

    def emit_final_ja(data: dict):
        raw_ja = data["ja"]
        if int(data.get("merged_count", 1)) > 1:
            console.write(
                f"[{now_ts()}] MRG #{data['seq']} "
                f"(併{data['merged_count']}段 語音{data['dur']:.1f}s) "
                f"JA {raw_ja}"
            )
        # 在短句合併完成後、送翻譯前執行常見誤辨替換；log 保留原始 ASR 與修正後文本
        fixed_ja, hits = glossary.apply_misheard(raw_ja, is_partial=False)
        if hits:
            console.write(f"[{now_ts()}] FIX #{data['seq']} JA {fixed_ja}")
        start_ts = float(data.get("start_ts", 0.0))
        end_ts = float(data.get("end_ts", start_ts + float(data.get("dur", 0.0))))
        if enable_translate:
            llm_gate.add()
            trans_q.put(("final_ja", data["seq"], fixed_ja,
                         {"start_ts": start_ts, "end_ts": end_ts}))
        elif srt_writer is not None:
            srt_writer.add(start_ts, end_ts, fixed_ja, "")
        broadcaster.publish("final_ja", {
            "seq": data["seq"],
            "ja": fixed_ja,
            "dur": round(float(data.get("dur", 0.0)), 2),
            "decode": round(float(data.get("decode", 0.0)), 2),
        })

    def on_merge_preview(seq: int, text: str):
        # 暫存等待合併期間維持日文預覽，避免畫面空白
        preview_ja, _ = glossary.apply_misheard(text, is_partial=True)
        broadcaster.publish("partial", {"seq": seq, "ja": preview_ja, "t": 0.0})

    merge_cfg = cfg.get("merge") or {}
    merger = SegmentMerger(merge_cfg, emit_final_ja, on_merge_preview)
    if merger.enabled:
        console.write(
            f"[MRG] 短句合併啟用（<{merger.short_sec}s, 間隔<={merger.max_gap_sec}s, "
            f">={merger.flush_min_sec}s送出, 上限{merger.max_delay_sec}s）"
        )
    else:
        console.write("[MRG] 短句合併已停用")

    def asr_publish(stage: str, data: dict):
        # ASR 事件 -> 合併緩衝 / 翻譯佇列轉發（final_ja / partial）
        if stage in ("final_ja", "drop"):
            progress["asr_sec"] = max(
                progress["asr_sec"], float(data.get("end_ts", 0.0))
            )
            if not enable_translate:
                progress["done_sec"] = max(
                    progress["done_sec"], progress["asr_sec"]
                )
        if stage == "final_ja":
            merger.push(data)
            return
        if stage == "partial":
            fixed_ja, _ = glossary.apply_misheard(
                data.get("ja", ""), is_partial=True
            )
            if fixed_ja != data.get("ja", ""):
                data = {**data, "ja": fixed_ja}
            if enable_translate and not llm_gate.any() and trans_q.qsize() < skip_threshold:
                trans_q.put(("partial", data["seq"], data["ja"]))
            console.write(f"[{now_ts()}] PR  {data.get('ja', '')}  ({data.get('t')}s)",
                          to_file=False)
        broadcaster.publish(stage, data)

    def llm_publish(stage_out: str, data: dict):
        # LLM 事件（final_zh / 含 zh 的 partial）只輸出，不再回饋佇列
        if stage_out == "final_zh":
            progress["done_sec"] = max(
                progress["done_sec"], float(data.get("end_ts", 0.0))
            )
            console.write(f"[{now_ts()}] ZH  {data['zh']}  (LLM {data.get('t')}s)")
            if srt_writer is not None:
                srt_writer.add(
                    float(data.get("start_ts", 0.0)),
                    float(data.get("end_ts", 0.0)),
                    str(data.get("ja", "")),
                    str(data.get("zh", "")),
                )
        else:
            console.write(f"[{now_ts()}] PRZ {data.get('zh', '')}",
                          to_file=False)
        broadcaster.publish(stage_out, data)

    asr_worker = AsrWorker(cfg["asr"], console, asr_q, asr_publish, asr_gate,
                           separator, extra_hotwords=extra_hw)
    translator = Translator(cfg["translate"], cfg["output"], console, trans_q,
                            llm_publish, llm_gate, glossary=glossary)

    vad = StreamVAD(cfg["vad"], on_utterance, on_partial_tick)

    def vad_feeder():
        while True:
            pcm = state["pcm_q"].get()
            if pcm is None:
                try:
                    vad.flush()
                except Exception as e:
                    console.write(f"[VAD] flush 失敗: {e}")
                break
            try:
                vad.feed(pcm)
            except Exception as e:
                console.write(f"[VAD] 失敗: {e}")

    # 應用路由
    def pick_style(r):
        # obs=1 透明字幕（OBS overlay）、mini=1 迷你黑底視窗
        if r.query.get("obs") == "1":
            return "obs"
        if r.query.get("mini") == "1":
            return "mini"
        return "normal"

    async def events_handler(request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        q = await broadcaster.register(ws)
        try:
            while True:
                event = await q.get()
                if event is None:
                    break
                try:
                    await ws.send_json(event)
                except Exception:
                    break  # 字幕頁已關閉，靜默解除註冊
        finally:
            await broadcaster.unregister(ws)
        return ws

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(
        text=render_page(pick_style(r), max_lines),
        content_type="text/html", charset="utf-8"))
    app.router.add_get("/events", events_handler)
    app.router.add_get("/ingest", lambda r: ingest_handler(r, state))
    app.router.add_get("/health", lambda r: web.json_response(
        {"status": "ok", "segments": broadcaster.segments,
         "capture": 1 if state["ingest_ws"] else 0}))

    asr_worker.start()
    translator.start()
    if enable_translate:
        trans_q.put(("warmup", 0, ""))
    vad_thread = threading.Thread(target=vad_feeder, daemon=True, name="vad-feed")
    vad_thread.start()

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    console.write("[S] 待命中：瀏覽器開 http://%s:%d/ 並在目標分頁點擴充功能圖示"
                  % (host, port))
    wav_state = {"done": False, "error": None}

    def media_wrapper():
        try:
            def _on_prog(sec: float):
                progress["decoded_sec"] = sec

            actual_dur = decode_media_audio(
                media_path,
                TARGET_SR,
                lambda b: state["pcm_q"].put(b.astype(np.float32) / 32768.0),
                offline_realtime,
                on_progress=_on_prog,
            )
            if progress["total_sec"] is None or actual_dur > progress["total_sec"]:
                progress["total_sec"] = actual_dur
        except Exception as e:
            wav_state["error"] = str(e)
            console.write(f"[S] 影音解碼失敗: {e}")
        wav_state["done"] = True

    def _log_progress(force: bool = False):
        tot = progress["total_sec"]
        proc = max(progress["done_sec"], progress["asr_sec"] * 0.5)
        if tot and tot > 0:
            proc_show = min(progress["done_sec"], tot) if progress["done_sec"] > 0 else min(proc, tot)
            pct = min(100.0, (proc_show / tot) * 100.0)
            console.write(
                f"[進度] 已處理 {proc_show:.1f}s / {tot:.1f}s ({pct:.0f}%) "
                f"| 解碼:{progress['decoded_sec']:.1f}s ASR待解:{asr_q.qsize()} LLM待譯:{trans_q.qsize()}",
                to_file=False,
            )
        elif force:
            console.write(
                f"[進度] 已處理 {progress['done_sec']:.1f}s / 未知 "
                f"| 解碼:{progress['decoded_sec']:.1f}s ASR待解:{asr_q.qsize()} LLM待譯:{trans_q.qsize()}",
                to_file=False,
            )

    exit_code = 0
    try:
        if media_path is not None:
            dur_desc = f"{progress['total_sec']:.1f}s" if progress["total_sec"] else "未知"
            console.write(
                f"[S] 本機影音轉錄: {media_path.name}（{media_info['codec']}, "
                f"總時長 {dur_desc}, {'1x實時' if offline_realtime else '全速'}）"
            )
            threading.Thread(target=media_wrapper, daemon=True, name="media-src").start()

            last_prog_t = time.monotonic()
            # 等音訊解碼完成，期間定期回報進度並檢查異常
            while not wav_state["done"]:
                if asr_worker.load_failed or (enable_translate and translator.load_failed):
                    exit_code = 1
                    break
                if time.monotonic() - last_prog_t >= 1.5:
                    _log_progress()
                    last_prog_t = time.monotonic()
                await asyncio.sleep(0.3)

            if wav_state["error"] or exit_code != 0:
                return 1

            state["pcm_q"].put(None)
            vad_thread.join(timeout=10.0)

            settled = 0
            while settled < 2:
                if asr_worker.load_failed or (enable_translate and translator.load_failed):
                    return 1
                if asr_q.empty() and not asr_worker.busy:
                    merger.flush()
                if (asr_q.empty() and not asr_worker.busy
                        and not merger.has_pending()
                        and trans_q.empty()
                        and (not enable_translate or not translator.busy)):
                    settled += 1
                else:
                    settled = 0
                if time.monotonic() - last_prog_t >= 1.5:
                    _log_progress()
                    last_prog_t = time.monotonic()
                await asyncio.sleep(0.5)

            tot = progress["total_sec"] or progress["decoded_sec"]
            console.write(f"[進度] 完成 {tot:.1f}s / {tot:.1f}s (100%)", to_file=False)
        else:
            try:
                while True:
                    await asyncio.sleep(3600)
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
                pass
    finally:
        asr_worker.stop()
        merger.close()
        if enable_translate:
            translator.stop()
            translator.join(timeout=10.0)
        if srt_writer is not None:
            srt_count = srt_writer.cue_count
            srt_writer.close()
            if srt_count > 0:
                console.write(f"[SRT] 已寫入 {srt_count} 段字幕至 {srt_writer.path}")
        await runner.cleanup()
        console.write(f"[S] 結束，共輸出 {broadcaster.segments} 段字幕")
        console.close()
    return exit_code


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="即時日文轉繁體中文字幕")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--wav", "--media", dest="wav", default=None,
                    help="本機影音檔離線轉錄（支援 mp4/mp3/m4a/wav 等，預設全速）")
    ap.add_argument("--wav-sr", default=48000,
                    help="相容保留參數（離線影音已自動轉 16k）")
    ap.add_argument("--realtime", action="store_true",
                    help="--wav/--media 模式改以 1x 實時節奏餵音")
    ap.add_argument("--no-realtime", action="store_true",
                    help="--wav/--media 模式不按實時節奏餵音（目前為預設）")
    ap.add_argument("--srt", action="store_true",
                    help="強制啟用同步匯出 .srt 字幕")
    ap.add_argument("--srt-mode", choices=list(VALID_SRT_MODES), default=None,
                    help="覆寫 SRT 字幕模式（bilingual / zh / ja）")
    ap.add_argument("--srt-out", default=None,
                    help="覆寫輸出 .srt 檔案路徑")
    return ap.parse_args(argv)


def main() -> int:
    if sys.platform == "win32":
        os.system("")  # 啟用主控台 ANSI
    args = parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\n[S] 已結束")
        return 0


if __name__ == "__main__":
    sys.exit(main())
