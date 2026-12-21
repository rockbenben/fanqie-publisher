"""本地续发与删章必须在平台数据不足、浏览器异常时保守停止。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fanqie_ext as ext
import fanqie_gui as gui
import fanqie_upload as core


def chapter(n):
    return dict(item_id=str(n), volume_id="v", volume_name="第一卷", index=n,
                title=f"第{n}章 标题", display_status=core.DISPLAY_PUBLISHED)


def snapshot(count, declared):
    return ([chapter(i + 1) for i in range(count)], "seed",
            [dict(volume_id="v", item_count=declared)])


class SafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_rechecks_before_first_write(self):
        with tempfile.TemporaryDirectory() as tmp, patch("playwright.async_api.async_playwright"), \
                patch.object(core, "create_context", return_value=(AsyncMock(), AsyncMock())), \
                patch.object(core, "close_browser_safely"), patch.object(core, "save_auth"), \
                patch.object(core, "wait_for_editor_ready"), patch.object(core, "fetch_chapter_items") as fetch, \
                patch.object(core, "watch_chapter_list_url", return_value=([], MagicMock())), \
                patch.object(core, "publish_one_chapter", return_value=(False, "probe")) as write:
            (Path(tmp) / "2_续章.md").write_text("正文", encoding="utf8")
            changed = snapshot(1, 1)
            changed[0][0]["item_id"] = "other"
            for after in (snapshot(2, 2), snapshot(1, 2), changed, RuntimeError("断网")):
                with self.subTest(after=after):
                    fetch.side_effect = [snapshot(1, 1), after]
                    result = await ext.run_local_schedule_once(Path(tmp), "book", 1)
                    self.assertEqual(result["failed"], 1)
                    write.assert_not_awaited()
            fetch.side_effect = [snapshot(1, 1), snapshot(1, 1)]
            await ext.run_local_schedule_once(Path(tmp), "book", 1)
            write.assert_awaited_once()

    def test_pending_blocks_immediate_release(self):
        rows = [chapter(1), dict(chapter(2), display_status=core.DISPLAY_PENDING, timer_time=2100000000)]
        self.assertTrue(ext.check_platform_continuity(rows)[1])

    async def test_delete_stops_on_first_rejection(self):
        with patch.object(core, "goto_with_login_retry", return_value=True), \
                patch.object(core, "fetch_chapter_items", return_value=snapshot(3, 3)), \
                patch.object(ext, "_find_and_delete_row_in_current_volume",
                             return_value=("failed", "拒绝")) as delete:
            result = await ext.delete_chapters_on_manage_page(AsyncMock(), "book", "1-3", delay=0)
            delete.assert_awaited_once()
            self.assertEqual(result["unprocessed"], 2)
            self.assertIn("第3章", result["stop_reason"])

    async def test_failed_schedule_cli(self):
        failed = dict(selected=[(2, "续章")], platform_max=1, success=0, failed=1,
                      fail_list=[("续章", "拒绝")], remaining=0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(ext, "run_local_schedule_once", return_value=failed):
            for once in (True, False):
                with patch.object(ext, "compute_next_daily_run", return_value=ext.datetime.now()):
                    with self.assertRaises(RuntimeError):
                        await ext.run_local_schedule_loop(Path(tmp), "book", "08:00", 1, once=once)

    def test_volume_identity_keeps_title_and_ordinal(self):
        for platform, local in [
            ("第二卷：上篇：归途", "02_卷二_下篇：归途"),
            ("第二卷：归途（2025）", "第2卷：归途（2026）"),
            ("第二卷：归途", "01_卷一_归途"),
            ("第二卷：归途（第1章）", "第二卷：归途"),
            ("第二卷：" + "风" * 16, "第二卷：" + "风" * 16 + "雪"),
        ]:
            with self.subTest(local=local):
                volumes = [dict(volume_id="v", volume_name=platform)]
                self.assertFalse(ext.volume_names_match(platform, ext.volume_target(local)))
                with self.assertRaises(ValueError):
                    ext.resolve_unique_volume(volumes, local)
        target = ext.volume_target("02_卷二_下篇：归途（第 20–39 章）")
        self.assertEqual(target, "第2卷：下篇：归途")
        self.assertTrue(ext.volume_names_match("第二卷：下篇:归途", target))
        with self.assertRaisesRegex(ValueError, "16"):
            ext.plan_volume_creation([], ["风" * 17])

    def test_directory_volume_conflict(self):
        target = ext.build_target_volumes_for_files([Path("02_卷二_起点/2.md")], Path("."))[0]
        self.assertFalse(ext.volume_names_match("第一卷：起点", target))
        self.assertTrue(ext.volume_names_match("第二卷：起点", target))
        with self.assertRaisesRegex(ValueError, "冲突"):
            ext.plan_volume_creation(["第一卷：起点"], [target])
        self.assertEqual(ext.plan_volume_creation(["第一卷：开篇"], [target]), [target])
        self.assertEqual(ext.resolve_unique_volume([dict(volume_id="v", volume_name="第二卷：起点")],
                                                   target)["volume_id"], "v")

    async def test_one_volume_verified_after_save(self):
        page = MagicMock()
        page.wait_for_selector = page.wait_for_timeout = AsyncMock()
        modal = page.locator.return_value.first
        modal.wait_for = modal.click = AsyncMock()
        spans = modal.locator.return_value
        spans.count = AsyncMock(return_value=1)
        spans.nth.return_value.inner_text = AsyncMock(return_value="第一卷：开篇")
        spans.first.is_disabled = AsyncMock(return_value=False)
        spans.first.click = AsyncMock()
        with patch.object(core, "goto_with_login_retry", return_value=True), \
                patch.object(ext, "_add_volume_in_modal") as add, \
                patch.object(core, "fetch_chapter_items", return_value=snapshot(1, 1)) as read:
            names = ["归途", "尾声"]
            preview = await ext.create_volumes_on_manage_page(page, "book", names, dry_run=True)
            self.assertEqual(preview["to_create"], names)
            add.assert_not_awaited()
            with self.assertRaisesRegex(RuntimeError, "未确认"):
                await ext.create_volumes_on_manage_page(page, "book", names)
            add.assert_awaited_once()
            self.assertEqual(add.await_args.args[-1], "归途")
            read.return_value = ([], "", [dict(volume_id="1", volume_name="第一卷：开篇"),
                                         dict(volume_id="2", volume_name="第二卷：归途")])
            saved = await ext.create_volumes_on_manage_page(page, "book", names)
            self.assertEqual(saved["created"], ["归途"])
            self.assertEqual(saved["after"], ["第一卷：开篇", "第二卷：归途"])

    async def test_schedule_requires_complete_inventory(self):
        with tempfile.TemporaryDirectory() as tmp, patch("playwright.async_api.async_playwright"), \
                patch.object(core, "create_context", return_value=(AsyncMock(), AsyncMock())), \
                patch.object(core, "close_browser_safely"), patch.object(core, "save_auth"), \
                patch.object(core, "wait_for_editor_ready"), patch.object(core, "fetch_chapter_items") as fetch, \
                patch.object(core, "run_creation_batch", return_value=(1, 0, [])) as write:
            (Path(tmp) / "11_续章.md").write_text("正文", encoding="utf8")
            for bad in (snapshot(10, 12), (snapshot(10, 10)[0], "seed", []),
                        (snapshot(10, 10)[0], "seed", snapshot(10, 10)[2] +
                         [dict(volume_id="v2", item_count=1)])):
                with self.subTest(volumes=bad[2]):
                    fetch.return_value = bad
                    with self.assertRaisesRegex(RuntimeError, "不完整"):
                        await ext.run_local_schedule_once(Path(tmp), "book", 1)
                    write.assert_not_awaited()
            with_extra = snapshot(11, 11)
            with_extra[0][-1]["title"] = "番外"
            fetch.return_value = with_extra
            for preview in (True, False):
                with self.assertRaisesRegex(RuntimeError, "第11章.*第12个位置"):
                    await ext.run_local_schedule_once(Path(tmp), "book", 1, dry_run=preview)
                write.assert_not_awaited()
            fetch.return_value = snapshot(10, 10)
            await ext.run_local_schedule_once(Path(tmp), "book", 1)
            write.assert_awaited_once()

    def test_inventory_id_integrity(self):
        rows, _, volumes = snapshot(2, 2)
        ext._require_full_inventory([], snapshot(0, 0)[2])
        for change in ({"item_id": ""}, {"item_id": "1"}, {"volume_id": "missing"}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                ext._require_full_inventory([rows[0], dict(rows[1], **change)], volumes)

    def test_review_order(self):
        for status in (core.DISPLAY_REVIEWING, core.DISPLAY_REVIEWING_PUBLISHED,
                       core.DISPLAY_REVIEW_FAILED):
            with self.subTest(status=status):
                rows = [dict(chapter(n), display_status=status, cant_modify_reason="暂不可改")
                        for n in (1, 2)]
                self.assertFalse(ext.check_platform_continuity(rows)[1])
                rows[0]["index"], rows[1]["index"] = 2, 1
                self.assertTrue(ext.check_platform_continuity(rows)[1])

    def test_editable_rejection_is_not_published(self):
        rows = [dict(chapter(n), display_status=core.DISPLAY_REVIEW_FAILED, index=3 - n)
                for n in (1, 2)]
        _, issues = ext.check_platform_continuity(rows)
        self.assertEqual(len(issues), 1)
        self.assertIn("审核未通过", issues[0])

    def test_unnumbered_tail(self):
        with self.assertRaisesRegex(ValueError, "尾声.md"):
            ext.select_next_local_chapters([Path("尾声.md")], [(None, "尾声", "正文")], 10, 1)

    async def test_delete_interruption(self):
        for after in (snapshot(2, 2), TimeoutError("查询超时")):
            with self.subTest(after=type(after)), patch.object(core, "goto_with_login_retry", return_value=True), \
                    patch.object(core, "fetch_chapter_items", side_effect=[snapshot(3, 3), after]) as fetch, \
                    patch.object(ext, "_find_and_delete_row_in_current_volume",
                                 side_effect=[("ok", ""), TimeoutError("断开")]) as delete:
                result = await ext.delete_chapters_on_manage_page(AsyncMock(), "book", "1-3", delay=0)
                self.assertEqual(delete.await_count, 2)
                self.assertEqual(fetch.await_count, 2)
                self.assertIn("第2章", result["stop_reason"])
                self.assertEqual(result["unprocessed"], 1)
                if isinstance(after, Exception):
                    self.assertEqual(len(result["unconfirmed"]), 2)
                    self.assertFalse(result["deleted"])
                else:
                    self.assertEqual([c["item_id"] for c in result["deleted"]], ["3"])
                    self.assertEqual(result["failed"][0][0]["item_id"], "2")

    async def test_interruption_between_chapters(self):
        page = AsyncMock()
        page.wait_for_timeout.side_effect = [None, TimeoutError("等待时断开")]
        with patch.object(core, "goto_with_login_retry", return_value=True), \
                patch.object(core, "fetch_chapter_items", side_effect=[snapshot(3, 3), snapshot(2, 2)]), \
                patch.object(ext, "_find_and_delete_row_in_current_volume", return_value=("ok", "")) as delete:
            result = await ext.delete_chapters_on_manage_page(page, "book", "1-3")
            delete.assert_awaited_once()
            self.assertEqual(len(result["deleted"]), 1)
            self.assertEqual(result["unprocessed"], 2)
            self.assertFalse(result["unconfirmed"])
            self.assertIn("未处理 2 章", ext.deletion_summary(result))

    async def test_gui_volume_snapshot(self):
        app = MagicMock(uploading=False, _login_in_progress=False)
        app.cmb_book.current.return_value = 0
        app.books = [{"bookId": "book", "name": "示例"}]
        app.mode_var.get.return_value = "draft"
        app._filter_by_chapter_num.return_value = ([0], False)
        app.files = [Path("chapters/01_卷一_归途/1.md")]
        app.parsed_chapters = [("1", "启程", "正文")]
        app.auto_vol_var.get.return_value = True
        app.dir_var.get.return_value = "chapters"
        gui.FanqieGUI._on_upload(app)
        app.auto_vol_var.get.return_value = False
        app.dir_var.get.return_value = "another"
        with patch.object(gui, "async_playwright"), \
                patch.object(gui, "create_context", return_value=(AsyncMock(), AsyncMock())), \
                patch.object(gui, "wait_for_editor_ready"), patch.object(gui, "save_auth"), \
                patch.object(gui, "close_browser_safely"), \
                patch.object(gui, "run_creation_batch", return_value=(1, 0, [])) as write:
            await app.worker.submit.call_args.args[0]
            self.assertEqual(write.await_args.kwargs["target_volumes"], ["第1卷：归途"])


if __name__ == "__main__":
    unittest.main()
