#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""run_live.py: 即時日->中字幕單一啟動入口（整合 ASR 模型選擇、伺服器啟動與字幕視窗管理）"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_CHOICES = {
    "1": ("config.large-v3.json", "faster-whisper large-v3（通用模型，約 3GB）"),
    "2": ("config.json",          "KotobaWhisper v2.0-faster（日語優化，約 1.5GB）"),
    "3": ("config.all-gpu.json",  "KotobaWhisper + LLM 全掛 GPU（需 CUDA 版 llama wheel）"),
    "4": ("config.song.json",     "歌曲模式：KotobaWhisper + 人聲分離去 BGM"),
}
DEFAULT_CHOICE = "3"

CAPTION_CHOICES = {
    "1": ("py",     "Python 置頂字幕視窗（永遠在最上層，推薦）"),
    "2": ("chrome", "Chrome 迷你視窗（?mini=1 獨立視窗）"),
    "3": ("none",   "不開字幕視窗（僅啟動伺服器，適合 OBS 或自行開網頁）"),
}
DEFAULT_CAPTION_CHOICE = "1"

FALLBACK_SCREEN = (1920, 1080)
SERVER_READY_TIMEOUT = 30.0
SERVER_POLL_INTERVAL = 0.3
ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost"}

# 保留 Windows Console Control Handler 參照，避免被 GC 回收導致回呼失敗
_console_ctrl_handler_ref = None


def parse_cli_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """解析啟動器專用參數，其餘未知參數原樣轉傳給 live_translate.py。"""
    parser = argparse.ArgumentParser(
        description="即時日->中字幕整合啟動器（伺服器 + 字幕視窗）",
    )
    parser.add_argument(
        "--caption",
        choices=["py", "chrome", "none"],
        default=None,
        help="指定字幕視窗模式（py=Python 置頂視窗, chrome=Chrome 迷你視窗, none=不開啟）；指定時跳過互動選單",
    )
    parser.add_argument(
        "--caption-only",
        action="store_true",
        help="僅開啟字幕視窗，不啟動伺服器（適合誤關字幕視窗時重開）",
    )
    parser.add_argument(
        "--caption-width",
        type=int,
        default=None,
        help="覆寫字幕視窗寬度（像素，須大於 0）",
    )
    parser.add_argument(
        "--caption-height",
        type=int,
        default=None,
        help="覆寫字幕視窗高度（像素，須大於 0）",
    )
    return parser.parse_known_args(argv)


def prompt_menu(
    title: str,
    choices: dict[str, tuple[str, str]],
    default_key: str,
    prompt_label: str,
) -> tuple[str, str]:
    """顯示互動選單並回傳所選項目；非互動環境（EOF）時直接採用預設值。"""
    print("=" * 42)
    print(f"  {title}")
    print("=" * 42)
    for key, (_val, desc) in choices.items():
        print(f"[{key}] {desc}")
    print("=" * 42)

    while True:
        try:
            choice = input(f"{prompt_label}（預設 {default_key}）: ").strip()
        except EOFError:
            choice = ""
        if not choice:
            choice = default_key
            break
        if choice in choices:
            break
        print(f"  無效選項：{choice}，請重新輸入")

    return choices[choice]


def resolve_server_endpoint(config_path: str, extra_args: list[str]) -> tuple[str, int]:
    """從設定檔與轉傳參數解析本機伺服器位址與埠號，並驗證安全性。"""
    host = "127.0.0.1"
    port = 8850

    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            server_cfg = cfg.get("server") or {}
            if isinstance(server_cfg.get("host"), str) and server_cfg["host"].strip():
                host = server_cfg["host"].strip()
            if server_cfg.get("port") is not None:
                port = int(server_cfg["port"])
        except Exception:
            pass

    # 掃描轉傳參數中的 --host / --port 覆寫（比照 live_translate.py 優先權）
    i = 0
    while i < len(extra_args):
        arg = extra_args[i]
        if arg == "--host" and i + 1 < len(extra_args):
            host = extra_args[i + 1].strip()
            i += 2
            continue
        if arg.startswith("--host="):
            host = arg.split("=", 1)[1].strip()
            i += 1
            continue
        if arg == "--port" and i + 1 < len(extra_args):
            try:
                port = int(extra_args[i + 1])
            except ValueError as exc:
                print(f"[ERROR] 無效的 --port 參數: {extra_args[i + 1]}")
                raise ValueError("invalid port") from exc
            i += 2
            continue
        if arg.startswith("--port="):
            val = arg.split("=", 1)[1]
            try:
                port = int(val)
            except ValueError as exc:
                print(f"[ERROR] 無效的 --port 參數: {val}")
                raise ValueError("invalid port") from exc
            i += 1
            continue
        i += 1

    if host == "0.0.0.0":
        host = "127.0.0.1"

    if host not in ALLOWED_LOCAL_HOSTS:
        print(f"[ERROR] 僅允許本機位址 ({', '.join(sorted(ALLOWED_LOCAL_HOSTS))})，收到: {host}")
        raise ValueError(f"disallowed host: {host}")

    if not (1 <= port <= 65535):
        print(f"[ERROR] 埠號必須介於 1–65535，收到: {port}")
        raise ValueError(f"invalid port range: {port}")

    return host, port


