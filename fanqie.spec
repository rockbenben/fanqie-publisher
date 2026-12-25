# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 规格：onedir 便携目录，窗口版 + 命令行版共用一份依赖。

为什么用 onedir 而不是 onefile：Playwright 的 Chromium 有三百多 MB，
onefile 每次启动都要解压一遍，登录会慢到像卡死。onedir 拷整个文件夹
到别的电脑就能跑。

为什么打两个 exe：GUI 必须是无窗口子系统（双击不闪黑框）；重排进度
靠子进程 stdout 管道，无窗口 exe 的 stdout 是 None，所以旁边再放一个
带控制台的 fanqie-cli.exe 专供子进程和命令行。
"""
from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = collect_all("playwright")
datas += [
    ("tools/remap/remap.py", "tools/remap"),
    ("tools/keep_ahead/keep_ahead.py", "tools/keep_ahead"),
    ("tools/clean_drafts/clean_drafts.py", "tools/clean_drafts"),
    ("fanqie_ext.py", "."),
]
hiddenimports += [
    "fanqie_gui",
    "fanqie_upload",
    "fanqie_ext",
    "tkinter",
    "tkinter.ttk",
    "tkinter.filedialog",
    "tkinter.messagebox",
    "tkinter.scrolledtext",
    "tkinter.simpledialog",
]

a = Analysis(
    ["fanqie_app.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe_gui = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="fanqie",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
exe_cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="fanqie-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe_gui,
    exe_cli,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="fanqie",
)
