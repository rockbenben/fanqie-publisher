# -*- coding: utf-8 -*-
"""回归测试：自动分卷识别/匹配、按子文件夹建卷切卷，以及批量删章 CLI/GUI 契约。

零外部依赖（不需要浏览器或番茄账号），兼容 Python 3.10+。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fanqie_ext as fe  # noqa: E402
import fanqie_upload as fu  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"FAIL [{name}] {detail}")
    print(f"  [PASS] {name}")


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
        ("一二三四五六七八九十一二三四五六七八九十", "一二三四五六七八九十一二三四五六"),
    ]
    for raw, expected in cases:
        got = fe.extract_pure_volume_name(raw)
        check(f"{raw!r} -> {expected!r}", got == expected, f"got={got!r}")


def test_volume_names_match() -> None:
    print("== 分卷名宽松匹配 ==")
    positives = [
        ("第一卷：争命", "第一卷：争命"),
        ("第一卷：争命", "第一卷: 争命"),
        ("第一卷：争命", "第一卷"),
        ("第一卷：争命", "争命"),
        ("第一卷：争命", "01_卷一_争命"),
        ("第二卷：魔心", "魔心"),
    ]
    for existing, target in positives:
        check(
            f"匹配 {existing!r} <-> {target!r}",
            fe.volume_names_match(existing, target),
        )

    negatives = [
        ("第一卷：争命", "第二卷"),
        ("第一卷：争命", "魔心"),
        ("第一卷：争命", ""),
        ("", "争命"),
    ]
    for existing, target in negatives:
        check(
            f"不误匹配 {existing!r} <-> {target!r}",
            not fe.volume_names_match(existing, target),
        )


def test_dir_inference_and_file_mapping() -> None:
    print("== 目录扫描与每章目标分卷推断 ==")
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
        check("按自然排序提取子目录纯卷名", vols == ["争命", "魔心", "完结番外"], str(vols))

        files = fu.get_md_files(root)
        targets = fe.build_target_volumes_for_files(files, root)
        check("总目录每章目标分卷对齐", targets == ["争命", "魔心", "完结番外"], str(targets))

        # 仅选中单个卷目录时也能识别
        v2_files = fu.get_md_files(v2)
        v2_targets = fe.build_target_volumes_for_files(v2_files, v2)
        check("单卷目录自动识别分卷名", v2_targets == ["魔心"], str(v2_targets))

        # 平铺普通目录不强行切卷
        flat = root / "chapters"
        flat.mkdir()
        (flat / "001_测试.txt").write_text("# 第1章 测试\n\n正文", encoding="utf-8")
        flat_files = fu.get_md_files(flat)
        flat_targets = fe.build_target_volumes_for_files(flat_files, flat)
        check("普通平铺目录返回 None", flat_targets == [None], str(flat_targets))


def test_config_and_cli_smoke() -> None:
    print("== 默认配置与 CLI 子命令冒烟 ==")
    check("DEFAULT_CONFIG 包含 auto_volume=True", fu.DEFAULT_CONFIG.get("auto_volume") is True)
    check("DEFAULT_CONFIG 包含 timer_daily_loop=False", fu.DEFAULT_CONFIG.get("timer_daily_loop") is False)
    check("DEFAULT_CONFIG 包含 timer_batch_size=2", fu.DEFAULT_CONFIG.get("timer_batch_size") == 2)
    for subcmd in ("create-volumes", "delete-chapters", "local-schedule", "upload"):
        cp = subprocess.run(
            [sys.executable, str(ROOT / "fanqie_upload.py"), subcmd, "-h"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        check(f"子命令 {subcmd} -h 退出码 0", cp.returncode == 0, cp.stderr)
        if subcmd == "upload":
            check("upload -h 包含 --no-auto-volume", "--no-auto-volume" in cp.stdout)


def test_local_schedule_helpers() -> None:
    print("== 未签约作品本地循环定时纯函数 ==")
    now = datetime(2026, 12, 20, 10, 30)
    nxt1 = fe.compute_next_daily_run("08:00,20:00", now=now)
    check("当天仍有未到时间点 -> 当天 20:00", nxt1 == datetime(2026, 12, 20, 20, 0), str(nxt1))

    now_late = datetime(2026, 12, 20, 20, 0)
    nxt2 = fe.compute_next_daily_run("08:00,20:00", now=now_late)
    check("当天时间点已过 -> 明日 08:00", nxt2 == datetime(2026, 12, 21, 8, 0), str(nxt2))

    max_n = fe.compute_platform_max_chapter_num([
        {"title": "第95章 暗纹发烫了"},
        {"title": "第219章 凡铁黑剑"},
        {"title": "序章"},
    ])
    check("平台最大章号提取为 219", max_n == 219, str(max_n))

    files = [Path(f"{n:04d}_t.txt") for n in (218, 219, 220, 221, 222, 223)]
    parsed = [(str(n), f"标题{n}", "正文") for n in (218, 219, 220, 221, 222, 223)]
    sub_f, sub_p, rem = fe.select_next_local_chapters(files, parsed, 219, 2)
    check("续选紧接着的 2 章 (220, 221)", [c[0] for c in sub_p] == ["220", "221"], str(sub_p))
    check("对应文件对齐", [f.name for f in sub_f] == ["0220_t.txt", "0221_t.txt"], str(sub_f))
    check("剩余未发章数为 2", rem == 2, str(rem))

    gui_src = (ROOT / "fanqie_gui.py").read_text(encoding="utf-8")
    check('GUI 每日循环使用 bookId 而非 ["id"]', 'self.books[idx]["id"]' not in gui_src)


def test_skipped_volume_index_global_position() -> None:
    print("== 跳号分卷 (v.index=1,3,4) 全局位置计算 ==")
    # 模拟删过第 2 卷后，平台 volume.index 跳号为 1, 3, 4，
    # 对应 vol_slot = 0, 2, 3（章节 index 分别为 1..95, 20001..20116, 30001）
    p1 = fu.global_position(95, {0: 0})
    p2 = fu.global_position(20001, {2: 95})
    p3 = fu.global_position(20116, {2: 95})
    p4 = fu.global_position(30001, {3: 211})
    check("卷1 末章 pos=95", p1 == 95, str(p1))
    check("跳号卷2 首章 pos=96", p2 == 96, str(p2))
    check("跳号卷2 末章 pos=211", p3 == 211, str(p3))
    check("跳号卷3 首章 pos=212", p4 == 212, str(p4))


def main() -> None:
    test_extract_pure_volume_name()
    test_volume_names_match()
    test_dir_inference_and_file_mapping()
    test_config_and_cli_smoke()
    test_local_schedule_helpers()
    test_skipped_volume_index_global_position()
    print("\nALL PASSED")


if __name__ == "__main__":
    main()
