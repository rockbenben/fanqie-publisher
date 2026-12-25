# -*- coding: utf-8 -*-
"""便携 exe 的路径与子进程约定：冻结后不能再假定「旁边有 Python」。

运行: python tests/test_frozen_runtime.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import fanqie_upload as fu  # noqa: E402

FAILED = []


def check(label, cond, detail=""):
    print(("  [PASS] " if cond else "  [FAIL] ") + label
          + (f"  <- {detail}" if (detail and not cond) else ""))
    if not cond:
        FAILED.append(label)


print("== 源码运行时路径仍指向仓库 ==")
check("未冻结", not fu.is_frozen())
check("SCRIPT_DIR 是仓库根", fu.SCRIPT_DIR == ROOT, str(fu.SCRIPT_DIR))
check("RESOURCE_DIR 是仓库根", fu.RESOURCE_DIR == ROOT, str(fu.RESOURCE_DIR))
check("登录态写在仓库根", fu.AUTH_FILE == ROOT / ".auth_state.json")
check("remap 工具脚本找得到", fu.tool_module_path("remap").is_file())

print("== 源码下子进程仍走原来的工具脚本 ==")
argv = fu.tool_subprocess_argv("remap")
check("前缀是当前解释器", argv[0] == sys.executable, argv)
check("带 -u 关缓冲", "-u" in argv, argv)
check("指向 remap.py", argv[-1].endswith("remap.py"), argv)
inst = fu.playwright_install_argv()
check("装内核走 python -m playwright",
      inst[1:4] == ["-m", "playwright", "install"], inst)
check("源码运行不藏窗口", fu.subprocess_kwargs() == {})

print("== GUI 不再自己拼 python 路径 ==")
GUI = (ROOT / "fanqie_gui.py").read_text(encoding="utf-8")
check("GUI 用共用的 tool_subprocess_argv", "tool_subprocess_argv(" in GUI)
check("GUI 用共用的 playwright_install_argv", "playwright_install_argv(" in GUI)
check("GUI 不再直接 sys.executable -m playwright",
      'sys.executable, "-m", "playwright"' not in GUI)
check("GUI 子进程带上隐藏窗口参数", "subprocess_kwargs()" in GUI)

print("== 打包入口与规格文件在 ==")
check("fanqie_app.py 存在", (ROOT / "fanqie_app.py").is_file())
check("fanqie.spec 存在", (ROOT / "fanqie.spec").is_file())
check("build_exe.py 存在", (ROOT / "build_exe.py").is_file())
SPEC = (ROOT / "fanqie.spec").read_text(encoding="utf-8")
check("规格打出窗口版 fanqie", 'name="fanqie"' in SPEC)
check("规格打出命令行版 fanqie-cli", 'name="fanqie-cli"' in SPEC)
check("窗口版关闭控制台", "console=False" in SPEC)
APP = (ROOT / "fanqie_app.py").read_text(encoding="utf-8")
check("入口识别 --install-browser", "--install-browser" in APP)

print()
if FAILED:
    print(f"FAILED {len(FAILED)}: {FAILED}")
    sys.exit(1)
print("全部通过")