def is_server_healthy(host: str, port: int, timeout: float = 0.8) -> bool:
    """檢查本機字幕伺服器 /health 端點是否已就緒（繞過系統代理）。"""
    url = f"http://{host}:{port}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def get_primary_screen_size() -> tuple[int, int]:
    """取得主螢幕解析度（像素）；偵測失敗時退回預設值。"""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            sw = int(user32.GetSystemMetrics(0))
            sh = int(user32.GetSystemMetrics(1))
            if sw > 0 and sh > 0:
                return sw, sh
        except Exception:
            pass
    return FALLBACK_SCREEN


def find_chrome_executable() -> str | None:
    """依常見安裝路徑與 PATH 尋找 Chrome 執行檔。"""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidates.append(os.path.join(local_app_data, "Google", "Chrome", "Application", "chrome.exe"))

    for path in candidates:
        if os.path.isfile(path):
            return path

    return shutil.which("chrome")


def launch_caption_window(
    mode: str,
    host: str,
    port: int,
    width: int | None,
    height: int | None,
) -> tuple[subprocess.Popen | None, str]:
    """依指定模式啟動字幕視窗，回傳 (Popen 物件, 模式)。"""
    if mode == "none":
        return None, mode

    if mode == "py":
        py_dir = os.path.dirname(sys.executable)
        pythonw = os.path.join(py_dir, "pythonw.exe")
        use_pythonw = os.path.isfile(pythonw)
        caption_exe = pythonw if use_pythonw else sys.executable

        cmd = [
            caption_exe,
            os.path.join(BASE_DIR, "caption_window.py"),
            "--url",
            f"ws://{host}:{port}/events",
        ]
        if width is not None:
            cmd.extend(["--width", str(width)])
        if height is not None:
            cmd.extend(["--height", str(height)])

        popen_kwargs: dict = {"cwd": BASE_DIR}
        if sys.platform == "win32" and not use_pythonw:
            # 退回 python.exe 時隱藏額外主控台視窗
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = subprocess.Popen(cmd, **popen_kwargs)
        return proc, mode

    if mode == "chrome":
        chrome_exe = find_chrome_executable()
        if not chrome_exe:
            print(f"[WARN] 找不到 Chrome，請手動開啟 http://{host}:{port}/?mini=1")
            return None, mode

        sw, sh = get_primary_screen_size()
        w = width if width is not None else (sw * 5 // 12)
        h = height if height is not None else (sh // 3)
        user_data_dir = os.path.join(
            os.environ.get("LOCALAPPDATA", BASE_DIR),
            "live-jp-zh-chrome",
        )
        cmd = [
            chrome_exe,
            f"--app=http://{host}:{port}/?mini=1",
            f"--window-size={w},{h}",
            "--window-position=30,30",
            f"--user-data-dir={user_data_dir}",
        ]
        proc = subprocess.Popen(cmd, cwd=BASE_DIR)
        return proc, mode

    return None, mode


def stop_caption_window(
    proc: subprocess.Popen | None,
    mode: str,
    lock: threading.Lock | None = None,
) -> None:
    """冪等關閉字幕視窗子程序，確保不會重複終止或誤關其他瀏覽器。"""
    def _stop() -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            if mode == "chrome" and sys.platform == "win32":
                # 僅針對獨立啟動的 Chrome 程序樹溫和關閉，避免下次出現還原分頁提示
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                try:
                    proc.wait(timeout=3)
                    return
                except subprocess.TimeoutExpired:
                    pass
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        except Exception:
            pass

    if lock is not None:
        with lock:
            _stop()
    else:
        _stop()


def install_console_close_handler(on_close) -> None:
    """Windows 下監聽主控台右上角關閉事件，連動關閉字幕視窗。"""
    global _console_ctrl_handler_ref
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

        def _handler(ctrl_type: int) -> bool:
            # 2=CTRL_CLOSE_EVENT, 5=CTRL_LOGOFF_EVENT, 6=CTRL_SHUTDOWN_EVENT
            if ctrl_type in (2, 5, 6):
                try:
                    on_close()
                except Exception:
                    pass
            # CTRL_C_EVENT(0) 與 CTRL_BREAK_EVENT(1) 一律交由 Python 正常處理
            return False

        cb = handler_type(_handler)
        if kernel32.SetConsoleCtrlHandler(cb, True):
            _console_ctrl_handler_ref = cb
    except Exception:
        pass


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass

    args, extra_args = parse_cli_args(sys.argv[1:])

    if args.caption_width is not None and args.caption_width <= 0:
        print(f"[ERROR] --caption-width 必須大於 0，收到: {args.caption_width}")
        return 1
    if args.caption_height is not None and args.caption_height <= 0:
        print(f"[ERROR] --caption-height 必須大於 0，收到: {args.caption_height}")
        return 1

    # 僅開啟字幕視窗模式
    if args.caption_only:
        if args.caption is not None:
            caption_mode = args.caption
        else:
            only_choices = {k: v for k, v in CAPTION_CHOICES.items() if k in ("1", "2")}
            caption_mode, _desc = prompt_menu(
                "僅開啟字幕視窗",
                only_choices,
                DEFAULT_CAPTION_CHOICE,
                "請選擇字幕視窗 (1-2)",
            )
        if caption_mode == "none":
            print("[INFO] --caption none：未開啟字幕視窗。")
            return 0

        default_cfg = os.path.join(BASE_DIR, "config.json")
        try:
            host, port = resolve_server_endpoint(default_cfg, extra_args)
        except ValueError:
            return 1

        _proc, _mode = launch_caption_window(
            caption_mode, host, port, args.caption_width, args.caption_height
        )
        print(f"[INFO] 已開啟字幕視窗（模式: {caption_mode}，目標: ws://{host}:{port}/events）")
        return 0

    # 正常整合啟動流程：1. 選擇 ASR 模型 -> 2. 選擇字幕視窗
    config_file, model_desc = prompt_menu(
        "即時日->中字幕  ASR 模型選擇",
        CONFIG_CHOICES,
        DEFAULT_CHOICE,
        "請輸入選項 (1-4)",
    )
    config_path = os.path.join(BASE_DIR, config_file)
    if not os.path.isfile(config_path):
        print(f"[ERROR] 找不到設定檔: {config_path}")
        return 1

    if args.caption is not None:
        caption_mode = args.caption
        caption_desc = next(
            (desc for mode, desc in CAPTION_CHOICES.values() if mode == caption_mode),
            caption_mode,
        )
    else:
        print()
        caption_mode, caption_desc = prompt_menu(
            "字幕視窗選擇",
            CAPTION_CHOICES,
            DEFAULT_CAPTION_CHOICE,
            "請輸入選項 (1-3)",
        )

    try:
        host, port = resolve_server_endpoint(config_path, extra_args)
    except ValueError:
        return 1

    if is_server_healthy(host, port):
        print(
            f"[ERROR] http://{host}:{port}/ 已有伺服器正在執行。"
            "若只需重新開啟字幕視窗，請改用：run_live.bat --caption-only"
        )
        return 1

    print(f"\n已選擇模型: {model_desc}")
    print(f"設定檔: {config_file}")
    print(f"字幕視窗: {caption_desc}")
    print("啟動伺服器...\n")

    cmd = [sys.executable, os.path.join(BASE_DIR, "live_translate.py"), "--config", config_path]
    cmd.extend(extra_args)

    server_proc = subprocess.Popen(cmd, cwd=BASE_DIR)

    caption_lock = threading.Lock()
    caption_state: dict[str, subprocess.Popen | str | None] = {
        "proc": None,
        "mode": caption_mode,
    }

    def close_linked_caption() -> None:
        stop_caption_window(
            caption_state["proc"],  # type: ignore[arg-type]
            str(caption_state["mode"]),
            caption_lock,
        )

    install_console_close_handler(close_linked_caption)

    rc = 0
    interrupted = False
    try:
        # 等待伺服器 /health 就緒後再自動開啟字幕視窗
        if caption_mode != "none":
            deadline = time.monotonic() + SERVER_READY_TIMEOUT
            launched = False
            while time.monotonic() < deadline:
                if server_proc.poll() is not None:
                    break
                if is_server_healthy(host, port):
                    proc, mode = launch_caption_window(
                        caption_mode, host, port, args.caption_width, args.caption_height
                    )
                    with caption_lock:
                        caption_state["proc"] = proc
                        caption_state["mode"] = mode
                    launched = True
                    break
                time.sleep(SERVER_POLL_INTERVAL)

            if not launched and server_proc.poll() is None:
                print("[WARN] 等待伺服器就緒逾時，仍嘗試開啟字幕視窗...")
                proc, mode = launch_caption_window(
                    caption_mode, host, port, args.caption_width, args.caption_height
                )
                with caption_lock:
                    caption_state["proc"] = proc
                    caption_state["mode"] = mode

        try:
            rc = server_proc.wait()
        except KeyboardInterrupt:
            interrupted = True
            print("\n[INFO] 正在結束伺服器...")
            try:
                rc = server_proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                server_proc.terminate()
                try:
                    rc = server_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server_proc.kill()
                    rc = server_proc.wait()
    finally:
        close_linked_caption()

    if interrupted:
        print("\n[INFO] 已由使用者中斷")
        return 130 if rc == 0 else rc

    if rc != 0:
        print(f"\n[ERROR] live_translate.py 結束碼 {rc}")
    else:
        # 雙擊啟動正常結束時保留畫面，非互動環境忽略 EOF
        try:
            input("\n按 Enter 關閉視窗...")
        except (EOFError, KeyboardInterrupt):
            pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
