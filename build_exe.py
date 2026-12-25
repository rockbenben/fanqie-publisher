#!/usr/bin/env python3
"""把本工具打成可拷到其他 Windows 电脑直接运行的便携目录。

产物: dist/fanqie/  以及 dist/fanqie-portable.zip
    fanqie.exe          双击打开图形界面（不需要本机安装 Python）
    fanqie-cli.exe      命令行 / GUI 拉起的重排子进程
    ms-playwright/      自带 Chromium，目标电脑不必再下载内核
    tools/              重排等工具脚本（日志写在这旁边）

用法:
    python build_exe.py
    或双击 build_exe.bat
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist" / "fanqie"
ZIP_PATH = ROOT / "dist" / "fanqie-portable.zip"
TOOL_NAMES = ("remap", "keep_ahead", "clean_drafts")


def run(cmd, **kwargs):
    print("+", " ".join(str(c) for c in cmd))
    subprocess.check_call(cmd, cwd=str(ROOT), **kwargs)


def find_playwright_browsers() -> Path:
    """Playwright 内核默认装在用户目录；打包时再拷进便携文件夹。"""
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    candidates = []
    if env and env != "0":
        candidates.append(Path(env))
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates.append(Path(local) / "ms-playwright")
        candidates.append(Path.home() / "AppData" / "Local" / "ms-playwright")
    else:
        candidates.append(Path.home() / ".cache" / "ms-playwright")
    for path in candidates:
        if path.is_dir() and any(path.glob("chromium*")):
            return path
    raise SystemExit(
        "找不到 Playwright Chromium。请先运行: python -m playwright install chromium")


def copy_browsers(src: Path, dest: Path) -> None:
    """只拷 Chromium / ffmpeg / winldd，不带 firefox、webkit，体积能小一截。"""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    copied = 0
    for child in src.iterdir():
        name = child.name.lower()
        if not (name.startswith("chromium")
                or name.startswith("ffmpeg")
                or name.startswith("winldd")):
            continue
        target = dest / child.name
        if child.is_dir():
            shutil.copytree(child, target)
        else:
            shutil.copy2(child, target)
        copied += 1
    if copied == 0:
        raise SystemExit(f"{src} 里没有 chromium 内核，便携包到别的电脑会打不开浏览器。")
    print(f"已复制浏览器内核 {copied} 项 → {dest}")


def copy_tools(dest_root: Path) -> None:
    """工具脚本再放一份到 exe 旁边，--daily 日志才写得到用户看得到的地方。"""
    for name in TOOL_NAMES:
        src = ROOT / "tools" / name / f"{name}.py"
        dst_dir = dest_root / "tools" / name
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst_dir / f"{name}.py")


def write_readme(dest_root: Path) -> None:
    text = (
        "番茄作家批量上传工具（便携版）\r\n"
        "\r\n"
        "把整个文件夹拷到任意 Windows 电脑，双击 fanqie.exe 即可使用，\r\n"
        "不需要安装 Python。\r\n"
        "\r\n"
        "1. 双击 fanqie.exe\r\n"
        "2. 点「登录 / 新建」，在打开的浏览器里登录番茄账号\r\n"
        "3. 选作品 → 选章节文件夹 → 开始上传\r\n"
        "\r\n"
        "登录状态、配置和日志都写在本文件夹里，换电脑时请连同\r\n"
        ".auth_*.json 一起拷贝，否则需要重新登录。\r\n"
        "\r\n"
        "命令行：fanqie-cli.exe -h\r\n"
        "若提示缺少浏览器内核：fanqie-cli.exe --install-browser\r\n"
    )
    (dest_root / "使用说明.txt").write_text(text, encoding="utf-8")


def make_zip(src_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in src_dir.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(src_dir.parent))
    print(f"已生成 {zip_path}")


def main() -> None:
    if sys.version_info < (3, 10):
        raise SystemExit("打包需要 Python 3.10+")

    run([sys.executable, "-m", "pip", "install", "-r", "requirements-build.txt"])
    run([sys.executable, "-m", "playwright", "install", "chromium"])

    # 先清掉旧产物，避免上次失败留下的半成品混进 zip。
    if DIST.exists():
        shutil.rmtree(DIST)
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "fanqie.spec"])

    if not (DIST / "fanqie.exe").is_file() or not (DIST / "fanqie-cli.exe").is_file():
        raise SystemExit("PyInstaller 没有生成 fanqie.exe / fanqie-cli.exe")

    copy_tools(DIST)
    copy_browsers(find_playwright_browsers(), DIST / "ms-playwright")
    (DIST / "chapters").mkdir(exist_ok=True)
    write_readme(DIST)
    make_zip(DIST, ZIP_PATH)
    print()
    print(f"完成。把整个文件夹拷走即可: {DIST}")
    print(f"或直接发这个压缩包: {ZIP_PATH}")


if __name__ == "__main__":
    main()
