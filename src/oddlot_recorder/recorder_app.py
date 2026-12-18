"""實單紀錄器主程式（OddlotRecorder.exe）：主控台輸入金鑰 → 正式環境唯讀登入 → 錄製庫存股票的行情與你自己的委託成交
→ 13:40（或按 q＋Enter）結束 → 產生回報包 zip，寄回即可。

本程式沒有任何下單、刪單、改單功能（Shioaji 物件包在 WatchOnlyClient 白名單裡）。
你照常用自己的下單介面（APP／網頁／其他軟體）交易，本程式只在旁邊記錄。
"""

from __future__ import annotations

import argparse
import getpass
import os
import platform
import sys
import threading
from datetime import datetime
from pathlib import Path

from . import __version__
from .live_recorder import LiveRecorder, RecorderInputs, build_bundle, default_until
from .redact import Redactor

RECORDER_VERSION = __version__


def recorder_root() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) / "OddlotRecorder" if base else Path.home() / ".oddlot_recorder")


REPORT_DIR_HINT = r"%USERPROFILE%\OddlotRecorder\回報包"


def report_dir() -> Path:
    """每天的回報包都另存到這個固定資料夾（使用者資料夾底下的 OddlotRecorder／回報包），方便找、方便寄。"""
    return Path.home() / "OddlotRecorder" / "回報包"


def show_in_explorer(path: Path) -> None:
    if os.name == "nt":
        try:
            import subprocess
            subprocess.Popen(["explorer", "/select,", str(path)])   # 開資料夾並選取這個檔，直接拖進信件即可
        except Exception:  # noqa: BLE001
            pass


def _clean_path(p: str) -> str:
    return p.strip().strip('"').strip("'")


def _codes(text: str) -> tuple:
    return tuple(c.strip().upper() for c in text.replace("，", ",").split(",") if c.strip())


CTRL_V = "\x16"      # 傳統主控台（conhost）在密碼輸入時按 Ctrl+V 不會貼上，只會收到這 1 個控制字元


def read_clipboard() -> str:
    """讀 Windows 剪貼簿文字（不用 tkinter，直接呼叫 Win32 API）；非 Windows 或失敗回空字串。"""
    if os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32  # type: ignore[attr-defined]
        user32.GetClipboardData.restype = wintypes.HANDLE
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        if not user32.OpenClipboard(None):
            return ""
        try:
            handle = user32.GetClipboardData(13)          # CF_UNICODETEXT
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:  # noqa: BLE001
        return ""


def clean_secret(raw: str, clipboard=read_clipboard) -> str:
    """Ctrl+V 收到的控制字元換成剪貼簿內容，再去掉所有看不見的字元與前後空白。"""
    if CTRL_V in raw:
        raw = raw.replace(CTRL_V, clipboard())
    return "".join(ch for ch in raw if ch.isprintable()).strip()


def ask_secret(prompt: str, min_len: int, getpw=getpass.getpass, clipboard=read_clipboard, out=print,
               tries: int = 3) -> str:
    """不顯示內容地輸入；只回報收到幾個字元，太短就請對方重新貼上。"""
    for _ in range(tries):
        value = clean_secret(getpw(prompt), clipboard)
        if len(value) >= min_len:
            out(f"    已收到 {len(value)} 個字元")
            return value
        out(f"    只收到 {len(value)} 個字元，不像完整的內容。請先複製，再在這裡按「滑鼠右鍵」或 Ctrl+V 貼上，然後按 Enter。")
    raise SystemExit(f"{prompt.strip(' ：')}輸入失敗 {tries} 次，請重新開啟程式")


