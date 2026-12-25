# -*- coding: utf-8 -*-
"""回归测试：自动分卷精确解析、连续性校验、锁定删章对账及 GUI 停止按钮。

零外部依赖（不需要真实浏览器或番茄账号），兼容 Python 3.10+。
逐项覆盖 PR Review 中的 5 个核心场景：
  1. 分卷筛选必须唯一确定目标 volume_id（杜绝「归途」误匹配「归途续篇」与缺卷名穿透）
  2. 每日续发发布前核查平台缺口/错位与本地章号严格连续（缺号、重复、倒序、跳过不可读文件均中止）
  3. 删章锁定已确认的 (volume_id, item_id) 清单并在执行前复核漂移 + 表格行身份核验
  4. 删除校验平台接口业务 code 与批末按 item_id 对账（覆盖弹窗关闭但接口失败、对账失败、仍在平台）
  5. GUI 批量删章与每日续发启用停止按钮，并在 _set_uploading(False) 清空取消标志前保存取消态
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fanqie_ext as fe  # noqa: E402
import fanqie_upload as fu  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"FAIL [{name}] {detail}")
    print(f"  [PASS] {name}")


def check_raises(name: str, exc_cls, fn, must_contain: str = "") -> None:
    try:
        fn()
    except exc_cls as e:
        if must_contain and must_contain not in str(e):
            raise AssertionError(f"FAIL [{name}] 异常文案缺少 {must_contain!r}: {e}")
        print(f"  [PASS] {name}")
        return
    raise AssertionError(f"FAIL [{name}] 预期抛出 {exc_cls.__name__} 但未抛出")


def test_extract_pure_volume_name() -> None:
    print("== 纯分卷名提取 ==")
    cases = [
        ("01_卷一_争命", "争命"),
        ("02_卷二_魔心", "魔心"),
        ("10_完结番外", "完结番外"),
        ("第一卷：争命", "争命"),
        ("第二卷: 魔心", "魔心"),
        ("卷三 · 烛照（第 212–260 章）", "烛照"),
        ("03-第三卷-风起云涌", "风起云涌"),
        ("一二三四五六七八九十一二三四五六七八九十", "一二三四五六七八九十一二三四五六七八九十"),
    ]
    for raw, expected in cases:
        got = fe.extract_pure_volume_name(raw)
        check(f"{raw!r} -> {expected!r}", got == expected, f"got={got!r}")


def test_issue1_unique_volume_resolution() -> None:
    print("== [问题 1] 分卷精确匹配与唯一 volume_id 解析 ==")
    # 严禁子串误匹配：「归途」不能匹配「第二卷：归途续篇」
    check("精确匹配 第一卷：归途 <-> 归途", fe.volume_names_match("第一卷：归途", "归途"))
    check("精确匹配 第一卷：归途 <-> 第一卷: 归途", fe.volume_names_match("第一卷：归途", "第一卷: 归途"))
    check("精确匹配 第一卷：归途 <-> 第一卷", fe.volume_names_match("第一卷：归途", "第一卷"))
    check("精确匹配 第一卷：归途 <-> 01_卷一_归途", fe.volume_names_match("第一卷：归途", "01_卷一_归途"))
    check(
        "拒绝子串误匹配 第二卷：归途续篇 <-> 归途",
        not fe.volume_names_match("第二卷：归途续篇", "归途"),
    )
    check(
        "拒绝子串误匹配 第一卷：归途 <-> 归途续篇",
        not fe.volume_names_match("第一卷：归途", "归途续篇"),
    )
    check("拒绝跨卷序号 第一卷：归途 <-> 第二卷", not fe.volume_names_match("第一卷：归途", "第二卷"))

    vols = [
        {"volume_id": "v1", "volume_name": "第一卷：归途", "index": 1},
        {"volume_id": "v2", "volume_name": "第二卷：归途续篇", "index": 2},
    ]
    v = fe.resolve_unique_volume(vols, "归途")
    check("resolve_unique_volume('归途') 唯一命中 v1", v["volume_id"] == "v1", str(v))
    v_ord = fe.resolve_unique_volume(vols, "第二卷")
    check("resolve_unique_volume('第二卷') 唯一命中 v2", v_ord["volume_id"] == "v2", str(v_ord))
    v_id = fe.resolve_unique_volume(vols, "v2")
    check("resolve_unique_volume('v2') 按 ID 命中 v2", v_id["volume_id"] == "v2", str(v_id))

    # 歧义卷与缺失卷必须停止
    dup_vols = [
        {"volume_id": "v1", "volume_name": "第一卷：归途", "index": 1},
        {"volume_id": "v2", "volume_name": "第二卷：归途", "index": 2},
    ]
    check_raises("同名歧义卷抛错停止", ValueError, lambda: fe.resolve_unique_volume(dup_vols, "归途"), "歧义")
    check_raises("不存在分卷抛错停止", ValueError, lambda: fe.resolve_unique_volume(vols, "不存在卷"), "未找到")
    check_raises("平台空分卷列表抛错停止", ValueError, lambda: fe.resolve_unique_volume([], "归途"), "无法唯一确定")

    # 模拟预览：严格按 volume_id 筛选，卷二「归途续篇」及缺失 volume_id/volume_name 的章节绝不入选
    fake_items = [
        {"title": "第10章 启程", "item_id": "id10", "volume_id": "v1", "volume_name": "第一卷：归途"},
        {"title": "第10章 续篇开端", "item_id": "id20", "volume_id": "v2", "volume_name": "第二卷：归途续篇"},
        {"title": "第10章 缺失卷信息", "item_id": "id30", "volume_id": "", "volume_name": ""},
    ]

    async def _fake_fetch(_page, _book_id):
        return fake_items, "seed", vols

    with mock.patch.object(fu, "fetch_chapter_items", side_effect=_fake_fetch), \
            mock.patch.object(fu, "select_volume", return_value=True), \
            mock.patch.object(fe, "_find_and_delete_row_in_current_volume", return_value=("ready", "")):
        res = asyncio.run(
            fe.delete_chapters_on_manage_page(
                None, "book1", "10", volume_name="归途", dry_run=True
            )
        )
    check("限定分卷首章预检通过", not res["preflight_error"])
    matched_ids = [c["item_id"] for c in res["matched"]]
    check(
        "限定分卷「归途」只选中 v1 的 id10（排除归途续篇与缺卷信息章）",
        matched_ids == ["id10"] and res["target_volume_id"] == "v1",
        f"got={matched_ids}, vol={res['target_volume_id']}",
    )


def test_issue2_continuity_and_gap_guards() -> None:
    print("== [问题 2] 每日续发平台体检与本地章号连续性守卫 ==")
    # 1. 平台连续性检查
    clean_items = [
        {"pos": i, "index": i, "title": f"第{i}章 标题{i}", "display_status": 1, "create_time": 1700000000 + i}
        for i in range(1, 11)
    ]
    max_n, issues = fe.check_platform_continuity(clean_items)
    check("健康平台 1..10 通过体检", max_n == 10 and not issues, f"max={max_n}, issues={issues}")

    # 平台中段缺第 5 章
    gap_items = [it for it in clean_items if it["index"] != 5]
    max_g, issues_g = fe.check_platform_continuity(gap_items)
    check(
        "平台缺第 5 章被拦截并指出章号 5",
        max_g == 10 and any("5" in s for s in issues_g),
        str(issues_g),
    )

    # 2. 本地待发连续性检查（平台到第 10 章）
    def _mk(nums):
        files = [Path(f"{n:04d}_t.txt") for n in nums]
        parsed = [(str(n), f"标题{n}", "正文") for n in nums]
        return files, parsed

    f_ok, p_ok = _mk([9, 10, 11, 12, 13])
    sf, sp, rem = fe.select_next_local_chapters(f_ok, p_ok, 10, 2)
    check("连续输入 [11, 12, 13] 选出 [11, 12] 剩 1", [c[0] for c in sp] == ["11", "12"] and rem == 1, str(sp))
    check("对应文件对齐", [f.name for f in sf] == ["0011_t.txt", "0012_t.txt"])

    # 作者复现的三组反例 + 重复 + 不可读文件跳过
    f1, p1 = _mk([12, 13])
    check_raises("缺起号 [12, 13] 报缺第 11 章", ValueError, lambda: fe.select_next_local_chapters(f1, p1, 10, 2), "11")

    f2, p2 = _mk([11, 13])
    check_raises("中间缺号 [11, 13] 报缺第 12 章", ValueError, lambda: fe.select_next_local_chapters(f2, p2, 10, 2), "12")

    f3, p3 = _mk([12, 11])
    check_raises("倒序 [12, 11] 在首章前中止", ValueError, lambda: fe.select_next_local_chapters(f3, p3, 10, 2), "倒序")

    f4, p4 = _mk([11, 11, 12])
    check_raises("重复章号 [11, 11, 12] 中止", ValueError, lambda: fe.select_next_local_chapters(f4, p4, 10, 2), "11")

    check_raises(
        "parse_md_files 跳过不可读文件时中止",
        ValueError,
        lambda: fe.select_next_local_chapters(f_ok, p_ok, 10, 2, skipped_files=[Path("0011_坏文件.txt")]),
        "0011_坏文件.txt",
    )


def test_issue3_locked_delete_targets_and_row_identity() -> None:
    print("== [问题 3] 删除清单锁定 (volume_id, item_id) 与行身份核验 ==")
    ch10 = {"chapter_num": 10, "title": "第10章 旧章", "volume_id": "v1", "volume_name": "第一卷：争命", "item_id": "id10"}
    ch11 = {"chapter_num": 11, "title": "第11章 新增", "volume_id": "v1", "volume_name": "第一卷：争命", "item_id": "id11"}

    # 清单一致时顺利锁定通过
    locked = fe.verify_confirmed_delete_targets([ch10], [ch10], confirmed_volume_id="v1")
    check("清单一致通过复核", [c["item_id"] for c in locked] == ["id10"])

    # 确认时只有第 10 章，执行前平台新增第 11 章 -> 抛出 DeleteTargetDriftError 阻止删除
    check_raises(
        "确认后平台新增第 11 章 -> 触发漂移中止",
        fe.DeleteTargetDriftError,
        lambda: fe.verify_confirmed_delete_targets([ch11, ch10], [ch10], confirmed_volume_id="v1"),
        "新增 1 章",
    )

    # 确认后章节改名 -> 触发漂移中止
    ch10_renamed = dict(ch10, title="第10章 被改名了")
    check_raises(
        "确认后章节标题变化 -> 触发漂移中止",
        fe.DeleteTargetDriftError,
        lambda: fe.verify_confirmed_delete_targets([ch10_renamed], [ch10], confirmed_volume_id="v1"),
        "标题变化",
    )

    # 表格实际行身份核验：绝不凭同章号误删不同标题/不同 item_id 的行
    rows_diff_title = [
        {"row_idx": 0, "title": "第10章 另一篇同名章号", "item_id": "id999"},
    ]
    idx, reason = fe.match_table_row_identity(rows_diff_title, "id10", "第10章 旧章")
    check("不同 item_id 同章号绝不误命中", idx == -1 and reason == "not_on_page", f"idx={idx}, {reason}")

    rows_id_title_mismatch = [
        {"row_idx": 0, "title": "第10章 标题变了", "item_id": "id10"},
    ]
    idx2, reason2 = fe.match_table_row_identity(rows_id_title_mismatch, "id10", "第10章 旧章")
    check("item_id 相同但标题不符 -> 返回 -2 停止删除", idx2 == -2 and "不一致" in reason2, f"idx={idx2}, {reason2}")

    rows_ok = [
        {"row_idx": 0, "title": "第11章 其他", "item_id": "id11"},
        {"row_idx": 1, "title": "第10章 旧章", "item_id": "id10"},
    ]
    idx3, reason3 = fe.match_table_row_identity(rows_ok, "id10", "第10章 旧章")
    check("item_id 与标题均精确匹配 -> 命中第 1 行", idx3 == 1 and reason3 == "ok")

    rows_ambig_noid = [
        {"row_idx": 0, "title": "第10章 旧章", "item_id": ""},
        {"row_idx": 1, "title": "第10章 旧章", "item_id": ""},
    ]
    idx4, _ = fe.match_table_row_identity(rows_ambig_noid, "id10", "第10章 旧章")
    check("无 item_id 且多行同名 -> 返回 -2 停止删除", idx4 == -2)


def test_issue4_delete_api_verdict_and_reconcile() -> None:
    print("== [问题 4] 删除接口结果判定与批末 item_id 对账 ==")
    st_ok, _ = fe.interpret_delete_response(200, '{"code": 0, "message": "success"}')
    check("code=0 -> ok", st_ok == "ok")
    st_fail, det_fail = fe.interpret_delete_response(200, '{"code": 4001, "message": "已锁定不可删"}')
    check("code!=0 -> fail", st_fail == "fail" and "已锁定不可删" in det_fail, det_fail)
    st_http, _ = fe.interpret_delete_response(500, "internal error")
    check("HTTP 500 -> fail", st_http == "fail")

    # 模拟真实异步场景：弹窗关闭，但删除接口返回 code != 0 -> 必须判失败！
    class _FakeBtn:
        def __init__(self, on_click):
            self._on_click = on_click

        async def click(self):
            await self._on_click()

    class _FakeModal:
        def __init__(self, page):
            self.visible = True
            self._page = page

        def locator(self, _sel):
            class _Wrap:
                def __init__(self, modal):
                    self.first = _FakeBtn(modal._do_click)
            return _Wrap(self)

        async def _do_click(self):
            # 模拟前端先关闭弹窗，但后端异步返回 code != 0 拒绝
            self.visible = False
            self._page.emit_delete_response(200, '{"code": 1002, "message": "频率限制拒绝删除"}')

        async def is_visible(self):
            return self.visible

    class _FakeResp:
        def __init__(self, status, body):
            self.url = "https://fanqienovel.com/api/author/delete_article/v0/"
            self.status = status
            self._body = body
            self.request = type("Req", (), {"method": "POST"})()

        async def text(self):
            return self._body

    class _FakePage:
        def __init__(self):
            self._listeners = []

        def on(self, ev, fn):
            if ev == "response":
                self._listeners.append(fn)

        def remove_listener(self, ev, fn):
            if ev == "response" and fn in self._listeners:
                self._listeners.remove(fn)

        def emit_delete_response(self, status, body):
            resp = _FakeResp(status, body)
            for fn in list(self._listeners):
                fn(resp)

        async def evaluate(self, _js):
            return ""

        async def wait_for_timeout(self, _ms):
            await asyncio.sleep(0.01)

    fp = _FakePage()
    fm = _FakeModal(fp)
    st_closed_fail, det_closed_fail = asyncio.run(
        fe._await_delete_confirmation(fp, fm, timeout_s=2.0)
    )
    check(
        "弹窗关闭但删除接口 code!=0 -> 判 fail（不误报成功）",
        st_closed_fail == "fail" and "频率限制" in det_closed_fail,
        f"state={st_closed_fail}, detail={det_closed_fail}",
    )

    # 批末对账测试
    ch10 = {"chapter_num": 10, "title": "第10章", "item_id": "id10", "volume_id": "v1"}
    ch11 = {"chapter_num": 11, "title": "第11章", "item_id": "id11", "volume_id": "v1"}

    # 场景 A：批末查询失败 -> 全部单列为 unconfirmed，deleted 必须为 0
    rec_err = fe.reconcile_deleted_targets(
        [ch10, ch11], [], [], None, reconcile_error="网络超时"
    )
    check(
        "批末对账查询失败 -> deleted=0, unconfirmed=2",
        len(rec_err["deleted"]) == 0 and len(rec_err["unconfirmed"]) == 2 and rec_err["reconcile_error"] == "网络超时",
        str(rec_err),
    )

    # 场景 B：批末拉取成功，但 id11 仍在平台上、id10 已消失 -> id10 计 deleted，id11 计 failed
    rec_part = fe.reconcile_deleted_targets(
        [ch10, ch11], [], [], [dict(ch11)],
        after_volumes=[{"volume_id": "v1", "item_count": 1}]
    )
    check(
        "批末对账发现 id11 仍在平台 -> id10=deleted, id11=failed",
        [c["item_id"] for c in rec_part["deleted"]] == ["id10"]
        and len(rec_part["failed"]) == 1
        and rec_part["failed"][0][0]["item_id"] == "id11"
        and len(rec_part["unconfirmed"]) == 0,
        str(rec_part),
    )


def test_issue5_gui_cancellable_and_preserved_cancel_flag() -> None:
    print("== [问题 5] GUI 停止按钮可用且取消态在重置前保留 ==")
    gui_src = (ROOT / "fanqie_gui.py").read_text(encoding="utf-8")
    check('GUI 每日循环使用 bookId 而非 ["id"]', 'self.books[idx]["id"]' not in gui_src)
    check(
        "每日续发启用停止按钮 (cancellable=True)",
        "self._run_tool_task(job, after_job, cancellable=True, show_log=True)" in gui_src,
    )
    check(
        "批量删章启用停止按钮 (cancellable=True)",
        "self._run_tool_task(run_del, after_del, cancellable=True, show_log=True)" in gui_src,
    )

    # 直接实测 FanqieGUI._tool_done 的取消标志保存顺序（无须启动 Tk 窗口）
    import fanqie_gui as fg

    class _DummyGUI:
        def __init__(self):
            self._cancel_requested = True
            self._last_tool_cancelled = False
            self.log_removed = False
            self.notified = []

        def _set_uploading(self, active, **_kw):
            # 真实 _set_uploading 会把 _cancel_requested 清零
            self._cancel_requested = False

        def _remove_log_handler(self):
            self.log_removed = True

        def _notify(self, *args):
            self.notified.append(args)

    dummy = _DummyGUI()
    seen_in_cb = {}

    def _cb(res):
        seen_in_cb["flag"] = dummy._last_tool_cancelled
        seen_in_cb["res_cancelled"] = res.get("cancelled")
        seen_in_cb["reset_after"] = dummy._cancel_requested

    fg.FanqieGUI._tool_done(dummy, {"success": 1, "failed": 0, "remaining": 5}, None, _cb, remove_log=True)
    check(
        "_tool_done 在 _set_uploading(False) 清空前保存了取消态",
        seen_in_cb["flag"] is True and seen_in_cb["res_cancelled"] is True and seen_in_cb["reset_after"] is False,
        str(seen_in_cb),
    )
    check("_tool_done 清理了日志 handler", dummy.log_removed is True)


def test_ui_improvements_preview_vol_and_dropdown() -> None:
    print("== [界面优化 1/2/3] 预览分卷列、删章只读下拉框与未签约引导 ==")
    # 1. 下拉框选项构造
    opts_empty = fe.build_delete_volume_options(None)
    check("空缓存仅含全部分卷项", opts_empty == [(fe.ALL_VOLUMES_OPTION_LABEL, None)], str(opts_empty))

    opts_api = fe.build_delete_volume_options([
        {"volume_id": "v1", "volume_name": "第一卷：争命"},
        {"volume_id": "v2", "volume_name": "第二卷：魔心"},
        {"volume_id": "v1", "volume_name": "第一卷：争命"},  # 去重
    ])
    check(
        "接口分卷列表优先绑定 volume_id 且去重",
        opts_api == [
            (fe.ALL_VOLUMES_OPTION_LABEL, None),
            ("第一卷：争命", "v1"),
            ("第二卷：魔心", "v2"),
        ],
        str(opts_api),
    )

    opts_dom = fe.build_delete_volume_options([{"text": "第一卷：争命"}, {"text": "第二卷：魔心"}])
    check(
        "DOM 缓存分卷保留完整卷名",
        opts_dom == [
            (fe.ALL_VOLUMES_OPTION_LABEL, None),
            ("第一卷：争命", "第一卷：争命"),
            ("第二卷：魔心", "第二卷：魔心"),
        ],
        str(opts_dom),
    )

    # 2. 源码级契约检查
    gui_src = (ROOT / "fanqie_gui.py").read_text(encoding="utf-8")
    up_src = (ROOT / "fanqie_upload.py").read_text(encoding="utf-8")
    check("预览区包含每章目标分卷展示 [卷:...]", "[卷:{target_vols[i]}]" in gui_src)
    check("预览摘要包含自动分卷统计", "自动分卷: {len(distinct_vols)} 卷" in gui_src)
    check("批量删章限定分卷使用只读下拉框", "cmb_del_vol = ttk.Combobox(" in gui_src)
    check("定时发布无开关报错包含未签约每日循环引导", "未签约作品" in up_src and "每日循环" in up_src)


def test_dir_inference_and_misc() -> None:
    print("== 目录映射、每日时间计算、跳号分卷与 CLI 冒烟 ==")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        v1 = root / "01_卷一_争命"
        v2 = root / "02_卷二_魔心"
        v10 = root / "10_完结番外"
        for d in (v1, v2, v10):
            d.mkdir()
        (v1 / "0001_开篇.txt").write_text("# 第1章 开篇\n\n正文", encoding="utf-8")
        (v2 / "0096_转折.txt").write_text("# 第96章 转折\n\n正文", encoding="utf-8")
        (v10 / "1021_番外01.txt").write_text("# 1021 番外01\n\n正文", encoding="utf-8")

        vols = fe.infer_volume_names_from_dir(root)
        check("按自然排序提取子目录卷号和卷名", vols == ["第1卷：争命", "第2卷：魔心", "完结番外"], str(vols))
        files = fu.get_md_files(root)
        targets = fe.build_target_volumes_for_files(files, root)
        check("总目录每章目标分卷对齐", targets == ["第1卷：争命", "第2卷：魔心", "完结番外"], str(targets))

        flat = root / "chapters"
        flat.mkdir()
        (flat / "001_测试.txt").write_text("# 第1章 测试\n\n正文", encoding="utf-8")
        check("普通平铺目录返回 None", fe.build_target_volumes_for_files(fu.get_md_files(flat), flat) == [None])

    now = datetime(2026, 12, 20, 10, 30)
    check("当天未到时间点 -> 当天 20:00", fe.compute_next_daily_run("08:00,20:00", now=now) == datetime(2026, 12, 20, 20, 0))
    check("当天已过 -> 明日 08:00", fe.compute_next_daily_run("08:00,20:00", now=datetime(2026, 12, 20, 20, 0)) == datetime(2026, 12, 21, 8, 0))

    # 跳号分卷全局位置
    check("跳号卷2 首章 pos=96", fu.global_position(20001, {2: 95}) == 96)
    check("跳号卷3 首章 pos=212", fu.global_position(30001, {3: 211}) == 212)

    check("DEFAULT_CONFIG 包含 auto_volume=False", fu.DEFAULT_CONFIG.get("auto_volume") is False)
    check("DEFAULT_CONFIG 包含 timer_daily_loop=False", fu.DEFAULT_CONFIG.get("timer_daily_loop") is False)
    check("DEFAULT_CONFIG 包含 timer_batch_size=2", fu.DEFAULT_CONFIG.get("timer_batch_size") == 2)
    for subcmd in ("create-volumes", "delete-chapters", "local-schedule", "upload"):
        cp = subprocess.run(
            [sys.executable, str(ROOT / "fanqie_upload.py"), subcmd, "-h"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if subcmd in ("upload", "local-schedule"):
            check("两个入口均能显式打开或关闭自动分卷",
                  "--auto-volume" in cp.stdout and "--no-auto-volume" in cp.stdout)
        check(f"子命令 {subcmd} -h 退出码 0", cp.returncode == 0, cp.stderr)


def test_volume_safety():
    vols = [{"volume_id": "101", "volume_name": "第一卷：归途", "index": 1},
            {"volume_id": "103", "volume_name": "第三卷：归途", "index": 3}]
    ch = dict(vols[1], item_id="987", title="第11章 风起")
    with mock.patch.object(fu, "fetch_chapter_items", return_value=([ch], None, vols)), \
            mock.patch.object(fu, "goto_with_login_retry") as goto:
        for spec in ("第二卷", "第二卷：归途", "归途"):
            check_raises("卷号缺失或卷名歧义时禁止执行", ValueError, lambda: asyncio.run(
                fe.delete_chapters_on_manage_page(None, "1", "11", volume_name=spec)))
        goto.assert_not_awaited()
    check("跳号后按真实卷号定位", fe.resolve_unique_volume(vols, "第三卷") == vols[1])

    # 当前标题也匹配时，仍须枚举弹窗中的分卷，避免跳过重名检测。
    page = mock.MagicMock()
    node = page.locator.return_value.first
    node.wait_for = node.click = page.wait_for_timeout = mock.AsyncMock()
    node.inner_text = mock.AsyncMock(return_value=vols[0]["volume_name"])
    items = node.locator.return_value
    items.count = mock.AsyncMock(return_value=2)
    items.nth.return_value.locator.return_value.first.inner_text = mock.AsyncMock(
        side_effect=[v["volume_name"] for v in vols])
    with mock.patch.object(fe, "_dismiss_editor_tour"):
        check_raises("同名卷不能直接沿用当前卷", RuntimeError, lambda: asyncio.run(
            fe.ensure_editor_volume(page, "归途")), "歧义")

    # 从入口执行，确认缺 ID 时连删除按钮都不查找，且下一章不会继续。
    rows = [{"row_idx": 0, "title": ch["title"], "item_id": ""}]
    page = mock.AsyncMock()
    page.locator = mock.MagicMock()
    page.evaluate.return_value = rows
    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fu, "select_volume", return_value=True), \
            mock.patch.object(fe, "_goto_manage_page_num"), \
            mock.patch.object(fu, "fetch_chapter_items", return_value=(
                [ch, dict(ch, item_id="986", title="第10章 前夜")], None, vols)):
        result = asyncio.run(fe.delete_chapters_on_manage_page(page, "1", "10-11"))
        page.locator.assert_not_called()
        page.evaluate.assert_awaited_once()
        check("同名行缺 ID 必须中止", len(result["failed"]) == 1)

    for after, metadata, expected in [
        ([], [], "unconfirmed"),
        ([], [dict(vols[0], item_count=0)], "unconfirmed"),
        ([], [dict(vols[1], item_count=1)], "unconfirmed"),
        ([dict(ch, item_id="")], [dict(vols[1], item_count=1)], "unconfirmed"),
        ([ch], [dict(vols[1], item_count=1)], "failed"),
        ([], [dict(vols[1], item_count=0)], "deleted"),
    ]:
        with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
                mock.patch.object(fu, "select_volume", return_value=True), \
                mock.patch.object(fe, "_find_and_delete_row_in_current_volume",
                                  return_value=("unconfirmed", "timeout")), \
                mock.patch.object(fu, "fetch_chapter_items", side_effect=[
                    ([ch], None, vols), (after, None, metadata)]):
            result = asyncio.run(fe.delete_chapters_on_manage_page(page, "1", "11"))
            check(f"批末分卷覆盖检查 {expected}", len(result[expected]) == 1
                  and sum(len(result[k]) for k in ("failed", "deleted", "unconfirmed")) == 1)

    parser = argparse.ArgumentParser()
    fu._add_auto_volume_option(parser)
    for flags, cfg, expected in [([], {}, False), ([], {"auto_volume": True}, True),
                                 (["--auto-volume"], {}, True),
                                 (["--no-auto-volume"], {"auto_volume": True}, False)]:
        check("自动建卷显式选择优先于配置", fu._auto_volume_enabled(
            parser.parse_args(flags), cfg) is expected)


def test_default_volume_rename_plan() -> None:
    print("== 新书默认分卷识别、严格改名规划与防误改回归 ==")
    check("识别 第一卷：默认", fe.is_default_volume_name("第一卷：默认"))
    check("识别 默认", fe.is_default_volume_name("默认"))
    check("非默认分卷 第一卷：争命", not fe.is_default_volume_name("第一卷：争命"))

    # 0. 可靠零章判定：查询失败/分卷缺失/item_count 缺失/已有正文均返回 False
    check("空书可靠判定为 True", fe.is_confirmed_empty_book([], [{"volume_id": "v1", "item_count": 0}]))
    check("查询失败(None)绝不当作零章", not fe.is_confirmed_empty_book(None, [{"volume_id": "v1", "item_count": 0}]))
    check("分卷列表为空绝不当作零章", not fe.is_confirmed_empty_book([], []))
    check("缺少 item_count 绝不当作零章", not fe.is_confirmed_empty_book([], [{"volume_id": "v1"}]))
    check("已有正文返回 False", not fe.is_confirmed_empty_book(
        [{"volume_id": "v1", "item_id": "c1"}], [{"volume_id": "v1", "item_count": 1}]
    ))

    # 1. 固定目标连续多轮规划不震荡、不误改已匹配卷
    fixed_targets = ["默认", "默认卷"]
    state = ["第一卷：默认"]
    for rnd in range(3):
        p = fe.plan_volume_actions(state, fixed_targets, allow_default_rename=True)
        check(f"固定目标第{rnd+1}轮不改名已匹配默认卷", p["to_rename"] == [] and p["to_create"] == ["默认卷"], str(p))
    # 模拟新建成功后进入下一轮，两项均匹配且不再改名或新建
    p_after = fe.plan_volume_actions(["第一卷：默认", "第二卷：默认卷"], fixed_targets, allow_default_rename=True)
    check("新建后再次规划全部匹配", p_after["to_rename"] == [] and p_after["to_create"] == [], str(p_after))

    # 首项已匹配「第一卷：默认」时，后续「归途」不能改掉它
    p_keep = fe.plan_volume_actions(["第一卷：默认"], ["第一卷：默认", "归途"], allow_default_rename=True)
    check("已匹配默认卷被保留，归途走新建",
          p_keep["matched"] == ["第一卷：默认"] and p_keep["to_rename"] == [] and p_keep["to_create"] == ["归途"],
          str(p_keep))

    # 多卷场景「第一卷：默认、第二卷：远行」目标「归途」，即使 allow_default_rename=True 也绝不误改第一卷
    p_multi = fe.plan_volume_actions(["第一卷：默认", "第二卷：远行"], ["归途"], allow_default_rename=True)
    check("多卷场景不误改默认第一卷", p_multi["to_rename"] == [] and p_multi["to_create"] == ["归途"], str(p_multi))

    # 2. 零章新书「第一卷：默认 → 第一卷：争命」成功并接续第二卷，重试时直接匹配
    p_new = fe.plan_volume_actions(["第一卷：默认"], ["第一卷：争命", "第二卷：魔心"], allow_default_rename=True)
    check(
        "零章新书规划为改名第一卷并新建第二卷",
        p_new["to_rename"] == [{"index": 0, "old": "第一卷：默认", "new": "第一卷：争命"}]
        and p_new["to_create"] == ["第二卷：魔心"],
        str(p_new),
    )
    p_retry = fe.plan_volume_actions(["第一卷：争命"], ["第一卷：争命"], allow_default_rename=True)
    check("改名后重试直接匹配", p_retry["matched"] == ["第一卷：争命"] and not p_retry["to_rename"] and not p_retry["to_create"])

    # 3. 原卷序号核对：删卷后唯一剩余卷未必是第一卷；平台仅显示「默认」时须由平台 index 确认为首卷
    p_vol2_default = fe.plan_volume_actions(["第二卷：默认"], ["归途"], allow_default_rename=True)
    check("仅剩「第二卷：默认」时禁止改名，归途走新建",
          p_vol2_default["to_rename"] == [] and p_vol2_default["to_create"] == ["归途"],
          str(p_vol2_default))
    t_vol1 = fe.volume_target("01_卷一_争命")
    check("01_卷一_争命 规范化为 第1卷：争命", t_vol1 == "第1卷：争命", t_vol1)
    check_raises(
        "仅剩「第二卷：默认」时目标第1卷报卷号冲突且不改名",
        ValueError,
        lambda: fe.plan_volume_actions(["第二卷：默认"], [t_vol1], allow_default_rename=True),
        "冲突",
    )
    bare_vol1_meta = [{"volume_id": "v1", "volume_name": "默认", "index": 1, "item_count": 0}]
    p_bare = fe.plan_volume_actions(
        ["默认"], [t_vol1], allow_default_rename=True, existing_volumes=bare_vol1_meta
    )
    check("零章唯一默认首卷(index=1)兼容 默认 -> 第1卷：争命",
          p_bare["to_rename"] == [{"index": 0, "old": "默认", "new": "第1卷：争命"}] and not p_bare["to_create"],
          str(p_bare))
    check_raises(
        "界面仅显示「默认」且平台缺少 index 时停止改名并提示核对",
        fe.VolumeGuardError,
        lambda: fe.plan_volume_actions(
            ["默认"], [t_vol1], allow_default_rename=True,
            existing_volumes=[{"volume_id": "v1", "volume_name": "默认", "item_count": 0}],
        ),
        "无法确认其为首卷",
    )
    p_bare_idx2 = fe.plan_volume_actions(
        ["默认"], ["归途"], allow_default_rename=True,
        existing_volumes=[{"volume_id": "v2", "volume_name": "默认", "index": 2, "item_count": 0}],
    )
    check("界面仅显示「默认」但平台 index=2 时禁止改名",
          p_bare_idx2["to_rename"] == [] and p_bare_idx2["to_create"] == ["归途"],
          str(p_bare_idx2))
    check_raises(
        "界面显示「第一卷：默认」但平台 index=2 冲突时停止改名",
        fe.VolumeGuardError,
        lambda: fe.plan_volume_actions(
            ["第一卷：默认"], [t_vol1], allow_default_rename=True,
            existing_volumes=[{"volume_id": "v2", "volume_name": "默认", "index": 2, "item_count": 0}],
        ),
        "冲突",
    )
    check_raises(
        "非零章时 默认 + 第1卷：争命 仍报卷号冲突",
        ValueError,
        lambda: fe.plan_volume_actions(["默认"], [t_vol1], allow_default_rename=False),
        "冲突",
    )
    check_raises(
        "多卷时 默认 + 第1卷：争命 仍报卷号冲突",
        ValueError,
        lambda: fe.plan_volume_actions(["默认", "第二卷：远行"], [t_vol1], allow_default_rename=True),
        "冲突",
    )
    check_raises(
        "非默认分卷仍拒绝同卷异名冲突",
        ValueError,
        lambda: fe.plan_volume_creation(["第一卷：争命"], ["第一卷：别的名字"]),
        "冲突",
    )

    # 4. 预览与结果文案一致性：明确显示「原卷名 → 新卷名」及单空卷提示
    preview_lines = fu.volume_result_lines({
        "after": ["第一卷：默认"],
        "to_rename": [("第一卷：默认", "第1卷：争命")],
        "renamed": [],
        "to_create": ["第2卷：魔心"],
        "created": [],
    })
    check("预览明确显示 待改名分卷：原卷名 → 新卷名",
          any("待改名分卷：第一卷：默认 → 第1卷：争命" in line for line in preview_lines),
          "\n".join(preview_lines))
    done_lines = fu.volume_result_lines({
        "after": ["第一卷：争命"],
        "to_rename": [("第一卷：默认", "第1卷：争命")],
        "renamed": [("第一卷：默认", "第一卷：争命")],
        "to_create": ["第2卷：魔心"],
        "created": [],
    })
    check("结果明确显示 已核实改名分卷 与单空卷提示",
          any("已核实改名分卷：第一卷：默认 → 第一卷：争命" in line for line in done_lines)
          and any("先为当前卷添加章节" in line for line in done_lines),
          "\n".join(done_lines))

    # 5. 编辑器与管理页端到端防误改验证（已有正文 / 多卷 / 查询失败 / 零章新书成功与重试）
    def _make_manage_page(modal_vols: list[str]):
        page = mock.MagicMock()
        page.wait_for_selector = page.wait_for_timeout = mock.AsyncMock()
        modal = page.locator.return_value.first
        modal.wait_for = modal.click = mock.AsyncMock()
        spans = modal.locator.return_value
        spans.count = mock.AsyncMock(return_value=len(modal_vols))
        spans.nth.side_effect = lambda i: mock.MagicMock(inner_text=mock.AsyncMock(return_value=modal_vols[i]))
        spans.first.is_disabled = mock.AsyncMock(return_value=False)
        spans.first.click = mock.AsyncMock()
        return page

    def _make_editor_page(vol_rounds: list[list[str]], label_text: str):
        page = mock.MagicMock()
        page.url = "https://fanqienovel.com/main/writer/book/publish"
        page.goto = page.wait_for_timeout = mock.AsyncMock()
        vol_label = mock.MagicMock()
        vol_label.inner_text = mock.AsyncMock(return_value=label_text)
        trigger = mock.MagicMock()
        trigger.click = mock.AsyncMock()
        modal = mock.MagicMock()
        modal.wait_for = mock.AsyncMock()
        state_idx = {"round": 0}

        def _modal_locator(sel: str):
            loc = mock.MagicMock()
            if sel == ".editor-volume-list-item-normal":
                def _cur_list():
                    r = min(state_idx["round"], len(vol_rounds) - 1)
                    return vol_rounds[r]

                async def _cnt():
                    return len(_cur_list())

                def _nth(i):
                    item = mock.MagicMock()
                    item.click = mock.AsyncMock()
                    item.locator.return_value.first.inner_text = mock.AsyncMock(
                        return_value=_cur_list()[i]
                    )
                    return item

                loc.count = _cnt
                loc.nth = _nth
            else:
                loc.first.click = mock.AsyncMock()
            return loc

        modal.locator.side_effect = _modal_locator

        def _page_locator(sel: str):
            wrapper = mock.MagicMock()
            if sel == ".publish-header-volume-name":
                wrapper.first = vol_label
            elif sel == ".publish-header-volume-wrap-info-title":
                wrapper.first = trigger
            elif sel == ".editor-volume.byte-modal":
                wrapper.first = modal
            else:
                wrapper.first.click = mock.AsyncMock()
            return wrapper

        page.locator.side_effect = _page_locator
        return page, state_idx

    # 5a. 管理页：查询失败停止改名（绝不当作零章）
    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fu, "fetch_chapter_items", side_effect=RuntimeError("network error")), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren:
        check_raises(
            "管理页查询失败停止改名",
            RuntimeError,
            lambda: asyncio.run(fe.create_volumes_on_manage_page(
                _make_manage_page(["第一卷：默认"]), "book", ["01_卷一_争命"]
            )),
            "无法可靠确认作品章节数",
        )
        ren.assert_not_awaited()

    # 5b. 管理页：已有正文时绝不改名默认卷
    non_empty = ([{"volume_id": "v1", "item_id": "c1", "title": "第1章"}], "seed",
                 [{"volume_id": "v1", "volume_name": "第一卷：默认", "item_count": 1}])
    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fu, "fetch_chapter_items", return_value=non_empty), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren:
        check_raises(
            "管理页已有正文拒绝改名默认首卷",
            ValueError,
            lambda: asyncio.run(fe.create_volumes_on_manage_page(
                _make_manage_page(["第一卷：默认"]), "book", ["01_卷一_争命"]
            )),
            "冲突",
        )
        ren.assert_not_awaited()

    # 5c. 管理页：多卷时不触发默认卷改名
    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren, \
            mock.patch.object(fe, "_add_volume_in_modal") as add:
        preview_multi = asyncio.run(fe.create_volumes_on_manage_page(
            _make_manage_page(["第一卷：默认", "第二卷：远行"]), "book", ["归途"], dry_run=True
        ))
        check("管理页多卷仅规划新建不改名",
              preview_multi["to_rename"] == [] and preview_multi["to_create"] == ["归途"],
              str(preview_multi))
        ren.assert_not_awaited()
        add.assert_not_awaited()

    # 5d. 管理页：零章新书预览 + 执行改名 + 保存后复核；以及仅剩「第二卷：默认」不触发改名
    empty_before = ([], "seed", [{"volume_id": "v1", "volume_name": "第一卷：默认", "index": 1, "item_count": 0}])
    empty_after = ([], "seed", [{"volume_id": "v1", "volume_name": "第一卷：争命", "index": 1, "item_count": 0}])
    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fu, "fetch_chapter_items", side_effect=[empty_before, empty_before, empty_after]), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren:
        prev = asyncio.run(fe.create_volumes_on_manage_page(
            _make_manage_page(["第一卷：默认"]), "book", ["01_卷一_争命", "02_卷二_魔心"], dry_run=True
        ))
        check("管理页零章预览区分 to_rename 与 to_create",
              prev["to_rename"] == [("第一卷：默认", "第1卷：争命")]
              and prev["to_create"] == ["第2卷：魔心"],
              str(prev))
        ren.assert_not_awaited()
        res = asyncio.run(fe.create_volumes_on_manage_page(
            _make_manage_page(["第一卷：默认"]), "book", ["01_卷一_争命", "02_卷二_魔心"], dry_run=False
        ))
        ren.assert_awaited_once()
        check("管理页零章执行结果记录 renamed 而非 created",
              res["renamed"] == [("第一卷：默认", "第一卷：争命")]
              and res["created"] == []
              and res["after"] == ["第一卷：争命"],
              str(res))

    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren:
        prev_v2 = asyncio.run(fe.create_volumes_on_manage_page(
            _make_manage_page(["第二卷：默认"]), "book", ["归途"], dry_run=True
        ))
        check("管理页仅剩「第二卷：默认」不触发改名",
              prev_v2["to_rename"] == [] and prev_v2["to_create"] == ["归途"],
              str(prev_v2))
        ren.assert_not_awaited()

    # 5e. 编辑器：查询失败停止改名；已有正文不改名；多卷/非首卷不改名；零章改名后重读平台核实
    ed_fail, _ = _make_editor_page([["第一卷：默认"]], "第一卷：默认")
    with mock.patch.object(fe, "_dismiss_editor_tour"), \
            mock.patch.object(fu, "fetch_chapter_items", side_effect=RuntimeError("timeout")), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren:
        check_raises(
            "编辑器查询失败停止改名",
            RuntimeError,
            lambda: asyncio.run(fe.ensure_editor_volume(ed_fail, "第1卷：争命", book_id="book")),
            "无法可靠确认作品章节数",
        )
        ren.assert_not_awaited()

    ed_nonempty, _ = _make_editor_page([["第一卷：默认"]], "第一卷：默认")
    with mock.patch.object(fe, "_dismiss_editor_tour"), \
            mock.patch.object(fu, "fetch_chapter_items", return_value=non_empty), \
            mock.patch.object(fu, "wait_for_editor_ready"), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren:
        check_raises(
            "编辑器已有正文不误改默认卷",
            RuntimeError,
            lambda: asyncio.run(fe.ensure_editor_volume(ed_nonempty, "第1卷：争命", book_id="book")),
            "冲突",
        )
        ren.assert_not_awaited()

    ed_multi, st_multi = _make_editor_page([["第一卷：默认", "第二卷：远行"], ["第一卷：默认", "第二卷：远行", "第三卷：归途"]], "第三卷：归途")
    async def _fake_add(*_a, **_kw):
        st_multi["round"] = 1
    with mock.patch.object(fe, "_dismiss_editor_tour"), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren, \
            mock.patch.object(fe, "_add_volume_in_modal", side_effect=_fake_add) as add:
        ok, created = asyncio.run(fe.ensure_editor_volume(ed_multi, "归途", book_id="book", allow_default_rename=True))
        check("编辑器多卷走新建不误改默认第一卷", ok and created)
        ren.assert_not_awaited()
        add.assert_awaited_once()

    ed_v2, st_v2 = _make_editor_page([["第二卷：默认"], ["第二卷：默认", "第三卷：归途"]], "第三卷：归途")
    async def _fake_add_v2(*_a, **_kw):
        st_v2["round"] = 1
    with mock.patch.object(fe, "_dismiss_editor_tour"), \
            mock.patch.object(fe, "_rename_volume_in_modal") as ren, \
            mock.patch.object(fe, "_add_volume_in_modal", side_effect=_fake_add_v2) as add:
        ok, created = asyncio.run(fe.ensure_editor_volume(
            ed_v2, "归途", book_id="book", allow_default_rename=True,
            pre_vols=[{"volume_id": "v2", "volume_name": "第二卷：默认", "index": 2, "item_count": 0}],
        ))
        check("编辑器仅剩「第二卷：默认」不误改而走新建", ok and created)
        ren.assert_not_awaited()
        add.assert_awaited_once()

    ed_zero, st_zero = _make_editor_page([["第一卷：默认"], ["第一卷：争命"]], "第一卷：争命")
    async def _fake_ren(*_a, **_kw):
        st_zero["round"] = 1
    with mock.patch.object(fe, "_dismiss_editor_tour"), \
            mock.patch.object(fu, "fetch_chapter_items", return_value=empty_after) as verify_fetch, \
            mock.patch.object(fu, "wait_for_editor_ready"), \
            mock.patch.object(fe, "_rename_volume_in_modal", side_effect=_fake_ren) as ren:
        ok, created = asyncio.run(fe.ensure_editor_volume(
            ed_zero, "第1卷：争命", book_id="book", allow_default_rename=True, pre_vols=empty_before[2]
        ))
        check("编辑器零章新书改名成功并重新读取平台状态核实", ok and created)
        ren.assert_awaited_once()
        verify_fetch.assert_awaited_once()
        # 重试时直接匹配，不再改名
        ok2, created2 = asyncio.run(fe.ensure_editor_volume(
            ed_zero, "第1卷：争命", book_id="book", allow_default_rename=True, pre_vols=empty_after[2]
        ))
        check("编辑器改名后重试直接匹配不重复改名", ok2 and not created2 and ren.await_count == 1)

    # 6. 从批量上传入口（run_creation_batch）覆盖原卷 ID 不变 / 缺失 / 变化三种情况
    parsed_one = [(1, "开篇", "正文" * 600)]

    def _run_batch_case(pre_vol_dict: dict, post_vol_dict: dict | None):
        page, st = _make_editor_page([["第一卷：默认"], ["第一卷：争命"]], "第一卷：争命")
        async def _ren(*_a, **_kw):
            st["round"] = 1
        fetch_returns = [([], "seed", [pre_vol_dict])]
        if post_vol_dict is not None:
            fetch_returns.append(([], "seed", [post_vol_dict]))
            fetch_returns.append(([], "seed", [post_vol_dict]))
        with mock.patch.object(fu, "watch_chapter_list_url", return_value=([], lambda: None)), \
                mock.patch.object(fu, "fetch_chapter_items", side_effect=fetch_returns), \
                mock.patch.object(fu, "wait_for_editor_ready", new_callable=mock.AsyncMock), \
                mock.patch.object(fu, "fill_chapter", new_callable=mock.AsyncMock) as fill_ch, \
                mock.patch.object(fu, "_navigate_to_publish_settings", new_callable=mock.AsyncMock) as nav_pub, \
                mock.patch.object(fu, "_submit_confirm_publish", new_callable=mock.AsyncMock) as sub_pub, \
                mock.patch.object(fu, "confirm_chapter_on_platform", new_callable=mock.AsyncMock, return_value=True), \
                mock.patch.object(fu, "reconcile_batch_auto", new_callable=mock.AsyncMock, return_value=[]), \
                mock.patch.object(fu, "after_attempt_failed", new_callable=mock.AsyncMock), \
                mock.patch.object(fe, "_dismiss_editor_tour", new_callable=mock.AsyncMock), \
                mock.patch.object(fe, "_rename_volume_in_modal", side_effect=_ren) as ren_mock:
            res = asyncio.run(fu.run_creation_batch(
                page, parsed_one, "https://fanqienovel.com/main/writer/book/publish",
                book_id="book", max_retries=2, delay=0, target_volumes=["第1卷：争命"],
            ))
            return res, ren_mock.await_count, fill_ch.await_count, nav_pub.await_count, sub_pub.await_count

    # 6a. 原卷 ID 不变（v1 -> v1）：改名核实通过并正常发布
    (ok_n, fail_n, fails), ren_c, fill_c, nav_c, sub_c = _run_batch_case(
        {"volume_id": "v1", "volume_name": "第一卷：默认", "index": 1, "item_count": 0},
        {"volume_id": "v1", "volume_name": "第一卷：争命", "index": 1, "item_count": 0},
    )
    check("批量上传原卷 ID 不变(v1->v1)改名核实通过并发布",
          ok_n == 1 and fail_n == 0 and ren_c == 1 and fill_c == 1 and nav_c == 1 and sub_c == 1,
          f"ok={ok_n}, fail={fail_n}, ren={ren_c}, fill={fill_c}, fails={fails}")

    # 6b. 原卷 ID 缺失（volume_id=""）：禁止改名且停止本章发布
    (ok_n, fail_n, fails), ren_c, fill_c, nav_c, sub_c = _run_batch_case(
        {"volume_id": "", "volume_name": "第一卷：默认", "index": 1, "item_count": 0},
        None,
    )
    check("批量上传原卷 ID 缺失禁止改名并停止发布",
          ok_n == 0 and fail_n == 1 and ren_c == 0 and fill_c == 0 and sub_c == 0,
          f"ok={ok_n}, fail={fail_n}, ren={ren_c}, fill={fill_c}, fails={fails}")

    # 6c. 原卷 ID 变化（v1 -> v2）：保存后复核拦截、不重试、停止本章发布
    (ok_n, fail_n, fails), ren_c, fill_c, nav_c, sub_c = _run_batch_case(
        {"volume_id": "v1", "volume_name": "第一卷：默认", "index": 1, "item_count": 0},
        {"volume_id": "v2", "volume_name": "第一卷：争命", "index": 1, "item_count": 0},
    )
    check("批量上传保存后原卷 ID 变化(v1->v2)立即停止本章发布且不重试",
          ok_n == 0 and fail_n == 1 and ren_c == 1 and fill_c == 0 and nav_c == 0 and sub_c == 0
          and any("不一致" in err for _, err in fails),
          f"ok={ok_n}, fail={fail_n}, ren={ren_c}, fill={fill_c}, fails={fails}")

    # 6d. 存草稿模式遇到 VolumeGuardError 也必须立刻中止整批，不能继续把第 2 章存进未核实的卷
    draft_page, draft_st = _make_editor_page([["第一卷：默认"], ["第一卷：争命"]], "第一卷：争命")
    async def _draft_ren(*_a, **_kw):
        draft_st["round"] = 1
    with mock.patch.object(fu, "watch_chapter_list_url", return_value=([], lambda: None)), \
            mock.patch.object(fu, "fetch_chapter_items", side_effect=[
                ([], "seed", [{"volume_id": "v1", "volume_name": "第一卷：默认", "index": 1, "item_count": 0}]),
                ([], "seed", [{"volume_id": "v2", "volume_name": "第一卷：争命", "index": 1, "item_count": 0}]),
            ]), \
            mock.patch.object(fu, "wait_for_editor_ready", new_callable=mock.AsyncMock), \
            mock.patch.object(fu, "fill_chapter", new_callable=mock.AsyncMock) as d_fill, \
            mock.patch.object(fu, "save_draft", new_callable=mock.AsyncMock) as d_save, \
            mock.patch.object(fu, "reconcile_batch_auto", new_callable=mock.AsyncMock, return_value=[]), \
            mock.patch.object(fe, "_dismiss_editor_tour", new_callable=mock.AsyncMock), \
            mock.patch.object(fe, "_rename_volume_in_modal", side_effect=_draft_ren) as d_ren:
        d_ok, d_fail, d_fails = asyncio.run(fu.run_creation_batch(
            draft_page,
            [(1, "开篇", "正文" * 600), (2, "次章", "正文" * 600)],
            "https://fanqienovel.com/main/writer/book/publish",
            book_id="book", is_draft=True, max_retries=2, delay=0,
            target_volumes=["第1卷：争命", "第1卷：争命"],
        ))
    check("存草稿模式遇 VolumeGuardError 立即中止整批且第2章不写入",
          d_ok == 0 and d_fail == 2 and d_ren.await_count == 1
          and d_fill.await_count == 0 and d_save.await_count == 0
          and len(d_fails) == 2 and "未处理" in d_fails[1][1],
          f"ok={d_ok}, fail={d_fail}, fill={d_fill.await_count}, fails={d_fails}")

    # 7. 无前缀纯卷名「默认 → 争命」全链路一致（编辑器、管理页、resolve_unique_volume 及序号漂移拦截）
    bare_before = ([], "seed", [{"volume_id": "v1", "volume_name": "默认", "index": 1, "item_count": 0}])
    bare_after = ([], "seed", [{"volume_id": "v1", "volume_name": "争命", "index": 1, "item_count": 0}])
    bare_drift = ([], "seed", [{"volume_id": "v1", "volume_name": "争命", "index": 2, "item_count": 0}])

    ed_bare, st_bare = _make_editor_page([["默认"], ["争命"]], "争命")
    async def _bare_ren(*_a, **_kw):
        st_bare["round"] = 1
    with mock.patch.object(fe, "_dismiss_editor_tour", new_callable=mock.AsyncMock), \
            mock.patch.object(fu, "fetch_chapter_items", return_value=bare_after), \
            mock.patch.object(fu, "wait_for_editor_ready", new_callable=mock.AsyncMock), \
            mock.patch.object(fe, "_rename_volume_in_modal", side_effect=_bare_ren):
        b_ok, b_created = asyncio.run(fe.ensure_editor_volume(
            ed_bare, "第1卷：争命", book_id="book", allow_default_rename=True, pre_vols=bare_before[2]
        ))
    check("编辑器无前缀 默认 -> 争命 (index=1, v1->v1) 改名与复核通过", b_ok and b_created)

    ed_bare_bad, st_bare_bad = _make_editor_page([["默认"], ["争命"]], "争命")
    async def _bare_ren_bad(*_a, **_kw):
        st_bare_bad["round"] = 1
    with mock.patch.object(fe, "_dismiss_editor_tour", new_callable=mock.AsyncMock), \
            mock.patch.object(fu, "fetch_chapter_items", return_value=bare_drift), \
            mock.patch.object(fu, "wait_for_editor_ready", new_callable=mock.AsyncMock), \
            mock.patch.object(fe, "_rename_volume_in_modal", side_effect=_bare_ren_bad):
        check_raises(
            "改名后平台 index 漂移为 2 被拦截",
            fe.VolumeGuardError,
            lambda: asyncio.run(fe.ensure_editor_volume(
                ed_bare_bad, "第1卷：争命", book_id="book", allow_default_rename=True, pre_vols=bare_before[2]
            )),
            "序号",
        )

    with mock.patch.object(fu, "goto_with_login_retry", return_value=True), \
            mock.patch.object(fu, "fetch_chapter_items", side_effect=[bare_before, bare_after]), \
            mock.patch.object(fe, "_rename_volume_in_modal") as b_m_ren:
        b_res = asyncio.run(fe.create_volumes_on_manage_page(
            _make_manage_page(["默认"]), "book", ["01_卷一_争命"], dry_run=False
        ))
        b_m_ren.assert_awaited_once()
        check("管理页无前缀 默认 -> 争命 (index=1, v1->v1) 改名与复核通过",
              b_res["renamed"] == [("默认", "争命")] and b_res["after"] == ["争命"],
              str(b_res))

    check("resolve_unique_volume 按 index=1 识别无前缀纯卷名 争命",
          fe.resolve_unique_volume(bare_after[2], "第1卷：争命")["volume_id"] == "v1")
    check_raises(
        "resolve_unique_volume 拒绝 index 不符的无前缀纯卷名",
        ValueError,
        lambda: fe.resolve_unique_volume(bare_drift[2], "第1卷：争命"),
        "未找到",
    )
    check_raises(
        "resolve_unique_volume 拒绝缺少 index 的无前缀纯卷名",
        ValueError,
        lambda: fe.resolve_unique_volume([{"volume_id": "v1", "volume_name": "争命"}], "第1卷：争命"),
        "未找到",
    )

    # 8. 管理页非空书在校验拦截时不重复打开弹窗
    with mock.patch.object(fu, "goto_with_login_retry", return_value=True) as goto_mock, \
            mock.patch.object(fu, "fetch_chapter_items", return_value=non_empty), \
            mock.patch.object(fe, "_rename_volume_in_modal"):
        check_raises(
            "管理页非空书校验拦截且不重复打开弹窗",
            ValueError,
            lambda: asyncio.run(fe.create_volumes_on_manage_page(
                _make_manage_page(["第一卷：默认"]), "book", ["01_卷一_争命"], dry_run=False
            )),
            "冲突",
        )
        check("管理页非空书拦截仅导航一次", goto_mock.await_count == 1, f"goto={goto_mock.await_count}")


def main() -> None:
    test_volume_safety()
    test_default_volume_rename_plan()
    test_extract_pure_volume_name()
    test_issue1_unique_volume_resolution()
    test_issue2_continuity_and_gap_guards()
    test_issue3_locked_delete_targets_and_row_identity()
    test_issue4_delete_api_verdict_and_reconcile()
    test_issue5_gui_cancellable_and_preserved_cancel_flag()
    test_ui_improvements_preview_vol_and_dropdown()
    test_dir_inference_and_misc()
    print("\nALL PASSED")


if __name__ == "__main__":
    main()
