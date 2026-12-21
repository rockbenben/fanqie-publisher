"""跨入口回归：目录与作品、定时确认、删章预检和断网停止。"""
import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fanqie_ext as ext
import fanqie_gui as gui
import fanqie_upload as core


def inventory():
    rows = [dict(title=f"第{i}章 原作{i}", index=i, item_id=str(i),
                 volume_id="v", volume_name="第一卷", display_status=1) for i in (1, 2, 3)]
    return rows, "seed", [dict(volume_id="v", item_count=3)]


class Safety(unittest.TestCase):
    def test_disconnect_stops(self):
        with patch.object(core, "fetch_chapter_items", side_effect=[inventory(), OSError("断网")]), \
                patch.object(core, "goto_with_login_retry", return_value=True), \
                patch.object(ext, "_find_and_delete_row_in_current_volume",
                             return_value=("unconfirmed", "断网")) as delete:
            result = asyncio.run(ext.delete_chapters_on_manage_page(AsyncMock(), "b", "1-3", delay=0))
            delete.assert_awaited_once()
            self.assertEqual(result["unprocessed"], 2)
            self.assertEqual(len(result["unconfirmed"]), 1)
            self.assertTrue(result["stop_reason"])

    def test_preview_checks_first_target(self):
        with patch.object(core, "fetch_chapter_items", return_value=inventory()), \
                patch.object(ext, "_find_and_delete_row_in_current_volume",
                             return_value=("fail", "无删除按钮")) as probe:
            result = asyncio.run(ext.delete_chapters_on_manage_page(AsyncMock(), "b", "1-3", dry_run=True))
            self.assertTrue(probe.await_args.kwargs["preview_only"])
            self.assertEqual(probe.await_args.args[1], "3")
            self.assertIn("无删除按钮", result["preflight_error"])
            self.assertFalse(result["deleted"])

    def test_wrong_book_even_when_no_pending(self):
        with tempfile.TemporaryDirectory() as tmp, patch("playwright.async_api.async_playwright"), \
                patch.object(core, "create_context", return_value=(AsyncMock(), AsyncMock())), \
                patch.object(core, "close_browser_safely"), patch.object(core, "run_creation_batch") as write, \
                patch.object(core, "fetch_chapter_items", return_value=inventory()):
            f = Path(tmp) / "1.md"
            f.write_text("# 第1章 别的作品\n正文", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "疑似不属于"):
                asyncio.run(ext.run_local_schedule_once(Path(tmp), "book", 2, dry_run=True))
            f.write_text("# 第1章 原作1\n正文", encoding="utf8")
            res = asyncio.run(ext.run_local_schedule_once(Path(tmp), "book", 2, dry_run=True))
            self.assertFalse(res["selected"])
            write.assert_not_awaited()

    def test_title_sample(self):
        rows = inventory()[0]
        self.assertFalse(core.book_title_warning(rows, [("1", "原作1（1）", "")]))
        self.assertFalse(core.book_title_warning(rows, [("4", "新章", "")]))
        self.assertTrue(core.book_title_warning(rows, [("1", "原作", "")]))
        self.assertTrue(core.book_title_warning(rows, [("1", "1", "")]))

    def test_upload_checks_unfiltered_directory_before_write(self):
        with patch.object(core, "watch_chapter_list_url", return_value=([], MagicMock())), \
                patch.object(core, "fetch_chapter_items", return_value=inventory()), \
                patch.object(core, "publish_one_chapter") as write:
            new = [("4", "新章", "正文")]
            ok, failed, errors = asyncio.run(core.run_creation_batch(
                AsyncMock(), new, "url", book_id="b",
                directory_chapters=[("1", "错误作品", "")] + new))
            self.assertEqual((ok, failed), (0, 1))
            self.assertIn("疑似不属于", errors[0][1])
            write.assert_not_awaited()

    def test_timed_edit_never_overrides_mismatch(self):
        app = MagicMock(_auto_run=True)
        app._all_parsed = [("1", "错误作品", "正文")]
        app._matched_edit = [(0, inventory()[0][0], 1, "错误作品", "正文")]
        app._platform_chapters_cache = {}
        with patch.object(gui.simpledialog, "askstring") as ask:
            gui.FanqieGUI._on_upload_edit(app, "b", "示例")
            ask.assert_not_called()
            app._auto_run = False
            ask.return_value = "wrong"
            gui.FanqieGUI._on_upload_edit(app, "b", "示例")
            ask.assert_called_once()
            app._begin_task.assert_not_called()

    def test_timer_cannot_change_to_daily(self):
        app = MagicMock(uploading=False, _confirmed_daily=None)
        app.timer_daily_var.get.return_value = True
        gui.FanqieGUI._trigger_scheduled_run(app)
        app._trigger_daily_loop_run.assert_not_called()
        app._on_upload.assert_not_called()

    def test_saved_directory_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default = root / "chapters"
            default.mkdir()
            (default / "1.md").write_text("其他作品", encoding="utf8")
            config = root / "config.json"
            missing = str(root / "missing")
            config.write_text(json.dumps(dict(chapters_dir=missing, timer_batch_size="非法")))
            with patch.object(gui, "CONFIG_FILE", config), patch.object(core, "CONFIG_FILE", config), \
                    patch.object(gui, "GUI_STATE_FILE", root / "gui.json"), \
                    patch.object(gui, "AUTH_FILE", root / "auth.json"), \
                    patch.object(gui, "DEFAULT_CHAPTERS_DIR", default):
                try:
                    app = gui.FanqieGUI()
                except gui.tk.TclError as exc:
                    if "display" in str(exc):
                        self.skipTest(str(exc))
                    raise
                try:
                    app.root.geometry("1000x768")
                    app.root.update_idletasks()
                    for widget in (app.ent_timer, app.btn_timer, app.chk_timer_daily, app.spn_timer_batch):
                        self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                    app._arm_timer(datetime.now() + timedelta(hours=2))
                    app.root.update_idletasks()
                    self.assertTrue(app.lbl_timer_status.winfo_ismapped())
                    app._stop_timer()
                    app.root.update_idletasks()
                    self.assertTrue(app.spn_timer_batch.winfo_ismapped())
                    app._reload_chapters()
                    self.assertEqual(app.dir_var.get(), missing)
                    self.assertFalse(app.files)
                    app._save_config()
                    self.assertEqual(json.loads(config.read_text(encoding="utf8"))["chapters_dir"], missing)
                    app.dir_var.set("")
                    app._reload_chapters()
                    self.assertFalse(app.files)
                    with patch.object(app, "_notify"):
                        self.assertIsNone(app._chapters_dir_for_tools())
                finally:
                    app.worker.stop()
                    app.root.destroy()

    def test_preflight_does_not_click(self):
        from playwright.async_api import async_playwright, Error

        async def run():
            async with async_playwright() as pw:
                try:
                    browser = await pw.chromium.launch(headless=True)
                except Error as exc:
                    self.skipTest(str(exc))
                try:
                    page = await browser.new_page()
                    for button, expected in [
                        ("", "blocked"),
                        ('<button class="icon-delete" hidden></button>', "blocked"),
                        ('<button class="icon-delete" disabled>删除</button>', "blocked"),
                        ('<button class="icon-delete">删除</button>', "ready"),
                    ]:
                        await page.set_content(
                            '<table><tbody><tr><td>第3章 原作3</td><td><a href="/publish/3/">编辑</a>'
                            + button + '</td></tr></tbody></table>'
                            + '<script>window.clicks=0; document.onclick=()=>window.clicks++</script>')
                        state, _ = await ext._find_and_delete_row_in_current_volume(
                            page, "3", "第3章 原作3", preview_only=True)
                        self.assertEqual(state, expected)
                        self.assertEqual(await page.evaluate("window.clicks"), 0)
                finally:
                    await browser.close()

        asyncio.run(run())

    def test_cli_rejects_empty_directory_and_bad_count(self):
        for argv in (["upload", ""], ["local-schedule", ""],
                     ["local-schedule", ".", "--per-run", "0"],
                     ["local-schedule", ".", "--per-run", "21"]):
            with patch.object(sys, "argv", ["cli", *argv, "--book-id", "1"]), \
                    patch.object(sys, "stderr"), patch.object(core, "setup_logging") as start, \
                    self.assertRaises(SystemExit) as exit_info:
                core.main()
            self.assertEqual(exit_info.exception.code, 2)
            start.assert_not_called()

    def test_daily_inputs(self):
        app = MagicMock()
        app.cmb_book.current.return_value = 0
        app.books = [{"bookId": "b", "name": "示例"}]
        app.timer_daily_var.get.return_value = True
        app._timer_after_id = None
        app._timer_preflight_issues.return_value = []
        app._parse_timer_input.return_value = datetime.now() + timedelta(hours=2)
        app._daily_settings = lambda: gui.FanqieGUI._daily_settings(app)
        with tempfile.TemporaryDirectory() as tmp, patch.object(gui, "AUTH_FILE") as auth, \
                patch.object(gui, "messagebox") as dialogs:
            auth.exists.return_value = True
            dialogs.askyesno.return_value = True
            for mode, directory, size in [("draft", tmp, "2"), ("publish", "", "2"),
                                          ("publish", tmp, "21"), ("publish", tmp, "错")]:
                app.mode_var.get.return_value = mode
                app.dir_var.get.return_value = directory
                app.timer_batch_var.get.return_value = size
                gui.FanqieGUI._start_timer(app)
                app._arm_timer.assert_not_called()
            app.timer_batch_var.get.return_value = "2"
            dialogs.askyesno.return_value = False
            gui.FanqieGUI._start_timer(app)
            app._arm_timer.assert_not_called()
            dialogs.askyesno.return_value = True
            gui.FanqieGUI._start_timer(app)
            app._arm_timer.assert_called_once()
            self.assertIn("立即发布", dialogs.askyesno.call_args.args[1])
            gui.FanqieGUI._trigger_daily_loop_run(app)
            app._run_tool_task.assert_called_once()
            app._run_tool_task.reset_mock()
            gui.FanqieGUI._start_timer(app)
            app.books[0]["bookId"] = "changed"
            gui.FanqieGUI._trigger_daily_loop_run(app)
            app._run_tool_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