def ask_inputs(from_env: bool, extra: tuple) -> RecorderInputs:
    if from_env:      # 開發測試用
        inp = RecorderInputs(api_key=os.environ.get("SHIOAJI_API_KEY", ""),
                             secret_key=os.environ.get("SHIOAJI_SECRET_KEY", ""),
                             proxy=os.environ.get("ODDLOT_PROXY", ""), live=os.environ.get("ODDLOT_LIVE") == "1",
                             ca_path=os.environ.get("ODDLOT_CA_PATH", ""),
                             ca_passwd=os.environ.get("ODDLOT_CA_PASSWD", ""), extra_codes=extra)
        if not inp.api_key or not inp.secret_key:
            raise SystemExit("--from-env 需要環境變數 SHIOAJI_API_KEY／SHIOAJI_SECRET_KEY")
        return inp
    print("請輸入你自己的永豐 API 金鑰（輸入時畫面不會顯示；複製後在這裡按滑鼠右鍵或 Ctrl+V 貼上，再按 Enter；本程式不會存檔）")
    api_key = ask_secret("  API Key：", 10)
    secret = ask_secret("  Secret Key：", 10)
    proxy = input("Proxy（沒有就直接按 Enter）：").strip()
    print("憑證（.pfx）：查庫存與你的委託成交紀錄需要，強烈建議提供（只在這台電腦使用，不會存檔、不會寄出）")
    ca_path = _clean_path(input("  .pfx 憑證路徑（例如 C:\\ekey\\551\\身分證字號\\S\\Sinopac.pfx）："))
    ca_pw = ask_secret("  憑證密碼：", 1) if ca_path else ""
    more = _codes(input("除了庫存以外，還要錄哪些股票？（代號用逗號分隔，沒有就直接按 Enter）："))
    return RecorderInputs(api_key, secret, proxy, False, True, ca_path, ca_pw, extra_codes=tuple(extra) + more)


def header(sj_version: str) -> list[str]:
    return [f"OddlotRecorder 實單紀錄器 v{RECORDER_VERSION}",
            f"產生時間：{datetime.now():%Y-%m-%d %H:%M:%S}",
            f"電腦：{platform.platform()}、Python {platform.python_version()}、shioaji {sj_version}"]


def selftest() -> int:
    import shioaji as sj  # noqa: F401 — 驗證打包後原生函式庫可載入

    from .safe_client import BlockedOperation, WatchOnlyClient

    class _Dummy:
        def __getattr__(self, name):  # noqa: ANN001
            raise AssertionError("must not reach")

    for name in ("place_order", "cancel_order", "update_order", "Order", "activate_ca_and_order"):
        try:
            getattr(WatchOnlyClient(_Dummy()), name)
            print(f"selftest 失敗：{name} 沒被擋下")
            return 1
        except BlockedOperation:
            pass
    if not isinstance(read_clipboard(), str):
        print("selftest 失敗：讀剪貼簿")
        return 1
    print(f"selftest OK：OddlotRecorder {RECORDER_VERSION}（只看不下單）、shioaji {getattr(sj, '__version__', '?')}")
    return 0


