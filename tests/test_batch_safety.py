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
            self.assertEqual(write.await_args.kwargs["target_volumes"], ["归途"])


if __name__ == "__main__":
    unittest.main()
