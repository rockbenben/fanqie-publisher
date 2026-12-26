# -*- coding: utf-8 -*-
"""GUI 能不能起来：构造 FanqieGUI 不许崩（零依赖，不需要 pytest）。

守的是一类很难靠单测发现的回归：**初始化顺序**。

界面是分块建的，底部行动条最先建（先 pack 的先分到空间），作品下拉框
最后才建。而行动条上那个「检查缺口 ⚠」徽标在建它的时候就要算一次——
算徽标要看当前选中的是哪本书，于是碰到了还没建出来的下拉框：
`AttributeError: 'FanqieGUI' object has no attribute 'cmb_book'`，
程序连窗口都开不出来。

这一条在审阅中真的发生过（2026-10-30 复审轮，父代理自己复审时抓到的），
所以钉在这里：任何「构造期就要读还没建出来的控件」的改动都会在这里红。

没有显示环境（headless CI）时跳过，不算失败。

运行:  python tests/test_gui_start.py
"""
import asyncio
from unittest import mock
import sys
import tempfile
import traceback
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import tkinter as tk  # noqa: E402
import fanqie_gui  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def contrast_ratio(root, foreground, background):
    """以实际 Tk 解析的颜色计算 WCAG 相对亮度，避免主题名称与硬编码不一致。"""
    def luminance(color):
        rgb = [channel / 65535 for channel in root.winfo_rgb(color)]
        rgb = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
               for v in rgb]
        return sum(v * weight for v, weight in zip(rgb, (0.2126, 0.7152, 0.0722)))
    a, b = sorted((luminance(foreground), luminance(background)))
    return (b + 0.05) / (a + 0.05)


def main():
    # 有没有显示环境？Tk 起不来就跳过，别把 headless 机器判成失败。
    probe = None
    try:
        probe = tk.Tk()
    except tk.TclError as e:
        print(f"  SKIP  没有显示环境（{e}），跳过 GUI 启动测试")
        return
    probe.destroy()

    # 状态文件/配置指到临时目录：这次测试不许碰用户自己的那两份。
    tmp = Path(tempfile.mkdtemp())
    fanqie_gui.GUI_STATE_FILE = tmp / ".gui_state.json"
    fanqie_gui.CONFIG_FILE = tmp / "config.json"

    app = None
    try:
        with mock.patch.object(fanqie_gui, "load_config", return_value=fanqie_gui.DEFAULT_CONFIG.copy()):
            app = fanqie_gui.FanqieGUI()
        check("新配置默认关闭自动建卷", not app.auto_vol_var.get())
        app.root.update_idletasks()
        check("GUI 构造成功（初始化不崩）", True)
        # 主操作文字、排期标题和进度条在实际 clam 样式中的可读性。
        style = fanqie_gui.ttk.Style(app.root)
        for role, style_name, foreground, background, threshold in (
            ("主操作", "Primary.TButton", "foreground", "background", 4.5),
            ("排期标题", "SecSched.TLabel", "foreground", "background", 4.5),
            ("进度条", "Horizontal.TProgressbar", "background", "troughcolor", 3.0),
        ):
            ratio = contrast_ratio(app.root, style.lookup(style_name, foreground),
                                   style.lookup(style_name, background))
            check(f"{role}对比度 ≥ {threshold}", ratio >= threshold, f"{ratio:.3f}:1")
        ratio = contrast_ratio(app.root, fanqie_gui.CLR_TOMATO, fanqie_gui.CLR_BASE)
        check("当前引导步骤文字对比度 ≥ 4.5", ratio >= 4.5, f"{ratio:.3f}:1")
        txt = app.btn_audit.cget("text")
        check("审计按钮文案是预期的两种之一",
              txt in (fanqie_gui.BTN_AUDIT, f"{fanqie_gui.BTN_AUDIT} ⚠"), repr(txt))
        # 引导栏那颗「下一步」按钮：展开态和收起态两个入口都得建出来，
        # 而且都注册进了同步列表——漏一个，矮屏上就没有能点的下一步了。
        check("引导栏「下一步」按钮（展开态）建出来了",
              hasattr(app, "btn_guide_cta"))
        check("引导栏「下一步」按钮（收起态）建出来了",
              hasattr(app, "btn_guide_cta_stub"))
        check("两个入口都注册进同步列表",
              len(getattr(app, "_guide_ctas", [])) == 2,
              str(getattr(app, "_guide_ctas", None)))
        # 引导栏按钮要跟「当前这一步指向的那颗按钮」说同一件事——不是恒等于
        # 主按钮：第 ① ② ③ 步指向的是登录/刷新/选文件夹，只有第 ④ 步才指主按钮。
        _step = app._compute_onboarding_step(*app._onboarding_state())
        _spec = fanqie_gui.GUIDE_CTA.get(_step)
        _target = getattr(app, _spec[0], None) if _spec else None
        _expect = (_spec[1] if (_spec and _spec[1])
                   else (_target.cget("text") if _target else ""))
        check(f"引导栏按钮跟第 {_step} 步指向的那颗按钮说同一件事",
              app.btn_guide_cta.cget("text") == _expect,
              f"{app.btn_guide_cta.cget('text')!r} vs {_expect!r}")
        # 实际点删章窗口的读取分卷，复用编辑入口的缓存应仍然能读 text。
        original = [{"text": "第一卷：初遇", "isActive": True}]
        app._volumes_cache["demo"] = original

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        with mock.patch.object(app, "_tool_precheck", return_value="demo"), \
                mock.patch.object(app.worker, "submit", side_effect=asyncio.run), \
                mock.patch.object(app, "_after", side_effect=lambda delay, cb: cb()), \
                mock.patch("fanqie_ext.run_fetch_volumes_session", return_value=[
                    {"volume_name": "第二卷：远行", "volume_id": "2"}]):
            app._on_tool_delete_chapters()
            dialog = next(w for w in app.root.winfo_children()
                          if isinstance(w, tk.Toplevel) and w.title() == "批量删除章节")
            button = next(w for w in widgets(dialog) if isinstance(w, fanqie_gui.ttk.Button)
                          and "读取分卷" in w.cget("text"))
            button.invoke()
            combo = next(w for w in widgets(dialog) if isinstance(w, fanqie_gui.ttk.Combobox))
            check("删章弹窗使用接口分卷", "第二卷：远行" in combo["values"])
            check("编辑和排期仍能使用原缓存", app._volumes_cache["demo"] == original)
            dialog.destroy()
        check("构造完没有把状态写进用户目录",
              not (REPO / ".gui_state.json.tmp").exists())
    except Exception as e:
        print("    " + traceback.format_exc().replace("\n", "\n    "))
        check("GUI 构造成功（初始化不崩）", False, f"{type(e).__name__}: {e}")
    finally:
        if app is not None:
            try:
                app.root.destroy()
            except Exception:
                pass

    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