def _stdin_watch(stop: threading.Event, closed: threading.Event) -> None:
    """錄製中：q＋Enter 結束。自動結束後：下一次 Enter＝關閉視窗（同一條執行緒讀，避免兩邊搶輸入）。"""
    while True:
        try:
            line = input()
        except (EOFError, KeyboardInterrupt):   # 沒有鍵盤輸入（例如排程執行）：只靠自動結束時間
            closed.set()
            return
        if stop.is_set():
            closed.set()
            return
        if line.strip().lower() in ("q", "quit", "exit", "結束"):
            stop.set()
            return
        print("（要結束請輸入 q 再按 Enter）")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="OddlotRecorder", description="實單紀錄器：錄製你自己的零整股交易與當下行情（只看不下單）")
    ap.add_argument("--until", default="13:40", help="自動結束時間 HH:MM（預設 13:40）；0＝不自動結束")
    ap.add_argument("--codes", default="", help="除了庫存以外額外錄製的代號，逗號分隔")
    ap.add_argument("--out", type=Path, default=None, help="紀錄輸出資料夾")
    ap.add_argument("--rebuild", type=Path, default=None, help="用既有紀錄資料夾重新產生回報包（程式中途當掉時用）")
    ap.add_argument("--from-env", action="store_true", help="從環境變數讀金鑰（開發用）")
    ap.add_argument("--selftest", action="store_true", help="只檢查打包是否完整，不連線")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:  # noqa: BLE001
            pass
    if args.selftest:
        return selftest()
    if args.rebuild is not None:
        import shioaji as sj
        path = build_bundle(args.rebuild, header(getattr(sj, "__version__", "?")) + ["（由 --rebuild 重建）"], Redactor(),
                            dest=report_dir())
        print(f"回報包：{path}")
        show_in_explorer(path)
        _pause()
        return 0

    print(f"實單紀錄器 v{RECORDER_VERSION}：錄製你自己下的零整股委託／成交與當下行情（本程式不會下單）\n")
    red = Redactor()
    out_dir = args.out or (recorder_root() / datetime.now().strftime("%Y%m%d_%H%M%S"))
    try:
        import shioaji as sj

        inp = ask_inputs(args.from_env, _codes(args.codes))
        red.add(inp.api_key, inp.secret_key, inp.ca_passwd, inp.proxy if "@" in inp.proxy else None)
        red.add(inp.ca_path)     # 憑證路徑常含身分證字號（格式比對也會再遮一次）
        rec = LiveRecorder(sj, inp, out_dir, red)
        print("登入中…")
        rec.connect()
    except KeyboardInterrupt:
        print("\n已中斷")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"\n無法啟動：{red(str(exc))}")
        _pause()
        return 1

    print(f"登入完成。錄製 {len(rec.contracts)} 檔：{'、'.join(f'{c} {n}' for c, n in rec.names.items()) or '（無）'}")
    if not rec.contracts:
        print("※ 庫存查不到股票、也沒有指定代號。之後只要有成交，該股票會自動加入錄製。")
    until = None if args.until in ("0", "") else default_until(datetime.now(), args.until)
    print(f"紀錄資料夾：{out_dir}")
    print(f"{'將於 ' + until.strftime('%m/%d %H:%M') + ' 自動結束' if until else '不自動結束'}；"
          "要提早結束請輸入 q 再按 Enter（或按 Ctrl+C）。請照常用你自己的下單介面交易。\n")
    stop, closed = threading.Event(), threading.Event()
    reader = threading.Thread(target=_stdin_watch, args=(stop, closed), name="stdin", daemon=True)
    reader.start()
    try:
        rec.run(stop, until=until, status=print)
    except KeyboardInterrupt:
        pass
    print("\n結束中：最後查一次委託成交、庫存、已實現損益，並產生回報包…")
    try:
        rec.finish()
    except Exception as exc:  # noqa: BLE001
        print(f"最後查詢失敗（不影響已錄的資料）：{red(str(exc))}")
    try:
        path = rec.build_bundle(header(getattr(sj, "__version__", "?")), dest=report_dir())
        print(f"\n回報包：{path}")
        print(f"（每天的回報包都放在同一個資料夾：{REPORT_DIR_HINT}，在檔案總管網址列貼上即可打開）")
        print("請只寄這個 zip 檔（裡面只有 1 個資料檔：當天委託成交、庫存張數、前後 2 分鐘行情；"
              "不含身分證、帳號、姓名、金鑰、IP、成本價、損益）。")
        print("報告放在同一個資料夾的「報告（自己看，不用寄）」，不必附加。")
        show_in_explorer(path)
    except Exception as exc:  # noqa: BLE001
        print(f"回報包產生失敗：{red(str(exc))}\n可稍後用 OddlotRecorder.exe --rebuild \"{out_dir}\" 重建。")
    if reader.is_alive():
        print("\n按 Enter 關閉視窗…")
        try:
            closed.wait()
        except KeyboardInterrupt:
            pass
    else:
        _pause()
    return 0


def _pause() -> None:
    try:
        input("\n按 Enter 關閉視窗…")
    except (EOFError, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    sys.exit(main())
