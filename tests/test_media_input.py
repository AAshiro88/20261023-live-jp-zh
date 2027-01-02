#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本機影音檔探測、抽音軌解碼與 fail-fast 檢查單元測試。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

import av
import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import live_translate
from live_translate import (
    MediaInputError,
    decode_media_audio,
    parse_args,
    probe_media_audio,
)


def _create_media_file(
    path: Path,
    *,
    with_video: bool = False,
    with_audio: bool = True,
    audio_codec: str = "aac",
    duration_sec: float = 1.0,
) -> None:
    """使用 PyAV 建立測試用 MP4 / MP3 / M4A 檔案。"""
    container = av.open(str(path), mode="w")
    try:
        v_stream = None
        a_stream = None
        if with_video:
            v_stream = container.add_stream("mpeg4", rate=10)
            v_stream.cctx.width = 64
            v_stream.cctx.height = 64
            v_stream.cctx.pix_fmt = "yuv420p"

        if with_audio:
            sr = 44100 if audio_codec == "libmp3lame" else 48000
            a_stream = container.add_stream(audio_codec, rate=sr)
            a_stream.cctx.layout = "mono"

        if v_stream is not None:
            n_frames = max(1, int(round(duration_sec * 10)))
            for i in range(n_frames):
                vf = av.VideoFrame(64, 64, "yuv420p")
                vf.pts = i
                for pkt in v_stream.encode(vf):
                    container.mux(pkt)
            for pkt in v_stream.encode(None):
                container.mux(pkt)

        if a_stream is not None:
            sr = int(a_stream.cctx.rate)
            total = int(round(duration_sec * sr))
            t = np.arange(total, dtype=np.float32) / sr
            samples = (np.sin(2 * np.pi * 440.0 * t) * 8000.0).astype(np.int16)
            frame_size = 1024
            pts = 0
            for start in range(0, total, frame_size):
                chunk = samples[start:start + frame_size]
                if len(chunk) < frame_size:
                    chunk = np.pad(chunk, (0, frame_size - len(chunk)))
                af = av.AudioFrame.from_ndarray(chunk[None, :], format="s16", layout="mono")
                af.sample_rate = sr
                af.pts = pts
                pts += len(chunk)
                for pkt in a_stream.encode(af):
                    container.mux(pkt)
            for pkt in a_stream.encode(None):
                container.mux(pkt)
    finally:
        container.close()


class TestMediaInput(unittest.TestCase):
    def test_probe_and_decode_mp4_mp3_m4a(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cases = [
                (tmp_dir / "sample.mp4", True, "aac"),
                (tmp_dir / "sample.mp3", False, "libmp3lame"),
                (tmp_dir / "sample.m4a", False, "aac"),
            ]
            for path, with_video, codec in cases:
                _create_media_file(
                    path, with_video=with_video, with_audio=True,
                    audio_codec=codec, duration_sec=0.8,
                )
                info = probe_media_audio(path)
                self.assertIsNotNone(info["duration_sec"])
                self.assertGreater(info["duration_sec"], 0.4)

                chunks: list[np.ndarray] = []
                prog_values: list[float] = []
                decoded_sec = decode_media_audio(
                    path, 16000, chunks.append, realtime=False,
                    on_progress=prog_values.append,
                )
                self.assertGreater(decoded_sec, 0.5)
                self.assertTrue(len(prog_values) > 0)
                total_samples = sum(len(c) for c in chunks)
                self.assertEqual(chunks[0].dtype, np.int16)
                self.assertAlmostEqual(total_samples / 16000.0, decoded_sec, places=4)

    def test_probe_rejects_video_without_audio_track(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "video_only.mp4"
            _create_media_file(p, with_video=True, with_audio=False, duration_sec=0.5)
            with self.assertRaises(MediaInputError) as ctx:
                probe_media_audio(p)
            self.assertIn("不含音軌", str(ctx.exception))

    def test_probe_rejects_invalid_and_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            missing = tmp_dir / "missing.mp4"
            with self.assertRaises(MediaInputError):
                probe_media_audio(missing)

            txt = tmp_dir / "not_media.txt"
            txt.write_text("hello world", encoding="utf-8")
            with self.assertRaises(MediaInputError):
                probe_media_audio(txt)

            corrupt = tmp_dir / "corrupt.mp4"
            corrupt.write_bytes(b"not a valid mp4 payload 1234567890")
            with self.assertRaises(MediaInputError):
                probe_media_audio(corrupt)

    def test_run_fail_fast_creates_no_empty_srt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            v_only = tmp_dir / "video_only.mp4"
            _create_media_file(v_only, with_video=True, with_audio=False, duration_sec=0.5)
            txt = tmp_dir / "bad.txt"
            txt.write_text("bad", encoding="utf-8")

            for bad_input in (v_only, txt):
                srt_out = tmp_dir / "should_not_exist.srt"
                args = parse_args([
                    "--config", str(ROOT_DIR / "config.json"),
                    "--wav", str(bad_input),
                    "--srt",
                    "--srt-out", str(srt_out),
                ])
                rc = asyncio.run(live_translate.run(args))
                self.assertEqual(rc, 1)
                self.assertFalse(srt_out.exists())

    def test_cli_flags_default_full_speed_and_media_alias(self) -> None:
        args1 = parse_args(["--wav", "demo.mp4"])
        self.assertEqual(args1.wav, "demo.mp4")
        self.assertFalse(args1.realtime)

        args2 = parse_args(["--media", "song.m4a", "--realtime"])
        self.assertEqual(args2.wav, "song.m4a")
        self.assertTrue(args2.realtime)

        args3 = parse_args(["--wav", "a.wav", "--no-realtime"])
        self.assertTrue(args3.no_realtime)


if __name__ == "__main__":
    unittest.main()
