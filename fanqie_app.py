#!/usr/bin/env python3
"""便携包统一入口：双击开 GUI，带参数走命令行。

源码用户继续用 fanqie_gui.py / fanqie_upload.py。打成 exe 之后没有
Python，必须有一个入口同时覆盖这两种用法，否则「章节重排」那种
GUI 拉子进程的路径会找不到解释器。

用法:
    python fanqie_app.py              打开图形界面
    python fanqie_app.py remap -h     与 fanqie_upload.py 相同的子命令
    fanqie.exe                        便携包双击
    fanqie-cli.exe audit              便携包命令行
"""
import multiprocessing
import sys
from pathlib import Path


def _is_cli_exe() -> bool:
    """fanqie-cli.exe 即使不带参数也走命令行，避免再弹出一个 GUI。"""
    if not getattr(sys, "frozen", False):
        return False
    return "cli" in Path(sys.executable).stem.lower()


def _run_gui() -> None:
    import tkinter as tk
    from tkinter import messagebox
    from fanqie_upload import setup_logging, LOG_FILE as UPLOAD_LOG_FILE, logger
    from fanqie_gui import FanqieGUI

    setup_logging(UPLOAD_LOG_FILE)
    try:
        app = FanqieGUI()
        app.run()
    except Exception as e:
        logger.exception("启动异常")
        # 窗口版 exe 没有控制台，raise 用户看不见，改用 messagebox。
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "启动异常",
                f"程序异常退出:\n{e}\n\n详细日志: {UPLOAD_LOG_FILE}")
        except Exception:
            pass


def main() -> None:
    # 冻结后 Playwright / 工具子进程可能再拉起自身，不调这个会在
    # Windows 上反复弹出新进程。
    multiprocessing.freeze_support()

    argv = sys.argv[1:]
    if argv and argv[0] == "--install-browser":
        from fanqie_upload import install_playwright_chromium
        raise SystemExit(install_playwright_chromium())

    if argv or _is_cli_exe():
        from fanqie_upload import main as cli_main
        cli_main()
        return

    _run_gui()


if __name__ == "__main__":
    main()
