#!/usr/bin/env python3
"""
番茄作家 MD 批量上传工具

将本地 Markdown 文件批量上传到番茄作家平台作为小说章节。

用法:
    python fanqie_upload.py login                              登录并保存会话
    python fanqie_upload.py books                              列出你的作品
    python fanqie_upload.py upload ./chapters --book-id ID     批量上传章节(存草稿)
    python fanqie_upload.py upload ./chapters --book-id ID --publish  批量上传并发布
    python fanqie_upload.py upload ./chapters --book-id ID --schedule 2026-09-01 --per-day 3
                                                               定时发布(每天3章)
    python fanqie_upload.py upload ./chapters --book-id ID --chapters 79-114
                                                               补传指定章节
    python fanqie_upload.py reschedule --book-id ID --schedule 2026-09-01
                                                               批量改待发布章的排期
    python fanqie_upload.py audit                              缺口体检(只读)
    python fanqie_upload.py remap --run                        修未公开段的位置错位
    python fanqie_upload.py clean-drafts --run                 清空草稿箱

MD 文件格式:
    文件名: 001_章节标题.md  或  第1章_标题.md  或  任意名称.md
    内容: 纯文本或 Markdown，首行的 # 标题可作为章节标题
    排序: 按文件名自然排序决定上传顺序
"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
import logging
from logging.handlers import RotatingFileHandler

# ---------------------------------------------------------------------------
# 运行目录：源码跑在仓库里，打成 exe 后登录态/配置必须写在 exe 旁边。
# Playwright 在 import 时就会读 PLAYWRIGHT_BROWSERS_PATH，所以这两件事
# 必须发生在下面那句 playwright import 之前。2026-12-26：便携包要能拷到
# 没装 Python 的电脑上直接开，路径一旦还指向 _MEIPASS 临时目录，关掉
# 程序登录态就丢了。
# ---------------------------------------------------------------------------
def is_frozen() -> bool:
    """是否跑在 PyInstaller 打出来的 exe 里。"""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """可写目录：exe 所在文件夹，或源码仓库根。

    登录态、config.json、日志、默认 chapters/ 都落这里。onefile 模式下
    __file__ 指向每次启动都会变的解压临时目录，写进去等于没保存。
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def resource_dir() -> Path:
    """只读资源目录：PyInstaller 6 的 onedir 把依赖放在 _MEIPASS（_internal）。"""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return app_dir()
    return Path(__file__).resolve().parent


def setup_frozen_runtime() -> None:
    """冻结运行时：让 Playwright 找到便携包里自带的 Chromium。

    打包脚本把内核拷到 exe 旁边的 ms-playwright/。不设这个环境变量的话，
    Playwright 仍去 %LOCALAPPDATA%\\ms-playwright 找，换一台没装过
    Playwright 的电脑就会报 Executable doesn't exist。
    """
    if not is_frozen():
        return
    bundled = app_dir() / "ms-playwright"
    if bundled.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(bundled))


setup_frozen_runtime()

try:
    from playwright.async_api import async_playwright, TimeoutError as PWTimeout
except ImportError:
    print("请先安装依赖:")
    print("  pip install playwright")
    print("  playwright install chromium")
    sys.exit(1)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
BASE_URL = "https://fanqienovel.com"
ZONE_URL = f"{BASE_URL}/writer/zone/"

# 持久化文件（源码=仓库根；exe=exe 旁边。见 app_dir()）
SCRIPT_DIR = app_dir()
RESOURCE_DIR = resource_dir()
AUTH_FILE = SCRIPT_DIR / ".auth_state.json"
GUI_STATE_FILE = SCRIPT_DIR / ".gui_state.json"
CONFIG_FILE = SCRIPT_DIR / "config.json"

# GUI 窗口版 exe 没有控制台；重排/装内核这些子进程必须走旁边的 CLI exe，
# 否则 stdout 管道接不上，界面会一直停在「正在预览」。名字只写这一处。
FROZEN_CLI_STEM = "fanqie-cli"
INSTALL_BROWSER_FLAG = "--install-browser"
# 工具目录名 → 主 CLI 子命令。冻结后没有独立 .py 可跑，GUI 改走子命令。
_TOOL_CLI_CMD = {"remap": "remap", "clean_drafts": "clean-drafts",
                 "keep_ahead": "keep-ahead"}

# 原子写时换名被占用的重试次数。
# Windows 上 rename 会被实时扫描/索引器短暂挡住（WinError 5 拒绝访问），
# 实测本机约 10% 的概率、且常常连着失败几下。次数写成一个常量：循环上界
# 和「最后一次就放弃」的判断必须是同一个数，分开写迟早会对不上。
RENAME_RETRIES = 6
# 每次重试之间的退避基数（秒），第 n 次等 RENAME_BACKOFF_S * n。
# GUI 与命令行共用这一个：两边都走 Windows 换名可能被占的同一条路，步长一旦
# 分叉就没人知道该改哪个。GUI 那边是在 Tk 主线程上 sleep 的，步子大一点
# 界面就卡一下，所以取小的那个（10ms）。
RENAME_BACKOFF_S = 0.01

# 页面路径
BOOK_MANAGE_URL = f"{BASE_URL}/main/writer/book-manage"
NEW_CHAPTER_URL_TPL = BASE_URL + "/main/writer/{book_id}/publish/?enter_from=newchapter_1"
CHAPTER_MANAGE_URL_TPL = BASE_URL + "/main/writer/chapter-manage/{book_id}"

# 默认配置
PER_DAY_MIN, PER_DAY_MAX = 1, 20

DEFAULT_CONFIG = {
    "delay_between_chapters": 3,   # 章节之间等待秒数
    "headless": False,             # 是否无头模式
    "max_retries": 2,              # 单章失败最大重试次数
    "default_mode": "schedule",    # GUI 默认发布模式
    "default_per_day": 2,          # GUI 默认每天章数
    "default_time": "08:00",       # GUI 默认发布时间（支持逗号分隔多时间）
    "browser_timeout": 15000,      # 浏览器操作超时 (ms)
    "auto_unique": True,           # GUI 自动处理重名 开关
    "use_ai": False,               # GUI 稿件使用了AI创作 开关
    "resched_filter_on": False,    # GUI 按章节号筛选 开关
    "resched_filter_op": "≥",      # GUI 章节号筛选运算符 (≤/≥)
    "resched_filter_num": "1",     # GUI 章节号筛选阈值/区间表达式
    "auto_volume": False,           # 按子文件夹自动新建/切换分卷
    "timer_daily_loop": False,     # 定时执行是否每日循环（未签约作品本地定时发布）
    "timer_batch_size": 2,         # 每日循环每次自动接续发布的章数
}

# 平台修饰键 (macOS = Meta/Cmd, 其他 = Control)
_MOD_KEY = "Meta" if sys.platform == "darwin" else "Control"
_browser_timeout = DEFAULT_CONFIG["browser_timeout"]  # 模块级超时(ms)

# networkidle 的等待上限。番茄的埋点/轮询一直在发请求，这个页面**永远不会**
# 进入 networkidle —— 每一处都必然走到超时。Playwright 默认是 30 秒，于是
# 「正在获取章节列表…」这类状态每次都白等 30 秒才继续。
# 真正的就绪判据是它后面的 wait_for_selector("tr td") / 提取 JS 自带的表格等待，
# 所以这里只给一个「页面碰巧很快静下来就用上」的短窗口。
NETWORKIDLE_MS = 3000


def _safe_filename(name: str, max_len: int = 40) -> str:
    """移除 Windows 文件名非法字符并截断。"""
    return re.sub(r'[\\/:*?"<>|\r\n]', '_', name)[:max_len]


LOG_FILE = SCRIPT_DIR / "fanqie_error.log"

logger = logging.getLogger("fanqie")


def setup_logging(log_file=None, level=logging.INFO):
    """初始化日志: 控制台 + 可选的滚动文件日志。"""
    if logger.handlers:
        return
    logger.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    if log_file:
        fh = RotatingFileHandler(
            str(log_file), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        fh.setLevel(logging.INFO)
        logger.addHandler(fh)


class DailyLimitReached(RuntimeError):
    """本章提交触发平台的「发布字数上限」。

    类名是历史遗留（写它时只见过每日档），实际涵盖**每日**与**每月**两档——
    2026-11-01 实测改期时平台回的是「提交字数超出每月上限」。两档的下一步
    完全不同（见 limit_label），所以消息里的档位一律由 limit_reached_msg 说准，
    别再硬写"当日"。

    虽然上限按字数计、非硬墙（2026-06-06 曾见 79-81 失败、82 字数较短仍
    成功），但实践中继续提交后续章节多半重复撞限、还会触发别的拦截，徒增
    额外错误。故上层捕获后中止整批，把本章与所有剩余未处理章节如实记入失败
    清单（log_fail_list 会压缩成章节号，可直接粘贴补传），留待明天接着发。
    """


# 平台"发布字数上限"toast/接口文案不止一种（均为实测）:
#   「已到达当日发布字数上限」 -- 新章节发布路径
#   「提交字数超出每日上限」   -- 章节修改提交路径 (2026-06-06)
#   「提交字数超出每月上限」   -- 接口 code!=0 返回 (2026-07-25 真机)
# 每月/每日上限语义一致：额度耗尽，中止整批、记录剩余、重试无意义。
# 用宽松正则匹配，避免平台换文案后检测失效。
_DAILY_LIMIT_RE = re.compile(
    r"(每日|当日|今日|本日|单日|今天|每月|本月|单月|月度)[^，。;；]{0,12}上限")
# toast 含这些词 → 视为发布失败，立即抛错（不再傻等按钮超时）。
# 注意 _classify_toasts 先全量匹配每日上限正则，故此处的"超出/上限"只接住
# 非每日类的限制错误（如"标题字数超出限制"），按单章失败处理。
_TOAST_ERROR_RE = re.compile(
    r"失败|错误|异常|敏感|违规|驳回|无法|频繁|稍后再试|审核不通过|超出|超过|上限"
    r"|不能|早于|已过期|不支持"   # 定时发布"不能早于当前时间"类拒绝也要秒级失败
    r"|重复")  # "本书中存在重复标题，请修改后再发布" (2026-06-07 实测)
# 编辑器字段校验失败 toast（点"下一步"/存草稿后平台拦截未填好的字段，均实测）：
#   「章节序号只支持阿拉伯数字」 -- 章节号没写进去（fill 第一次未生效）
#   「正文至少输入1000字」       -- 正文没写进去/字数不足
# 这些文案不含 _TOAST_ERROR_RE 的任何关键词，状态机不专门识别就会空转 14 轮 +
# 15s 误报"发布设置超时"，真实原因（哪个字段没填好）丢失。
_EDITOR_VALIDATION_RE = re.compile(
    r"只支持阿拉伯数字|序号[^，。]{0,6}数字"
    r"|至少[^，。]{0,4}\d|字数不足|不能为空"
    r"|请输入(标题|正文|章节|内容)")

# 同样的内容再提交一次，平台给的还是同一条拒绝 → 重试只是白烧次数。
# 「重复」尤其重要：短退避的重试会把自己打进「提交频繁」，把真正的原因
# （撞重名）埋掉；限流本身也不是 1/4/10 秒能跨过去的。
# 字段校验（章节号没写进去/正文字数不足）不在此列：那是编辑器填充的瞬时
# 状态，重载后重填往往就好了，保持原来的自愈路径。
_NO_RETRY_RE = re.compile(
    r"重复"                                  # 同名标题 / 大段落重复
    r"|频繁"                                # 提交频繁、操作过于频繁
    r"|审核不通过|违规|敏感")                # 内容层面的终局拒绝


def is_retryable_publish_error(err) -> bool:
    """这次失败再试一次会有不同结果吗？

    判据只看平台文案：内容层面的终局拒绝重试必败，限流类短退避跨不过去；
    其余（超时、断网、5xx、字段填充没生效、按钮被吞）按可重试处理，
    保持原来的自愈路径。
    """
    return not _NO_RETRY_RE.search(str(err or ""))


async def _visible_toast_texts(page) -> dict:
    """单次 evaluate 原子抓取当前可见的 Arco toast 文本，按组件类型分组。

    返回 {"messages": [...], "notifications": [...]}：
    - message: 瞬态提示（~3s 自动消失），平台实测用它弹失败/上限提示
    - notification: 可常驻（公告类）。分开返回是为了让调用方区分角色——
      常驻公告若与瞬态提示同权，一条含"失败"字样的公告会团灭整批，
      一条良性常驻公告会让静默自愈永不触发

    实现要点:
    - 一次 CDP 往返拿一致快照（locator count+nth 在 toast 自动消失下有
      detach 竞态且每条空等 300ms）
    - 优先取最内层 -content 节点：宽选择器会同时命中 wrapper 容器，其
      innerText 是全部子 toast 的换行拼接，去重失效且污染日志；content
      节点不存在时回退宽选择器以兼容平台改版
    - getClientRects 过滤未渲染节点：display:none 的退场残留 innerText
      仍返回旧文案，会把已消失的错误反复算成当前提示；不能用
      offsetParent 判定——toast 容器是 fixed 定位，offsetParent 恒为 null
    出错返回空组——本函数只做观测。
    """
    empty = {"messages": [], "notifications": []}
    try:
        result = await page.evaluate(
            """() => {
                const grab = (contentSel, broadSel) => {
                    let els = document.querySelectorAll(contentSel);
                    if (els.length === 0) els = document.querySelectorAll(broadSel);
                    const out = [];
                    for (const el of els) {
                        if (el.getClientRects().length === 0) continue;
                        const t = (el.innerText || '').trim();
                        if (t && !out.includes(t)) out.push(t);
                        if (out.length >= 6) break;
                    }
                    return out;
                };
                return {
                    messages: grab('.arco-message-content',
                                   "[class*='arco-message']"),
                    notifications: grab('.arco-notification-content',
                                        "[class*='arco-notification']"),
                };
            }""")
        return {
            "messages": [t for t in result.get("messages", [])
                         if isinstance(t, str)],
            "notifications": [t for t in result.get("notifications", [])
                              if isinstance(t, str)],
        }
    except Exception:
        return empty


def _classify_toasts(messages: list[str], notifications: list[str] = ()):
    """对 toast 文本分类抛错: 上限 → DailyLimitReached; 其他错误 → RuntimeError。

    两段式：先全量扫上限、再扫一般错误——同 tick 多条 toast 同时可见时
    （如「操作过于频繁」+「提交字数超出每日上限」），保证上限分类不被
    排在前面的一般错误抢先，避免该章被误判为可重试普通失败。

    上限正则扫 message+notification（万一平台某天用常驻通知发上限）；
    错误正则只扫瞬态 message——常驻公告含"失败/异常"等字样不该团灭整批。
    """
    for t in (*messages, *notifications):
        if _DAILY_LIMIT_RE.search(t):
            raise DailyLimitReached(limit_reached_msg(t))
    for t in messages:
        if _TOAST_ERROR_RE.search(t):
            raise RuntimeError(f"发布失败，页面提示: {t}")


def _interpret_publish_response(body: str):
    """解析提交类接口响应 body，返回 (verdict, message)。

    覆盖两个接口（两者的业务结果都在 200 响应的 JSON `code` 里）：
      · /api/author/publish_article/v0/   新建/修改内容的提交
      · /api/author/article/modify_timer/v0/  改期

    业务结果藏在 HTTP 200 的 JSON `code` 字段（2026-06-26 真机抓包实测）：
      成功 {"code":0,"data":{"item_id":"...","tips":""},"message":"success"}
      失败 {"code":-3026,"data":null,"message":"文章内容有大段落重复，请修改后提交"}
    这是比"确认发布按钮消失"更权威的信号——按钮消失区分不了 code!=0 的被拒
    （编辑被拒时对话框可能也关、按钮也消失），会把失败误报成"成功"。

    verdict ∈ {'success','daily_limit','fail'}；body 无法解析或不含 code 时返回
    (None, '')，调用方回退到原有按钮/ toast 判定，保持向后兼容。code 兼容 int 0
    与字符串 "0"（防平台序列化差异）。失败文案命中每日上限正则时归为
    'daily_limit'，让上层中止整批、记录剩余章节，而非整章重试。
    """
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return (None, "")
    if not isinstance(data, dict) or "code" not in data:
        return (None, "")
    code = data.get("code")
    msg = data.get("message") or data.get("msg") or ""
    if not isinstance(msg, str):
        msg = str(msg)
    msg = msg.strip()
    if code in (0, "0"):
        return ("success", msg)
    if _DAILY_LIMIT_RE.search(msg):
        return ("daily_limit", msg)
    return ("fail", msg or f"接口 code={code}")


async def _check_daily_limit(page):
    """检测平台的"发布字数上限"toast，若存在则抛出 DailyLimitReached。

    每日档与每月档都收（平台两种文案都实测过），档位由 limit_reached_msg 说准。
    只扫 toast 元素、不做全页文本匹配，避免误中正文内容。
    """
    toasts = await _visible_toast_texts(page)
    for t in toasts["messages"] + toasts["notifications"]:
        if _DAILY_LIMIT_RE.search(t):
            raise DailyLimitReached(limit_reached_msg(t))


async def _check_editor_validation(page):
    """检测编辑器字段校验失败 toast（章节号非数字/正文字数不足等），命中即抛错。

    只扫瞬态 message（不扫常驻 notification，避免公告误杀）。带上平台原文，
    让真实原因可见、并让上层快速重试，而不是空转到"发布设置超时"。

    ⚠ 这只覆盖走 toast 的那部分校验。平台的**字段**校验（正文字数/标题长度）
    不走 toast，而是渲染在编辑器自己的内联提示里 —— 见 _check_editor_tip，
    两处都要有，否则正文不足时仍会空转（2026-09-24 真机实测）。
    """
    toasts = await _visible_toast_texts(page)
    for t in toasts["messages"]:
        if _EDITOR_VALIDATION_RE.search(t):
            raise RuntimeError(f"章节字段校验未通过，页面提示: {t}")


async def _check_editor_tip(page):
    """检测编辑器**内联**字段校验提示（如「正文至少输入1000字」），命中即抛错。

    平台这类校验不弹 Arco toast，而是渲染在编辑器自己的 .serial-editor-tip 里。
    2026-09-24 真机实测（正文 775 字点"下一步"）：

        <span>正文至少输入1000字</span>
        祖先链 DIV.serial-editor-tip < .serial-editor-content < .serial-editor-container-inner

    而此刻 document 里 arco-message / arco-notification / arco-alert 容器数**全为 0**
    —— 只扫 toast 的 _check_editor_validation 永远看不见它，正则匹配得上也白搭。
    后果正是 _EDITOR_VALIDATION_RE 那段注释要防的：空转 14 轮 + 15s 误报
    "发布设置超时"，真实原因（正文没写够）全丢。实测复现：正文 930 字时向导
    全程推不动，只有一条红色内联提示躺在编辑器里。

    只取可见节点：不可见的退场残留 innerText 仍返回旧文案，会把已消失的提示
    反复算成当前提示（与 _visible_toast_texts 同一理由）。
    """
    try:
        tips = await page.evaluate("""() => {
            const out = [];
            for (const el of document.querySelectorAll('.serial-editor-tip')) {
                if (el.getClientRects().length === 0) continue;
                const t = (el.innerText || '').trim();
                if (t && !out.includes(t)) out.push(t);
                if (out.length >= 4) break;
            }
            return out;
        }""")
    except Exception:
        return
    for t in (tips or []):
        if isinstance(t, str) and _EDITOR_VALIDATION_RE.search(t):
            raise RuntimeError(f"章节字段校验未通过，编辑器提示: {t}")


# 退出码契约（计划任务/cron 读它）: 0=正常、1=崩溃、3=跑完了但需要人处理。
# 定义在这里而不是各工具里：退出码是对外契约，而真正 exit 的只有
# run_unattended 这一处。各工具曾各自定义一份，外壳合并后它们就成了死常量。
EXIT_NEEDS_ATTENTION = 3


def run_unattended(main_async, args, *, log_dir, name, hint="",
                   readonly=False):
    """跑一个工具的 main_async，带上无人值守该有的一切。

    --daily 时: 接管日志到文件、崩溃弹窗兜底、需人工处理时弹窗并以退出码 3 退出。
    非 --daily 时: 给 logger 挂控制台 handler，否则过程日志一条都看不见。

    这套外壳 remap / keep_ahead / 主 CLI 曾各写一遍——它恰恰是最不能有分歧的
    地方: 定时任务没人看着，哪一份漏了崩溃兜底，就会一天天静默失败。
    """
    log_path = None
    if getattr(args, "daily", False):
        if not readonly:      # 只读子命令（audit）绝不能被置成真改写
            args.run = True
        args.headless = True
        log_path = start_task_log(log_dir, name)
    else:
        setup_logging()
    try:
        attn = asyncio.run(main_async(args))
    except Exception as e:
        if getattr(args, "daily", False):
            import traceback
            traceback.print_exc()
            alert(f"番茄{name}今天没跑成",
                  f"运行中断: {e}\n\n请尽快手动补跑。{hint}\n日志: {log_path}")
            sys.exit(1)
        raise
    if attn and getattr(args, "daily", False):
        why = ""
        try:
            for line in Path(log_path).read_text(encoding="utf-8").splitlines():
                if "需要人工处理:" in line:
                    why = line.split("需要人工处理:", 1)[1].strip()
        except Exception:
            pass
        alert(f"番茄{name}告警",
              "需要你处理：\n\n" + (why or "详见日志") + f"\n\n日志: {log_path}")
    if attn:
        sys.exit(EXIT_NEEDS_ATTENTION)


def resolve_target(args=None):
    """定时作业/工具的共同入口参数: (book_id, content_dir)。

    book_id 缺省取 .gui_state.json 的 last_book_id，章节目录取 config.json 的
    chapters_dir——但**无人值守作业强烈建议显式传**: 这两个值会跟着 GUI 里
    "上次选的作品/目录"漂，切一次作品就可能让定时任务写到另一本书上。
    """
    book_id = getattr(args, "book_id", None) if args else None
    content_dir = getattr(args, "content_dir", None) if args else None
    if not book_id and GUI_STATE_FILE.exists():
        try:
            book_id = json.loads(
                GUI_STATE_FILE.read_text(encoding="utf-8")).get("last_book_id")
        except Exception:
            pass
    if not content_dir:
        content_dir = load_config().get("chapters_dir")
    return book_id, content_dir


def local_chapter_index(content_dir):
    """本地目录的 章号 -> 文件路径。同号取首个（与修改内容模式规则一致）。

    复用 get_md_files + parse_md_file，覆盖 .md/.txt、子目录，以及
    第X章/回/节/话、中文数字、数字前缀、chapter-N 等全部既有命名。
    """
    index = {}
    for f in get_md_files(Path(content_dir)):
        cnum, _title, _content = parse_md_file(f)
        if cnum is None:
            continue
        try:
            index.setdefault(int(cnum), str(f))
        except (TypeError, ValueError):
            continue
    return index


def tool_startup(args):
    """三个工具共同的启动序幕: 定位目标 → 建本地章节索引 → 决定 headless。

    返回 (book_id, num2path, headless)；定位不到目标时打印提示并返回
    (None, None, None)。退出动作留在调用方——三个工具的返回值语义不同
    （False / None / True 各有含义），这里只统一"怎么定位、怎么报"。
    """
    book_id, content_dir = resolve_target(args)
    if not book_id or not content_dir:
        print("缺 book_id 或 content_dir，请用 --book-id/--content-dir 指定")
        return None, None, None
    num2path = local_chapter_index(content_dir)
    print(f"本地章节文件 {len(num2path)} 个  |  book_id {book_id}", flush=True)
    return book_id, num2path, resolve_headless(args)


def book_mismatch_abort(items, num2path):
    """内容归属校验 + 统一的中止提示。返回 True 表示不匹配、必须中止。

    book_id 和章节目录都可能来自 GUI 的"上次选择"，切过作品就会指向另一本
    书。真写入前必须确认这批稿子确实属于这本书——写错书是补不回来的。
    """
    ok, detail = verify_content_matches_book(items, num2path)
    print(f"归属校验: {detail}", flush=True)
    if not ok:
        print("⚠ 已中止，未做任何改动。请用 --book-id/--content-dir "
              "显式指定，或检查 config.json 的 chapters_dir。", flush=True)
    return not ok


def resolve_headless(args=None):
    """无头设置: config 的 headless 打底，--headless / --show-browser 覆盖。"""
    headless = load_config().get("headless", False)
    if getattr(args, "headless", False):
        headless = True
    if getattr(args, "show_browser", False):
        headless = False
    return headless


async def reconcile_batch_auto(page, book_id, claimed_nums, fail_list,
                               *, is_draft):
    """批次收尾对账的统一入口：按模式挑对账方式，返回漏掉的章号。

    发布类走章节列表对账，存草稿走草稿箱接口对账（后者覆盖"草稿ID读不到"
    的推断盲区）。调用方拿返回值修正成功/失败计数——CLI 和 GUI 曾各写一遍
    这段选择逻辑，加一种模式就得改两处。
    """
    if is_draft:
        return await reconcile_drafts_after_batch(
            page, book_id, claimed_nums, fail_list)
    return await reconcile_after_batch(page, book_id, claimed_nums, fail_list)


# 两套格式集是故意不同的，别合并:
#   筛选允许纯日期（"某天之后改过的"，按当天 00:00 算是对的）
#   定时必须带时分（只给日期会被静默当成凌晨 00:00 启动，是事故）
# 不同的只是格式集，解析循环本身只能有一份 —— 曾经有三份。
TIME_SPEC_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d")
TIMER_INPUT_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


def parse_datetime(raw, formats):
    """按给定格式依次尝试解析，返回 datetime；都不匹配返回 None。"""
    raw = (raw or "").strip()
    for fmt in formats:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def parse_time_spec(raw):
    """解析 "YYYY-MM-DD" 或 "YYYY-MM-DD HH:MM"，返回时间戳；非法返回 None。

    与 GUI「按修改日期筛选」同一套语义: 只给日期时按当天 00:00 算。
    """
    dt = parse_datetime(raw, TIME_SPEC_FORMATS)
    return dt.timestamp() if dt is not None else None


def parse_chapter_spec(raw):
    """解析章节筛选表达式 → 区间列表 [(lo, hi), ...]；非法返回 None。

    支持逗号分隔的单号与范围混用: "1,3,5-10"（范围亦可用 ~，
    分隔符兼容 , ; 、以及 NFKC 归一后的全角逗号/分号）。
    """
    intervals = []
    for token in re.split(r'[,;、]', raw):
        token = token.strip()
        if not token:
            continue
        m = re.match(r'^(\d+)\s*[-~]\s*(\d+)$', token)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                lo, hi = hi, lo
            intervals.append((lo, hi))
            continue
        if token.isdigit():
            n = int(token)
            intervals.append((n, n))
            continue
        return None  # 含非法 token
    return intervals


def filter_by_chapter_spec(items, spec, key=lambda x: x):
    """按章节号表达式筛选。spec 支持 "30" / "5-10" / "1,3,5-10" / "≥30" / "<=30"。

    与 GUI「按章节号筛选」同一套解析（parse_chapter_spec），所以补传清单里
    压缩出来的章节号可以直接粘到 CLI 的 --chapters 上——CLI 曾经只在日志里
    教用户"粘贴到按章节号筛选"，自己却没有这个入口。
    返回 (筛选后的 items, 是否生效)。spec 非法时抛 ValueError。
    """
    if not spec:
        return items, False
    raw = unicodedata.normalize("NFKC", str(spec)).strip()
    if not raw:
        return items, False
    op = None
    m = re.match(r"^(≤|<=|≥|>=|<|>)\s*(\d+)$", raw)
    if m:
        op, raw = m.group(1), m.group(2)
    if raw.isdigit():
        n = int(raw)
        # op 为 None = 裸数字，精确匹配那一章（不是阈值）。
        # < 和 > 是严格的，不能并进 <= / >=：在不可逆的创建批次里，
        # 「--chapters "<30"」多带一章第30章 = 多发一章用户明确排除的章节。
        _OPS = {
            None: lambda v: v == n,
            "≤": lambda v: v <= n, "<=": lambda v: v <= n, "<": lambda v: v < n,
            "≥": lambda v: v >= n, ">=": lambda v: v >= n, ">": lambda v: v > n,
        }
        _hit = _OPS[op]
        kept = [x for x in items
                if (_v := _spec_int(key(x))) is not None and _hit(_v)]
        return kept, True
    intervals = parse_chapter_spec(raw)
    if not intervals:
        raise ValueError(f"章节号筛选格式错误: {spec}（应为 30 / 5-10 / 1,3,5-10）")
    kept = [x for x in items
            if (v := _spec_int(key(x))) is not None
            and any(lo <= v <= hi for lo, hi in intervals)]
    return kept, True


def _spec_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def compress_chapter_nums(nums) -> str:
    """把章节号集合压缩成筛选表达式: [79,80,81,83] -> "79-81,83"。

    输出与 GUI「按章节号筛选」的组合写法完全兼容，可直接粘贴补传。
    CLI 的补传清单、GUI 的体检报告都用这一份——曾经两边各写一份逐字相同的
    实现，属于"改一边漏一边"的典型温床。
    """
    uniq = sorted(set(nums))
    parts = []
    i = 0
    while i < len(uniq):
        j = i
        while j + 1 < len(uniq) and uniq[j + 1] == uniq[j] + 1:
            j += 1
        parts.append(str(uniq[i]) if i == j else f"{uniq[i]}-{uniq[j]}")
        i = j + 1
    out = ",".join(parts)
    # 只有一章失败时输出会是裸数字，而裸数字在两个入口含义不同:
    # CLI 的 --chapters 83 = 只第83章；GUI 的「按章节号筛选」会把单值跟下拉框
    # 的 ≤/≥ 拼起来，默认就成了 ≥83 = 第83章到末尾。这串号是发给用户直接
    # 粘贴去补传的——在新建类模式下粘错了会把后面所有章再发一遍，
    # 而番茄只能往书尾追加，那些重复章永远移不回去。
    # 写成 83-83（区间）两边都是集合命中，语义才真的一致。
    if out.isdigit():
        out = f"{out}-{out}"
    return out


# 连续同一原因的条目超过这么多章就折成一行。中止整批时剩余章节会被逐章记入
# 清单（要的是补传章节号），但逐条打出来就是几千行同一句"前方中止，未处理"——
# 真正的失败原因被冲到屏幕外了。折叠只影响显示，记账与末尾的章节号压缩不变。
_FAIL_RUN_COLLAPSE = 3


def log_fail_list(fail_list, *, fix_hint=None):
    """批量结束时打印失败章节及原因清单（上传 / 修改 / 改期共用，CLI+GUI）。

    连续同一原因的条目会折成一行（见 _FAIL_RUN_COLLAPSE）——中止整批时剩余
    章节是逐章记进来的，不折叠就是几千行同一句"前方中止，未处理"，唯一有
    信息量的那条真实原因反而被冲出屏幕。
    末尾追加按筛选语法压缩的失败章节号（如 "79-81,83-114"）。同一串号在两个
    入口都能直接用: GUI 粘进「按章节号筛选」，CLI 传给 --chapters。
    单章会输出成 "83-83" 而不是 "83"：裸数字在 GUI 会跟 ≤/≥ 下拉框拼成阈值，
    两边含义就不一样了（见 compress_chapter_nums）。
    """
    if not fail_list:
        return
    logger.info("  失败章节及原因:")
    i, n = 0, len(fail_list)
    while i < n:
        reason = fail_list[i][1]
        j = i
        while j + 1 < n and fail_list[j + 1][1] == reason:
            j += 1
        run = j - i + 1
        if run > _FAIL_RUN_COLLAPSE:
            logger.info(f"    - {fail_list[i][0]} … {fail_list[j][0]}"
                        f"（共 {run} 章）: {reason}")
        else:
            for label, r in fail_list[i:j + 1]:
                logger.info(f"    - {label}: {r}")
        i = j + 1
    nums = []
    for label, _ in fail_list:
        m = re.match(r"第(\d+)章", label)
        if m:
            nums.append(int(m.group(1)))
    if nums:
        # 默认文案是给上传/修改用的。改期没有"按章号重跑"的入口，照抄这句会把人
        # 引去 GUI 的「按章节号筛选」——那是上传，会把这些章又发一遍。
        hint = fix_hint or "补传: GUI 粘进「按章节号筛选」，命令行加 --chapters"
        logger.info(f"  失败章节号: {compress_chapter_nums(nums)}（{hint}）")


def reschedule_fail_hint(fail_list) -> str:
    """改期失败清单末尾的下一步：按撞的是哪一档额度说。

    每日和每月的下一步完全相反（见 limit_label）：每日=明天额度重置再来；
    每月=本月剩下的日子一章都挪不动，得等额度重置或把目标月份往后挪。
    这时候「去平台逐章手改」不管用——手改进同一个月照样被平台拒。
    """
    lim = [r for _l, r in (fail_list or []) if _DAILY_LIMIT_RE.search(r or "")]
    parts = []
    if any(is_monthly_limit(r) for r in lim):
        parts.append("撞的是每月字数额度：本月剩下的日子挪不动了"
                     "（手改进本月同样会被拒），等下月额度重置，"
                     "或把起始日期挪到下个月再跑")
    if any(not is_monthly_limit(r) for r in lim):
        parts.append("撞的是每日字数额度：明天额度重置后再跑一次")
    if not parts:
        return "改期没有按章号重跑的入口，去平台按上面的时间逐章手改"
    return "；".join(parts)


def record_unprocessed(fail_list, remaining, reason="每日字数上限，未处理"):
    """中止整批后，把剩余未处理章节如实记入失败清单（不静默丢弃）。

    remaining: 可迭代的 (章节号, 标题) 二元组，章节号可为 None/空字符串。
    reason: 记入清单的原因文案（字数上限 / 流程异常中止 / 用户取消等）。
            撞上限时用 limit_label 生成，别一律写"每日"——每月额度耗尽时
            "明天接着发"是错的。
    返回追加的条数，供上层据此累加 failed 计数，使「成功+失败=总数」对得上。

    这些条目带"第N章"标签，会被 log_fail_list 末尾的章节号压缩收进去，
    用户把那串号粘进 GUI 的「按章节号筛选」或 CLI 的 --chapters 就能接着发——
    这正是"记录剩余"的落点。
    """
    n = 0
    for ch_num, title in remaining:
        label = f"第{ch_num}章 " if ch_num else ""
        fail_list.append((f"{label}{title}", reason))
        n += 1
    return n


# 重试间隔（秒），第 N 次失败后等第 N 项。原来四处都写死 1~2s，三次重试全挤在
# 10 秒内，服务端抽一下就是一起撞同一个故障窗（2026-09-04 改期第2782章:
# "网络不好"→"服务器开小差了"×2，12 秒里三连败，1698 章只这一章没改成）。
# 次数不动（3 次够，依据见 publish_one_chapter 里「别再抬这个次数」那段），只把间隔拉开。
_RETRY_BACKOFF_S = (1, 4, 10)


def retry_wait_ms(attempt: int) -> int:
    """第 attempt 次失败后该等多少毫秒（attempt 从 1 起，超表长取最后一项）。"""
    return int(_RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S)) - 1] * 1000)


async def after_attempt_failed(page, attempt, max_retries, err, err_tag=None,
                               *, retryable=True):
    """一次尝试失败后的收尾：还有次数就退避重试，用完了记错并截图。

    发布/存草稿/改内容/改排期四条重试路径原来各抄一份，退避一改就得改四处
    （改漏的那处就永远是老间隔）。截图留到最后一次：页面上残留的对话框/toast
    正是诊断要看的东西，中途关掉就没了。

    retryable=False 用于内容/字段类拒绝：同样的内容再提交还是同一条错误，
    重试只会把自己打进平台限流（真机上 2 次白重试就把「撞重名」变成了
    「提交频繁」，原始原因反而被埋掉）。
    """
    if retryable and attempt <= max_retries:
        logger.warning(f"第{attempt}次失败: {err}，重试中...")
        await page.wait_for_timeout(retry_wait_ms(attempt))
        return
    logger.error(f"失败: {err}")
    if not err_tag:
        return
    try:
        err_path = SCRIPT_DIR / f"error_{err_tag}.png"
        await page.screenshot(path=str(err_path))
        logger.error(f"截图: {err_path}")
    except Exception:
        pass


# _wait_publish_result 行为参数
_PUBLISH_POLL_MS = 200        # 轮询间隔
_RECLICK_SILENT_S = 5.0       # 按钮在、且无瞬态 toast 持续此秒数 → 判定点击被吞
_RECLICK_MAX = 2              # 自愈重点击次数上限
_RECLICK_TIMEOUT_MS = 2000    # 重点击的 actionability 超时——按钮处于 loading/disabled
                              # （首次点击其实已生效）时必须快速失败，不能用 Playwright
                              # 默认 30s 阻塞整个轮询，也避免真点下去造成重复提交
_RECLICK_BUDGET_S = 7.0       # 发起重点击所需的最少剩余预算（2s 点击 + 5s 观察）。
                              # 不点白点：点完就超时的重点击观察不到结果，
                              # 还会在新建章节流程留下重复提交风险
_SUBMIT_CONFIRM_GRACE_S = 5.0  # 按钮消失后等待「提交确认」信号（接口 code /
                               # 页面导航离开编辑器）的宽限窗

# 「发布设置」弹窗页脚那颗提交按钮的文案。2026-09 番茄改版把它由「确认发布」
# 改成「确认提交」（弹窗标题仍是「发布设置」，其余选项不变），而 has_text 传
# 字符串是**子串**匹配——「确认发布」匹配不到「确认提交」，count()==0 就把每
# 一章都判成"未找到确认发布按钮"。三条提交路径共用 _submit_confirm_publish，
# 于是表现为整批中止而非零星失败（issue #3，2026-09-23 报告）。
# 两种文案都认：平台灰度期或回滚任一版本都能提交。
# 必须整词匹配（与 _navigate_to_publish_settings 里「确定/确认」同一理由）：
# 不带锚的 "确认" 会命中这颗页脚按钮，若「发布设置」弹窗已挂上，就等于跳过
# 定时开关直接立即发布，且不可逆。
_CONFIRM_SUBMIT_RE = re.compile(r"^\s*(?:确认提交|确认发布)\s*$")


def _is_publish_success_url(url) -> bool:
    """判断 URL 是否是「提交成功后应落到」的页面：章节管理页。

    只认 chapter-manage，不认"任意非编辑器页"——会话中途掉线会跳 /login，
    /login 也离开了编辑器，若把它当成功就又制造静默漏章（正是本次要消灭的
    bug 类）。故成功导航必须是显式的 chapter-manage，掉登录页/错误页一律
    不算成功、按未提交处理触发重试。

    曾经旁边还有个 _is_editor_url（"URL 还在 /publish 就算编辑器页"），
    2026-08-30 复查时已无任何调用方——它的语义正是上面那段警告要防的
    "任意非编辑器页都算成功"，留着只会被人顺手捡起来重演漏章，故删除。
    """
    return "chapter-manage" in (url or "")


async def _await_submit_confirmation(page, verdict_holder, *,
                                     grace_s: float = _SUBMIT_CONFIRM_GRACE_S):
    """页脚提交按钮（「确认提交」/「确认发布」，见 _CONFIRM_SUBMIT_RE）消失后，
    等待提交真正落地的确认信号。

    按钮消失 ≠ 提交成功：对话框被异常关闭（点击被吞后 DOM 重建、弹窗抢焦点）
    时按钮同样消失，而章节根本没提交。（成因之一"填完时间后裸按 Escape 把
    Modal 一起关掉"已于 2026-09-03 从 publish_scheduled 里删除，见那里的注释。）
    2026-07-24 实测
    该假成功让 748 章的定时发布批量漏掉 151 章——日志全记"成功"，平台上
    却无此章，正文只留在自动草稿里（草稿箱大量堆积是同一根因的另一面）。

    确认信号二选一（宽限窗内轮询）：
      a) publish_article 接口 code 判定已写入 verdict_holder（响应可能在途，
         这也顺带修掉了"按钮消失抢在 body 补抓完成之前返回"的竞态）；
      b) 页面已导航到 chapter-manage（实测提交成功后 SPA 跳回章节管理页；
         修改排期流程本就在 chapter-manage 页上弹窗，天然立即满足）。
         只认 chapter-manage：会话掉线跳 /login 也离开了编辑器，但绝不能
         当成功——否则又是静默漏章。见 _is_publish_success_url。
    返回 verdict（'success'/'fail'/'daily_limit'）或 'navigated'；
    宽限窗耗尽仍无任何信号返回 None，调用方按未提交处理（宁可失败重试，
    重复章可见可删，静默漏章不可见——151 章即为代价）。
    """
    deadline = time.monotonic() + grace_s
    while True:
        v = verdict_holder.get("verdict")
        if v:
            return v
        try:
            url = page.url
        except Exception:
            url = ""
        if _is_publish_success_url(url):
            return "navigated"
        if time.monotonic() >= deadline:
            return None
        await page.wait_for_timeout(_PUBLISH_POLL_MS)


async def _wait_publish_result(page, confirm_btn, *, timeout: int | None = None):
    """点击页脚提交按钮后判定发布结果，每 200ms 轮询，按真实时钟控制超时。

    判定规则（实测）:
    - publish_article 接口回 code==0 → 成功；code!=0 → 失败/上限（权威信号，
      优先于按钮，见 _interpret_publish_response）
    - 按钮消失 → 进入确认宽限窗（_await_submit_confirmation）：等接口 code
      或页面导航离开编辑器；两者皆无 → 判未提交失败。按钮消失本身不再
      直接算成功——对话框被异常关闭时按钮同样消失而章节没提交
      （2026-07-24 定时发布批量漏 151 章的根因）
    - toast 含上限文案 → 抛 DailyLimitReached（上层中止整批、记录剩余章节）
    - 瞬态 toast 含失败/错误等 → 立即抛 RuntimeError（不再傻等超时）
    - 按钮在、且连续 5s 无瞬态 toast（常驻公告不算响应）→ 疑似点击被
      遮挡/吞掉（与"下一步"被吞同类问题），自愈：限时重点击；
      仅在剩余预算 ≥ 点击+观察窗时才发起，避免点完即超时的无效点击
    - 超时按钮仍在 → 抛 RuntimeError，注明期间有无页面提示
    - 按钮可见性检测出错 → 状态未知，继续轮询（不当成功）

    平台失败提示（上限/敏感词等）是 Arco Message toast，~3 秒自动消失，
    必须趁还在时捕获。所有捕获到的 toast 文本都写入日志。

    接口判定 2026-06-26 真机抓包接入：提交最终调 /api/author/publish_article/v0/，
    业务结果在 200 响应的 JSON `code` 里（按钮消失区分不了 code!=0 的被拒）。

    注意本函数只是**单章实时判定**，依据是页面/接口层面的信号。批次收尾还有
    一道 reconcile_after_batch：拿平台真实章节列表核对"日志记成功的章"是否
    真的存在。两道都要有——2026-07-24 漏 151 章那次，日志全程"成功"。
    """
    if timeout is None:
        timeout = _browser_timeout
    # 真实时钟截止：每 tick 除 200ms 睡眠外还有 CDP 往返耗时，
    # 按固定迭代数算会让实际超时膨胀到名义值的 1.5 倍以上（日志实测 23s vs 15s）
    deadline = time.monotonic() + timeout / 1000
    seen_toasts: list[str] = []
    last_activity = time.monotonic()  # 最近一次"页面有响应"（瞬态 toast 在场）的时刻
    reclicks = 0
    # 接口探针：窗口期内记录提交类接口的 (status, url)，只在失败时输出。
    # 纯观测不判定——为将来切换到"按接口响应码判定"积累真实格式数据。
    api_probe: list[str] = []
    grab_tasks: list = []  # 跟踪 body 异步补抓任务，收尾统一取消，避免孤儿任务告警
    # 提交接口的权威判定结果（由 publish_article 响应 body 的 code 解析得到）。
    # 一旦填入即优先于"按钮消失"启发式——见下方主循环。
    verdict_holder: dict = {}

    def _on_response(resp):
        try:
            url = resp.url
            if len(api_probe) < 20 and re.search(
                    r"draft|publish|chapter|submit|create|article", url, re.I):
                idx = len(api_probe)
                api_probe.append(f"{resp.status} {url[:160]}")
                # 提交接口(实测 /api/author/publish_article/v0/，业务结果藏在
                # 200 响应的 JSON `code` 里)——异步补抓 body，解析 code 写入
                # verdict_holder 作为权威判定信号。
                # 改期走 /api/author/article/modify_timer/v0/，业务结果同样在
                # 200 响应的 code 里。不认它的话改期只剩"按钮消失"这一个启发式：
                # 2026-08-20 改期 609 章时，第1396章 接口已 200、toast 已"修改成功"，
                # 只因按钮没消失被判失败，还白重试两次（去改一个已改好的章，
                # 反而引出"服务器开小差了"）。平台真实排期核对确认那次是成功的。
                if "publish_article" in url or "modify_timer" in url:
                    async def _grab(i=idx, r=resp):
                        try:
                            full = await r.text()
                            api_probe[i] += f" body={full[:300]}"
                            verdict, vmsg = _interpret_publish_response(full)
                            if verdict and "verdict" not in verdict_holder:
                                verdict_holder["verdict"] = verdict
                                verdict_holder["message"] = vmsg
                        except Exception:
                            pass
                    try:
                        grab_tasks.append(asyncio.create_task(_grab()))
                    except Exception:
                        pass
        except Exception:
            pass

    try:
        page.on("response", _on_response)
    except Exception:
        pass
    try:
        while True:
            toasts = await _visible_toast_texts(page)
            for t in toasts["messages"] + toasts["notifications"]:
                if t not in seen_toasts:
                    seen_toasts.append(t)
                    logger.info(f"    页面提示: {t}")
            _classify_toasts(toasts["messages"], toasts["notifications"])
            # 接口响应是权威信号，优先于"按钮消失"启发式：编辑被拒(code!=0)时
            # 对话框可能也关、按钮也消失，仅看按钮会把失败误报成"成功"。
            iv = verdict_holder.get("verdict")
            if iv == "success":
                return
            if iv == "daily_limit":
                raise DailyLimitReached(
                    limit_reached_msg(verdict_holder.get("message", "")))
            if iv == "fail":
                raise RuntimeError(
                    f"发布失败，接口返回: {verdict_holder.get('message', '')}")
            try:
                visible = await confirm_btn.is_visible()
            except Exception:
                visible = None  # 状态未知（页面跳转/上下文销毁等），不能当成功
            if visible is False:
                # 按钮消失只是必要条件——还需接口 code=0 或页面导航离开
                # 编辑器确认提交真正落地，否则按未提交失败（触发上层重试）。
                # 详见 _await_submit_confirmation（2026-07-24 定时发布漏 151 章根因）。
                outcome = await _await_submit_confirmation(page, verdict_holder)
                if outcome in ("success", "navigated"):
                    return
                if outcome == "daily_limit":
                    raise DailyLimitReached(
                        limit_reached_msg(verdict_holder.get("message", "")))
                if outcome == "fail":
                    raise RuntimeError(
                        f"发布失败，接口返回: {verdict_holder.get('message', '')}")
                if api_probe:
                    # 输出窗口期接口响应，供排查定时发布实际命中的提交端点
                    logger.info(f"    窗口期接口响应: {'; '.join(api_probe[:8])}")
                raise RuntimeError(
                    "提交按钮已消失但提交未获确认"
                    "（无接口 code=0 响应且页面仍停留在编辑器）——"
                    "对话框疑似被异常关闭，按未提交处理")
            now = time.monotonic()
            if visible:
                if toasts["messages"]:
                    # 瞬态 toast 在场=页面有响应（含同文本重复弹出）；
                    # 常驻 notification 不算，否则一条公告会让自愈永不触发
                    last_activity = now
                elif (now - last_activity >= _RECLICK_SILENT_S
                        and reclicks < _RECLICK_MAX
                        and deadline - now >= _RECLICK_BUDGET_S):
                    reclicks += 1
                    last_activity = now
                    logger.warning(
                        f"    按钮未消失且无页面提示，疑似点击未生效，"
                        f"重新点击 (第{reclicks}次)")
                    try:
                        await confirm_btn.click(
                            no_wait_after=True, timeout=_RECLICK_TIMEOUT_MS)
                    except Exception as e:
                        logger.debug(f"    重新点击失败: {e}")
            if time.monotonic() >= deadline:
                break
            await page.wait_for_timeout(_PUBLISH_POLL_MS)
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass
        # 取消未完成的 body 补抓任务，避免函数返回后任务被 GC "destroyed but pending"
        for _t in grab_tasks:
            if not _t.done():
                _t.cancel()
    # ---- 超时失败：尽量多带现场信息（只在失败路径付出这些开销） ----
    if seen_toasts:
        extra = (f"；期间页面提示: {'; '.join(seen_toasts)}"
                 f"（未命中已知失败文案，如确为失败原因请补充词库）")
    else:
        extra = "；期间无任何页面提示"
    try:
        extra += f"；当前URL: {page.url}"
    except Exception:
        pass
    try:
        btn_html = await confirm_btn.evaluate(
            "el => (el.outerHTML || '').slice(0, 160)", timeout=1000)
        if btn_html:
            extra += f"；按钮状态: {btn_html}"
    except Exception:
        pass
    if api_probe:
        logger.info(f"    窗口期接口响应: {'; '.join(api_probe[:8])}")
    raise RuntimeError(f"提交按钮未消失，发布可能失败{extra}")


# ---------------------------------------------------------------------------
# 配置管理
# ---------------------------------------------------------------------------
def load_config() -> dict:
    global _browser_timeout
    cfg = DEFAULT_CONFIG.copy()
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
            else:
                # 合法 JSON 但不是对象（如 [] / 数字）→ 用默认配置，避免 update 抛 TypeError
                logger.warning("config.json 顶层不是对象，使用默认配置")
        except (json.JSONDecodeError, ValueError, TypeError, OSError):
            logger.warning("config.json 格式错误，使用默认配置")
    val = cfg.get("browser_timeout", DEFAULT_CONFIG["browser_timeout"])
    # 单位是毫秒；<1000 几乎必然是把"秒"误填成了毫秒（如 15），会让所有
    # 页面操作瞬间超时、整批失败——按无效处理。
    if not isinstance(val, (int, float)) or isinstance(val, bool) or val < 1000:
        logger.warning(
            f"browser_timeout 无效({val}，单位应为毫秒且 ≥1000)，"
            f"使用默认值 {DEFAULT_CONFIG['browser_timeout']}")
        val = DEFAULT_CONFIG["browser_timeout"]
    _browser_timeout = int(val)

    # 校验其余数值型配置项，避免手改 config.json 写入字符串/负数后在
    # range()、wait_for_timeout() 等处抛 TypeError 中断整个上传任务。
    for key, minimum in (("delay_between_chapters", 0),
                          ("max_retries", 0),
                          ("default_per_day", 1)):
        v = cfg.get(key, DEFAULT_CONFIG[key])
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v < minimum:
            logger.warning(f"{key} 无效({v})，使用默认值 {DEFAULT_CONFIG[key]}")
            v = DEFAULT_CONFIG[key]
        cfg[key] = int(v)
    return cfg


def get_browser_timeout() -> int:
    """返回当前 browser_timeout 值（ms），供外部模块使用。"""
    return _browser_timeout


# ---------------------------------------------------------------------------
# MD 文件解析
# ---------------------------------------------------------------------------
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
               "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
               "十": 10, "百": 100, "千": 1000}

# 中文数字的字表：解析（_cn_to_int）与排序（natural_sort_key）共用同一份，
# 别处再抄一遍就会两边对不上。
# 注意：拼正则时插的是**字符本身**，不是带方括号的字符类——把 "[...]" 整个
# 塞进 "[^...]" 里会在方括号中再套一个方括号，正则的意思整个变了（文本段
# 匹配不到，排序键只剩数字段，顺序退化成输入序）。
_CN_NUM_CHARS = "".join(_CN_DIGITS)

# 排序键的分段：文本段与数字段**交替**（偶数位文本、奇数位数字），
# 数字段可以是阿拉伯数字，也可以是中文数字。
#
# 这个形状必须和改前一致（改前是 re.split(r"(\d+)")，切出来的段也是
# 文本/数字交替）。改形状等于改老用户的发布顺序：改前「001_x.md」的首段
# 是空文本（'' < 'chapter'），数字开头的名字排在文字开头的前面；换成
# 「先文本后数字」的形状后，001_序章.md 会排到 chapter-1.md **后面**。
# 实测同一个目录里混用这两种命名时，整个顺序会翻过来——而目录顺序 =
# 章节位置 = 发布顺序 = 读者看到的顺序。
_SORT_TOKEN_RE = re.compile(rf"(\d+|[{_CN_NUM_CHARS}]+)")

# 「第X章（中文数字）」的两条正则。放模块级编译一次：这两个函数是**每个
# 章节文件**都要跑一遍的，把 f-string 写在函数里等于每个文件都重建一次
# 模式字符串再让 re 去哈希一遍（实测 5291 个文件多花 0.5ms，不多，但
# 纯属白费）。
_CN_CHAPTER_NUM_RE = re.compile(rf"^第([{_CN_NUM_CHARS}]+)[章回节话]")
_CN_CHAPTER_PREFIX_RE = re.compile(
    rf"^第[{_CN_NUM_CHARS}]+[章回节话][\s:：_\-]*", re.IGNORECASE)

# 标题前缀的四种写法（见 _strip_chapter_prefix 的例子）。模块级编译一次：
# 这个函数每个章节文件都要跑一遍，把模式字符串写在函数里等于每个文件重建
# 一次、再让 re 去哈希一遍。
_PREFIX_PATTERNS = (
    re.compile(r"^第\s*\d+\s*[章回节话][\s:：_\-]*", re.IGNORECASE),
    _CN_CHAPTER_PREFIX_RE,
    re.compile(r"^\d+[\s:：_\-]+", re.IGNORECASE),
    re.compile(r"^chapter[\s_\-]*\d+[\s_\-]*", re.IGNORECASE),
)


def natural_sort_key(path: Path):
    """自然排序: 001 < 2 < 10；中文数字同样按数值排（第一章 < 第二章 < 第十章）。

    原来只把阿拉伯数字当数字切分，中文数字退化成字符比较——「第一章…第十二章」
    排成 1,7,3,9,2,5…。而番茄的目录顺序 = 章节位置 = 发布顺序，这样发出去
    读者直接看到乱序，且位置 3 天后就不能再移了。README 的「MD 文件格式」
    明确写着支持「第X章（中文）」，所以这是照文档用法就会踩的坑。

    一个例外要说清楚：**以中文数字开头**的文件名（"一.md"、"十二.md"）仍
    按字符比，不按数值。改前中文数字一律当文本，「一.md」「二.md」…
    「十二.md」排出来是 1,7,3,9,2,5,…（乱的——中文数字按码位比，和上面
    「第一章…第十二章」那套次序一样）。改成按数值当然更整齐，
    但那等于把老用户这一批文件的先后整个换掉——而文件顺序就是章节位置，
    3 天后移不回来。为了不悄悄改掉别人的书，这里保持改前的样子；
    「第X章」那种带前缀的写法（README 里的例子）按数值排。

    键是 (元素序列, 原名) 两段：
      元素序列的形状固定为「偶数位文本、奇数位数字」，两个名字比较时永远
      是文本比文本、数字比数字。这一条改前也是成立的（改前的键同样是
      re.split 出来的交替段），不是这次新加的保证。
      末尾挂原名做兜底：元素序列完全相同时（只差大小写，或数值相同但写法
      不同——「01_x.md」与「1_x.md」、「第01章.md」与「第1章.md」）也能分出
      先后，排序结果不依赖文件系统的枚举顺序。这类同名对改前是按文件
      系统枚举顺序排的（本来就不确定），现在是确定的。
    """
    parts = _SORT_TOKEN_RE.split(path.name)
    # 名字**以中文数字开头**（"一.md"、"十二.md"）：改前它整段是文本，现在
    # 的切法会切成「空文本 + 数字段」，而空文本排在所有文字前面——于是
    # "一.md" 会跑到 "chapter-1.md" 前面，顺序整个翻过来（实测）。
    # 把它并回文本段：合并掉的是「空文本 + 数字段 + 文本段」三段里的前两段，
    # 段数减二，文本/数字的奇偶位不变，比较时仍然不会拿 int 和 str 互比。
    if (len(parts) >= 3 and parts[0] == "" and parts[1]
            and all(c in _CN_NUM_CHARS for c in parts[1])):
        parts = [parts[1] + parts[2]] + parts[3:]
    key = []
    for i, s in enumerate(parts):
        if i % 2 == 0:
            key.append(s.lower())        # 文本段
        elif s.isdecimal():
            key.append(int(s))            # 数字段（阿拉伯）
        else:
            key.append(_cn_to_int(s))     # 数字段（中文）
    return (tuple(key), path.name)


def _cn_to_int(cn: str) -> int:
    """中文数字转阿拉伯数字: 十六->16, 一百二十三->123, 二十->20"""
    result, current = 0, 0
    for ch in cn:
        val = _CN_DIGITS.get(ch)
        if val is None:
            return 0
        if val >= 10:  # 十百千
            if current == 0:
                current = 1
            result += current * val
            current = 0
        else:
            current = val
    result += current
    return result


def _extract_chapter_num(text: str) -> str | None:
    """
    从文本中提取章节号（纯数字字符串）。

    支持格式（前导零自动去除）:
        "001_标题"           -> "1"
        "046_标题"           -> "46"
        "第27章_标题"        -> "27"
        "第 27 章 标题"      -> "27"
        "第十六章 发布会"    -> "16"
        "第一百二十三章 标题" -> "123"
        "第27回 黛玉葬花"    -> "27"
        "第十六话 出发"      -> "16"
        "chapter-027"        -> "27"
        "Chapter 3 - Title"  -> "3"
    """
    # 1) 纯数字开头: 001_xxx, 027 xxx, "39 标题", "39章/话"
    #    要求数字后是结尾/分隔符/章回节话，避免把 "2023年的夏天" 误判成章节号 2023
    m = re.match(r"^(\d+)(?=$|[\s:：_\-.、章回节话])", text)
    if m:
        return str(int(m.group(1)))
    # 2) 第X章/回/节/话 - 阿拉伯数字: 第27章, 第 27 章, 第27回
    m = re.match(r"^第\s*(\d+)\s*[章回节话]", text)
    if m:
        return str(int(m.group(1)))
    # 3) 第X章/回/节/话 - 中文数字: 第十六章, 第一百二十三回
    m = _CN_CHAPTER_NUM_RE.match(text)
    if m:
        num = _cn_to_int(m.group(1))
        if num > 0:
            return str(num)
    # 4) chapter-027, Chapter 3
    m = re.match(r"^chapter[_\-\s]*(\d+)", text, re.IGNORECASE)
    if m:
        return str(int(m.group(1)))
    return None


def _strip_chapter_prefix(text: str) -> str:
    """
    去掉标题中的章节号前缀，只保留标题文字。

    "第 27 章 重新开始"  -> "重新开始"
    "第27章重新开始"      -> "重新开始"
    "第27回 黛玉葬花"    -> "黛玉葬花"
    "第十六话 出发"      -> "出发"
    "001 新的旅程"        -> "新的旅程"
    "001：新的旅程"       -> "新的旅程"
    "chapter-3 出发"      -> "出发"
    "Chapter 3 - Hello"  -> "Hello"
    """
    original = text.strip()
    for pat in _PREFIX_PATTERNS:
        cleaned = pat.sub("", original).strip()
        if cleaned and cleaned != original:
            return cleaned
    return original


def parse_md_file(fp: Path) -> tuple:
    """
    解析 MD 文件，返回 (chapter_num, title, content)。

    章节号提取优先级: 文件名 > 标题中 "第X章"
    标题提取优先级:  首行 # 标题(去前缀) > 文件名(去前缀)

    支持的文件名:
        001_标题.md / 第27章.md / chapter-027.md / 第 3 章 出发.md

    支持的 # 标题:
        # 第 27 章 重新开始 / # 重新开始 / # 001 新的旅程
    """
    try:
        text = fp.read_text(encoding="utf-8-sig").strip()
    except UnicodeDecodeError:
        text = fp.read_text(encoding="gbk", errors="replace").strip()
        if "\ufffd" in text:
            logger.warning(f"{fp.name}: 编码异常，部分内容可能损坏")
    lines = text.split("\n")

    heading = None      # 原始 # 标题
    content_start = 0

    # 标题只认首行的 "# "（text 读入时已 strip，首行即首个非空行）。
    # 不能扫全文找第一个 "# "：正文中部的 "# 场景X" 会被当成标题，
    # 且它之前的全部正文被静默丢弃——发布出去的章节缺前半截。
    if lines:
        first = lines[0].strip()
        if first.startswith("# "):
            heading = first[2:].strip()
            content_start = 1

    content = "\n".join(lines[content_start:]).strip()

    # ---- 提取章节号 ----
    # 优先从文件名提取
    chapter_num = _extract_chapter_num(fp.stem)
    # 其次从 heading 提取
    if chapter_num is None and heading:
        chapter_num = _extract_chapter_num(heading)

    # ---- 提取标题 ----
    if heading:
        title = _strip_chapter_prefix(heading)
    else:
        title = _strip_chapter_prefix(fp.stem)

    # 兜底
    if not title:
        title = fp.stem

    return chapter_num, title, content


def parse_md_files(files: list) -> tuple:
    """解析多个 MD 文件，跳过无法读取的，返回对齐的 (files, parsed)。

    parse_md_file 只兜底编码错误；磁盘读取 OSError（文件在扫描后被删、
    云端按需文件离线、权限不足）若不处理，会让整次刷新/上传在列表推导处
    整段崩掉——GUI 在隐藏控制台（run.bat 后台静默启动）/pythonw 下无可见报错（刷新像没反应），且崩溃点之后
    _all_parsed 与 _all_files 失配，后续按日期筛选会在索引处 IndexError。
    逐个解析、跳过坏文件，并保持两个返回列表一一对齐。
    """
    kept_files: list[Path] = []
    parsed: list[tuple] = []
    for f in files:
        try:
            parsed.append(parse_md_file(f))
            kept_files.append(f)
        except OSError as e:
            logger.warning(f"跳过无法读取的文件 {f.name}: {e}")
    return kept_files, parsed


def get_md_files(directory: Path) -> list:
    exts = (".md", ".txt")
    files: list[Path] = []
    subdirs: list[Path] = []
    for item in directory.iterdir():
        if item.is_dir():
            subdirs.append(item)
        elif item.is_file() and item.suffix.lower() in exts:
            files.append(item)
    files.sort(key=natural_sort_key)
    # 子文件夹中的文件也视为有效章节
    subdirs.sort(key=natural_sort_key)
    for sub in subdirs:
        try:
            sub_files = [f for f in sub.iterdir()
                         if f.is_file() and f.suffix.lower() in exts]
        except OSError:
            logger.warning(f"无法访问子文件夹: {sub.name}")
            continue
        sub_files.sort(key=natural_sort_key)
        files.extend(sub_files)
    return files


def strip_md_formatting(text: str) -> str:
    """去掉 Markdown 格式标记，保留纯文本段落。"""
    # 移除图片
    text = re.sub(r"!\[.*?\]\(.*?\)", "", text)
    # 移除链接，保留文字
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # 移除加粗/斜体
    text = re.sub(r"\*{1,3}(.*?)\*{1,3}", r"\1", text)
    text = re.sub(r"_{1,3}(.*?)_{1,3}", r"\1", text)
    # 移除删除线
    text = re.sub(r"~~(.*?)~~", r"\1", text)
    # 移除标题标记
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    # 移除引用标记
    text = re.sub(r"^>\s?", "", text, flags=re.MULTILINE)
    # 移除分隔线
    text = re.sub(r"^[-*_]{3,}\s*$", "", text, flags=re.MULTILINE)
    # 移除代码块标记
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    # 移除 HTML 注释
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    # 移除 HTML 标签——只认真实标签形状（字母/斜杠开头、不跨行）。
    # 宽松的 <[^>]+> 会把正文里成对颜文字 (>_<)…(>_<) 或散落的 < … >
    # 之间的内容当成"标签"整段删除（[^>] 还能匹配换行，可跨段误删几千字）
    text = re.sub(r"</?[a-zA-Z][^>\n]*>", "", text)
    # 移除任务列表标记 (- [ ] / - [x]，须在普通列表标记之前处理)
    text = re.sub(r"^\s*[-*+]\s+\[[ xX]\]\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+[.)]\s+\[[ xX]\]\s*", "", text, flags=re.MULTILINE)
    # 移除无序列表标记 (- / * / + 开头)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    # 移除有序列表标记 (1. / 2) 等)
    text = re.sub(r"^\s*\d+[.)]\s+", "", text, flags=re.MULTILINE)
    # 合并连续空行为单个空行
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def deduplicate_titles(
    parsed_chapters: list[tuple[str | None, str, str]],
) -> list[tuple[str | None, str, str]]:
    """
    检测并处理重复标题。

    对于重复的标题，追加章节号后缀使其唯一:
      "选择" (第33章) -> "选择（33）"
      "选择" (第39章) -> "选择（39）"

    如果没有章节号，则追加序号:
      "选择" (无章节号, 第2个) -> "选择（2）"

    不重复的标题不做任何修改。
    """
    # 统计标题出现次数
    title_counts = Counter(title for _, title, _ in parsed_chapters)
    dup_titles = {t for t, c in title_counts.items() if c > 1}

    if not dup_titles:
        return parsed_chapters

    # 给重复的标题加后缀
    # used 跟踪所有已使用的标题，防止后缀后仍然碰撞
    used: set[str] = {t for _, t, _ in parsed_chapters if t not in dup_titles}
    seen: dict[str, int] = {}
    result = []
    for chapter_num, title, content in parsed_chapters:
        if title not in dup_titles:
            result.append((chapter_num, title, content))
            continue
        suffix = chapter_num if chapter_num else str(seen.get(title, 1))
        new_title = f"{title}（{suffix}）"
        seen[title] = seen.get(title, 1) + 1
        while new_title in used:
            new_title = f"{title}（{seen[title]}）"
            seen[title] += 1
        used.add(new_title)
        result.append((chapter_num, new_title, content))
    return result


# ---------------------------------------------------------------------------
# 浏览器操作
# ---------------------------------------------------------------------------
async def create_context(p, headless=False):
    """创建浏览器上下文，如有已保存的登录状态则加载。"""
    browser = await p.chromium.launch(headless=headless)
    try:
        if AUTH_FILE.exists():
            try:
                context = await browser.new_context(storage_state=str(AUTH_FILE))
            except Exception as e:
                # 登录状态文件损坏（半截 JSON 等）→ 降级为全新会话，
                # 而不是让整个任务裸崩；用户重新 login 即可。
                logger.warning(f"登录状态文件无法加载({e})，已忽略——请重新运行 login")
                context = await browser.new_context()
        else:
            context = await browser.new_context()
    except Exception:
        await close_browser_safely(browser)
        raise
    # 授予剪贴板权限，用于可靠的粘贴操作
    await context.grant_permissions(
        ["clipboard-read", "clipboard-write"], origin=BASE_URL
    )
    return browser, context


async def settle_page(page, timeout=None):
    """给页面一个「碰巧很快静下来就用上」的短窗口，静不下来立刻返回。

    番茄的埋点/轮询一直在发请求，作家后台**永远不会**进入 networkidle —— 每次
    都必然走到超时。Playwright 默认 30 秒，于是「正在获取章节列表…」这类状态
    每次白等 30 秒。真正的就绪判据是调用方后面的 wait_for_selector / 提取 JS
    自带的表格等待，所以这里超时不是错误，是常态。

    各调用点原来各写一遍这个 try/except，改一次上限就得挨个改。
    """
    try:
        await page.wait_for_load_state(
            "networkidle", timeout=timeout or NETWORKIDLE_MS)
    except PWTimeout:
        pass


def _at_target_path(current_url, target_url) -> str:
    """current_url 是否已经到了 target_url 那个页（只比 path，不比 query）。

    宽松匹配: 目标 path 是当前 path 的前缀即可——SPA 可能在后面追东西，
    但不会把你送到一个不相干的 path。宁可放过一个变形，也不能把正常导航判成失败。

    真机实测(2026-08-21): 番茄会在 path 后面拼上 **&书名**（URL 编码），落地后是
        /main/writer/chapter-manage/7613749318914149401&%E8%AF%B8%E5%A4%A9...
    前一版只允许后面跟 "/"，于是把这种正常导航判成失败，连带批末对账
    那道安全网一起挂掉（且报成“会话失效”，而登录好好的）。所以分隔符要包含 & 。
    """
    from urllib.parse import urlsplit
    cur = urlsplit(current_url or "").path.rstrip("/")
    want = urlsplit(target_url or "").path.rstrip("/")
    if not want:
        return False
    if cur == want:
        return True
    # 要求紧跟着一个分隔符，而不是裸 startswith：否则 …/123 会匹配到 …/1234。
    return cur.startswith(want) and cur[len(want):len(want) + 1] in ("/", "&", "?", "#")


async def goto_with_login_retry(page, url, *, wait_until="load"):
    """打开作家后台页面，并区分"会话真失效"与"误跳登录页"。

    实测(2026-06-10): 机器高负载时（如另一个自动化程序占满 CPU/网络），
    作家后台 SPA 的鉴权请求（/api/user/info 等）超时，前端会把仍然有效的
    会话误判为未登录并跳转 /login。重试一次即可区分：瞬态失败第二次就能
    进入目标页，真失效则两次都被重定向。

    返回 True=已进入目标页；False=没进去（被重定向到登录页，或两次都没到目标页）。

    goto 超时本身不算失败（页面可能已部分加载），但**必须确认真的到了目标页**：
    自从 goto 加上超时上限后，它可能在导航**提交之前**就超时，此时 page.url
    还停在上一个页面——而“不在登录页”并不等于“到了目标页”。早先只看
    /login 的写法会在旧页面上报成功，调用方接着就在错页上干活：
    fetch_chapter_items 拿到陈旧签名或直接报“没抓到 chapter_list”，而后者在
    run_creation_batch 里等于整批静默关掉逐章防漏章的守卫。

    注意: SPA 的鉴权跳转是异步的——domcontentloaded 时 URL 往往还停在
    目标页，立刻检查会漏掉随后才发生的 /login 跳转（实测如此）。所以
    每次导航后留一个观察窗，等跳转发生或确认没有跳转再下结论。
    """
    for attempt in (1, 2):
        try:
            # 必须给上限: wait_until="load" 要等所有子资源，而平台的埋点/广告连接
            # 可能一直不结束；超时又在下面被吞掉，于是每次白等 Playwright 默认的
            # 30 秒。本函数本来就"以最终 URL 为准、不把超时当失败"，短上限无损。
            await page.goto(url, wait_until=wait_until,
                            timeout=get_browser_timeout())
        except PWTimeout:
            pass
        if "/login" not in page.url:
            try:
                await page.wait_for_url("**/login**", timeout=4000)
            except PWTimeout:
                pass  # 观察窗内没跳登录页 = 真的进来了
        if "/login" not in page.url:
            # 到没到目标页看 path（忽略 query：SPA 会自己改 query）。
            if _at_target_path(page.url, url):
                return True
            if attempt == 1:
                await page.wait_for_timeout(1000)
                continue
            logger.error(
                f"  导航未到达目标页（现在在 {page.url}）——多为 goto 在提交前超时，"
                f"可适当调大 config.json 里的 browser_timeout")
            return False
        if attempt == 1:
            await page.wait_for_timeout(3000)
    return False


async def save_auth(context) -> bool:
    """保存当前登录状态（原子写：tmp+rename，防进程中断留下半截 JSON）。

    保存失败不应影响本次任务结果，只告警。storage_state 走 CDP，
    浏览器挂死时会无限悬停，故加超时（超时走同一条告警路径）。

    返回是否保存成功——登录流程必须检查：失败时 AUTH_FILE 还是旧账号的
    会话，若照常复制成命名账号文件，会把旧账号 cookie 静默挂到新账号名下。
    其余调用方（任务收尾的顺手保存）可忽略返回值。
    """
    tmp = AUTH_FILE.with_suffix(AUTH_FILE.suffix + ".tmp")
    try:
        state = await asyncio.wait_for(context.storage_state(), timeout=30)
        # 这个文件装的是**登录 cookie**，同机别的用户能读走就等于账号被接管。
        # 用 os.open(..., 0o600) 直接按最终权限创建：write_text 会先按
        # open() 的默认权限（POSIX 上 0644）建出文件，cookie 有那么一小段
        # 时间是人人可读的，事后 chmod 只是把窗口关上而已。
        # Windows 上 0o600 不起作用（靠目录 ACL），但开着也无害。
        # os.open 的 mode 只在「创建」时生效——上次运行残留的 tmp（老版本
        # 写的，0644）不会被改，所以先把它删掉，免得新 cookie 写进一个
        # 宽权限的文件里。
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            # 删不掉残留的 tmp（Windows 上被扫描器占着）：那就先把权限收紧
            # 再写——别让新 cookie 进一个宽权限的旧文件里。收不紧就干脆
            # 不保存（登录路径会把这次当成保存失败，用户重新登录一次即可）。
            try:
                os.chmod(tmp, 0o600)
            except OSError as _e2:
                logger.warning(f"登录状态临时文件删不掉且收不紧权限"
                               f"（本次不保存登录状态）: {_e2}")
                return False
        _fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(_fd, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(state, ensure_ascii=False))
        try:
            os.chmod(tmp, 0o600)
        except OSError as _e:
            # 收不紧要说一声：静默 pass 的话，权限还是宽的而没人知道。
            logger.warning(f"登录状态文件权限收不紧（不影响本次登录）: {_e}")
        # Windows 上 rename 可能被实时扫描短暂挡住（WinError 5 拒绝访问），
        # 实测本机约 10% 的概率、且常连着失败几次。重试即可落盘：内容已经
        # 完整写进 tmp，每次重试只是重新 rename，不必再取一次 storage_state。
        for attempt in range(RENAME_RETRIES):
            try:
                tmp.replace(AUTH_FILE)
                break
            except PermissionError:
                if attempt == RENAME_RETRIES - 1:
                    raise
                await asyncio.sleep(RENAME_BACKOFF_S * (attempt + 1))
        return True
    except Exception as e:
        logger.warning(f"保存登录状态失败(不影响本次结果): {e}")
        # 清掉残留 tmp（与 GUI _atomic_write_json 对称）：它含完整登录
        # cookie，留在目录里有被 git add . 连带提交的泄露风险
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


async def close_browser_safely(browser, timeout_s: float = 30):
    """关闭浏览器，带超时保护——关不掉就放弃等待，不让收尾阻塞结果汇报。

    实测(2026-06-08): 修改任务最后一章保存后浏览器窗口立即消失，但个别
    chrome 子进程卡在退出阶段 41 分钟；Playwright 的 close() 要等浏览器
    进程整体退出、driver 回执后才返回——期间无日志无汇总，GUI 看起来
    像卡死。章节早已提交成功，关浏览器不应把结果汇报当人质。

    注意: close() 超时说明浏览器进程已挂死，随后的 playwright stop
    （async with 退出时的 transport 等待）也可能同样阻塞——所以 GUI 的
    完成汇报必须放在 async with 块内、本函数之后立即发出。
    """
    try:
        await asyncio.wait_for(browser.close(), timeout=timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        # TimeoutError 的 str() 为空，需给出明确文案
        logger.warning(
            f"关闭浏览器超过 {timeout_s:g} 秒未完成（浏览器进程疑似挂死），"
            f"放弃等待，不影响本次结果")
    except Exception as e:
        logger.warning(f"关闭浏览器失败(不影响本次结果): {e}")


async def dismiss_overlays(page, draft_action="放弃"):
    """
    关闭可能遮挡按钮的弹窗:
      1. "提示" 草稿恢复弹窗 -> 点 draft_action 指定的按钮
      2. React Tour 新手引导  -> 用 JS 直接移除
    注意: fill_chapter 已改用 page.evaluate 操作 DOM，不受弹窗影响。
          此函数主要确保 "存草稿"/"下一步" 等按钮可以被 Playwright 点击。

    draft_action: 草稿恢复弹窗按哪个按钮。
      - "放弃"    : 丢弃草稿。开页时用——清掉上次遗留的旧草稿，从已发布内容开始。
      - "继续编辑": 保留草稿。填入新内容后点"下一步"再弹此窗时用——此时草稿正是我们
                    刚填的新内容，必须保留，否则本次编辑会被丢掉（见 edit_one_chapter）。
    """
    await page.wait_for_timeout(800)

    # 1. 草稿恢复弹窗: "有刚刚更新的草稿/章节，是否继续编辑？"
    try:
        draft_hint = page.locator("text=是否继续编辑")
        if await draft_hint.count() > 0:
            action_btn = page.locator("button", has_text=draft_action)
            if await action_btn.count() > 0:
                await action_btn.first.click()
                await page.wait_for_timeout(800)
    except Exception:
        pass

    # 2. React Tour 新手引导 -> 直接用 JS 移除 DOM 节点（比逐步点击更可靠）
    try:
        await page.evaluate("""() => {
            const tour = document.getElementById('___reactour');
            if (tour) tour.remove();
            // 同时移除可能的遮罩层
            const masks = document.querySelectorAll('[class*="reactour"], [class*="mask"]');
            for (const m of masks) {
                if (m.style && (m.style.position === 'fixed' || m.style.position === 'absolute')) {
                    m.remove();
                }
            }
        }""")
    except Exception:
        pass


async def wait_for_editor_ready(page, timeout=None, draft_action="放弃"):
    """等待章节编辑器加载完成。

    draft_action: 草稿恢复弹窗的处理方式，透传给 dismiss_overlays。
                  新建/修改章节均传"放弃"（修改流程丢弃残留草稿后再 clear+fill 重填）。
    """
    if timeout is None:
        timeout = _browser_timeout
    # networkidle 只当"碰巧静下来就用上"的加速，静不下来不是错误（settle_page
    # 的注释里写了原因: 番茄的埋点/轮询让作家后台永远不进 networkidle）。
    # 这里原来是硬等且超时即抛——2026-08-30 第1385章就是这么挂的: 前一次尝试
    # 留下弹窗后页面一直有请求，两次重试都在这一行超时（15000ms），
    # 连"正文字数"都没打出来，最后 3710 章全部未处理。
    # 真正的就绪判据是下面两个选择器。
    await settle_page(page)
    # 等待 ProseMirror 编辑器出现
    await page.wait_for_selector(".ProseMirror", timeout=timeout)
    # 等待标题输入框出现
    await page.wait_for_selector("input[placeholder='请输入标题']", timeout=timeout)
    await page.wait_for_timeout(500)
    # 关闭弹窗/引导层
    await dismiss_overlays(page, draft_action=draft_action)


async def _get_word_count(page) -> int:
    """从页面顶部获取正文字数，返回整数。"""
    try:
        els = page.locator("text=正文字数")
        # 正文里出现「正文字数」四个字时（第4577章第123行实测），顶部标签和正文
        # 段落会有两个匹配，对整个 locator 调 text_content() 会撞 Playwright
        # strict mode（resolved to N elements），异常被下面 except 吞掉 ->
        # 恒返回 0 -> 粘贴明明成功（截图里内容在、顶部 1926）却误报
        # 「正文粘贴失败 (字数=0)」。逐个 nth 取文本，按 DOM 顺序（顶部标签在
        # 前）取第一个含数字的；正文段落匹配不到数字就跳过。
        for i in range(await els.count()):
            # nth(i) 定位到单个元素，不受 strict mode 限制；
            # text_content() 也可能返回 None（节点暂无文本/正在重渲染）。
            txt = await els.nth(i).text_content()
            if not txt:
                continue
            # 去掉千分位逗号，避免 "1,234" 被截成 1。
            m = re.search(r"(\d[\d,]*)", txt)
            if m:
                return int(m.group(1).replace(",", ""))
    except Exception:
        pass
    return 0


def _prepare_body(content: str) -> str:
    """正文入框前的预处理: 去 Markdown 标记 + 去空行(空段落)。

    番茄编辑器粘贴纯文本时, 空行会生成多余空段落, 故逐行剔除纯空白行,
    段落之间用单个换行衔接。"""
    text = strip_md_formatting(content)
    return "\n".join(ln for ln in text.splitlines() if ln.strip())


async def fill_chapter(page, chapter_num: str | None, title: str, content: str):
    """
    在编辑器页面填入章节内容。

    全部通过 page.evaluate 直接操作 DOM，不使用 Playwright 的
    locator.click()/fill()，这样即使有弹窗/引导层遮挡也不会失败。
    """
    plain_content = _prepare_body(content)

    await page.evaluate(
        """([chapterNum, title, content]) => {
            const nativeSetter = Object.getOwnPropertyDescriptor(
                HTMLInputElement.prototype, 'value'
            ).set;

            // 1. 填写章节号
            if (chapterNum) {
                const inputs = document.querySelectorAll('input');
                for (const inp of inputs) {
                    if (inp.type === 'text'
                        && inp.placeholder !== '请输入标题'
                        && inp.offsetParent !== null) {
                        nativeSetter.call(inp, chapterNum);
                        inp.dispatchEvent(new Event('input', { bubbles: true }));
                        inp.dispatchEvent(new Event('change', { bubbles: true }));
                        break;
                    }
                }
            }

            // 2. 填写标题（合成 nativeSetter+input+change；CDP 实测在真实 React 字段
            //    上能 stick 不回灌，与正文一样可靠）
            const titleInput = document.querySelector(
                'input[placeholder="请输入标题"]'
            );
            if (titleInput) {
                nativeSetter.call(titleInput, title);
                titleInput.dispatchEvent(new Event('input', { bubbles: true }));
                titleInput.dispatchEvent(new Event('change', { bubbles: true }));
            }

            // 3. 粘贴正文 (ClipboardEvent -> ProseMirror)
            const editor = document.querySelector('.ProseMirror');
            if (editor) {
                editor.focus();
                const dt = new DataTransfer();
                dt.setData('text/plain', content);
                const evt = new ClipboardEvent('paste', {
                    clipboardData: dt,
                    bubbles: true,
                    cancelable: true,
                });
                editor.dispatchEvent(evt);
            }
        }""",
        [chapter_num or "", title, plain_content],
    )
    # 轮询等待正文写入完成（最多 5 秒）
    wc = 0
    for _ in range(10):
        await page.wait_for_timeout(500)
        wc = await _get_word_count(page)
        if wc > 0:
            break
    if wc > 0:
        # 字数远超粘贴内容 = 编辑器里有未清空的旧内容（清空被弹窗抢焦点等），
        # 拼接稿（约 2 倍字数）绝不能发布出去；1.5 倍+100 的余量足以容纳
        # 平台字数口径差异，又必拦截旧+新拼接
        limit = int(len(plain_content) * 1.5) + 100
        if wc > limit:
            raise RuntimeError(
                f"正文字数异常({wc}，预期约 {len(plain_content)})，"
                f"疑似旧内容未清空被拼接，请重试")
        logger.info(f"    正文字数 {wc}")
    else:
        raise RuntimeError("正文粘贴失败 (字数=0)，请重试")

    # 章节号回读校验：第一次进编辑器时章节号输入框可能尚未就绪/被 React 回灌，
    # 写入静默失效 → 章节号留空 → 发布时平台弹"章节序号只支持阿拉伯数字"，
    # 整章超时重试才偶然成功。这里像正文一样回读验证，没写进去就单独重写该字段
    # （nativeSetter 是覆盖赋值、不会与正文一样拼接），自愈而非把失败拖到发布阶段。
    if chapter_num:
        for _ in range(4):
            got = await page.evaluate(_READ_CHAPTER_NUM_JS)
            if got == str(chapter_num):
                break
            await page.evaluate(_WRITE_CHAPTER_NUM_JS, str(chapter_num))
            await page.wait_for_timeout(400)
        else:
            got = await page.evaluate(_READ_CHAPTER_NUM_JS)
            if got != str(chapter_num):
                raise RuntimeError(
                    f"章节号未能写入(读到 {got!r}，应为 {chapter_num})，请重试")


# 章节号输入框：编辑器里第一个可见的、非"标题"的文本输入框（与 fill 写入同口径）。
_READ_CHAPTER_NUM_JS = r"""() => {
    for (const inp of document.querySelectorAll('input')) {
        if (inp.type === 'text'
            && inp.placeholder !== '请输入标题'
            && inp.offsetParent !== null) {
            return inp.value || '';
        }
    }
    return null;  // 没有可见的章节号输入框（尚未就绪）
}"""

_WRITE_CHAPTER_NUM_JS = r"""(num) => {
    const nativeSetter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype, 'value').set;
    for (const inp of document.querySelectorAll('input')) {
        if (inp.type === 'text'
            && inp.placeholder !== '请输入标题'
            && inp.offsetParent !== null) {
            nativeSetter.call(inp, num);
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            inp.dispatchEvent(new Event('change', { bubbles: true }));
            return true;
        }
    }
    return false;
}"""


def _extract_draft_id(url: str) -> str | None:
    """从编辑器 URL 提取草稿 ID（.../publish/<id>?...）；全新空白章无 ID 时返回 None。

    存草稿时番茄有时把"新建章"复用到同一个进行中的草稿上（URL 落到同一个
    /publish/<id>），导致连续章节互相覆盖、每隔一章丢章（实测确认）。上层据此
    检测复用：两章落到同一 draftId ⇒ 先存的那章已被后一章覆盖、未独立保存，
    必须如实记入补传清单，绝不"报存成功却实际丢章"。
    """
    m = re.search(r"/publish/(\d+)", url or "")
    return m.group(1) if m else None


async def save_draft(page):
    """点击存草稿按钮并轮询保存结果。

    不能只等"已保存"——番茄编辑器有常驻的自动保存指示器也含"已保存"字样，
    `wait_for_selector("text=已保存")` 会立即命中它，把"字段校验被拒、本次其实
    没存成"误判为成功（实测：存草稿计数虚高，报存了 2 章实际只存 1 章）。
    故每轮先扫错误/校验 toast（命中即抛真实原因），再看是否出现保存确认。
    """
    save_btn = page.locator("button", has_text="存草稿")
    if await save_btn.count() == 0:
        raise RuntimeError("未找到存草稿按钮")
    await save_btn.first.click()
    deadline = time.monotonic() + _browser_timeout / 1000
    saved = False
    while time.monotonic() < deadline:
        toasts = await _visible_toast_texts(page)
        for t in toasts["messages"]:
            if _EDITOR_VALIDATION_RE.search(t) or _TOAST_ERROR_RE.search(t):
                raise RuntimeError(f"存草稿失败，页面提示: {t}")
        if await page.locator("text=已保存").count() > 0:
            saved = True
            break
        await page.wait_for_timeout(300)
    if not saved:
        logger.warning("未检测到保存确认，草稿可能未保存成功")
    await page.wait_for_timeout(500)


async def dismiss_edit_hint(page):
    """关闭编辑已发布章节时的提示弹窗: '请在发布时间前30分钟提交修改内容'。"""
    try:
        hint = page.locator("text=请在发布时间前30分钟提交修改内容")
        if await hint.count() > 0:
            btn = page.locator("button", has_text="我知道了")
            if await btn.count() > 0:
                await btn.first.click()
                await page.wait_for_timeout(800)
    except Exception:
        pass


async def clear_editor(page):
    """清空编辑器中的标题和正文内容（修改模式用）。

    清空靠键盘全选+删除，会被晚到的提示弹窗（如「请在发布时间前30分钟…」
    的"我知道了"）抢走焦点而静默失效——旧正文残留，fill_chapter 的 DOM
    粘贴不受弹窗影响，结果把"旧+新拼接稿"发布出去（2026-06-12 线上实证；
    此前该错误被弹窗挡"下一步"的超时重试掩盖，弹窗自动点掉后掩护消失）。
    故清空后必须校验字数归零：未归零则点掉弹窗重试，仍失败抛错交上层
    整章重试，绝不静默放行。
    """
    for _attempt in range(3):
        await page.evaluate("""() => {
            const nativeSetter = Object.getOwnPropertyDescriptor(
                HTMLInputElement.prototype, 'value'
            ).set;

            // 清空标题（章节号不动：已发布章节的号是现成的，修改模式不该改它）
            const titleInput = document.querySelector('input[placeholder="请输入标题"]');
            if (titleInput) {
                nativeSetter.call(titleInput, '');
                titleInput.dispatchEvent(new Event('input', { bubbles: true }));
                titleInput.dispatchEvent(new Event('change', { bubbles: true }));
            }

            // 选中 ProseMirror 编辑器全部内容
            const editor = document.querySelector('.ProseMirror');
            if (editor) {
                editor.focus();
            }
        }""")
        # 全选并删除正文
        await page.keyboard.press(f"{_MOD_KEY}+a")
        await page.wait_for_timeout(200)
        await page.keyboard.press("Delete")
        await page.wait_for_timeout(500)
        # 校验清空生效（字数指示器有刷新延迟，短轮询；正常路径首查即 0）
        wc = await _get_word_count(page)
        for _ in range(4):
            if wc == 0:
                break
            await page.wait_for_timeout(500)
            wc = await _get_word_count(page)
        if wc == 0:
            return
        # 未清掉：大概率是弹窗抢了键盘焦点——点掉已知的"我知道了"再试
        try:
            ack = page.locator("button", has_text="我知道了")
            if await ack.count() > 0 and await ack.first.is_visible():
                await ack.first.click()
                await page.wait_for_timeout(500)
        except Exception:
            pass
    raise RuntimeError("清空编辑器失败(疑似弹窗抢占焦点)，请重试")


# ---------------------------------------------------------------------------
# JS: 获取作品列表（CLI 和 GUI 共用）
# ---------------------------------------------------------------------------
BOOKS_JS = r"""() => {
    const results = [];
    const links = document.querySelectorAll('a[href*="chapter-manage/"]');
    for (const link of links) {
        const href = link.getAttribute('href') || '';
        const m = href.match(/chapter-manage\/(\d+)(?:&([^?]*))?/);
        if (!m) continue;
        const bookId = m[1];
        let name;
        if (m[2]) {
            try { name = decodeURIComponent(m[2]); }
            catch { name = m[2]; }
        } else {
            name = '';
        }
        let container = link;
        for (let i = 0; i < 12; i++) {
            if (!container.parentElement) break;
            container = container.parentElement;
            const ct = container.textContent || '';
            if (ct.length > 30 &&
                (ct.includes('万字') || /\d+\s*章/.test(ct))) break;
        }
        const text = container.textContent || '';
        const chapterMatch = text.match(/(\d+)\s*章/);
        const wordMatch = text.match(/([\d.]+)\s*万字/);
        const statusMatch = text.match(/(连载中|已完结)/);
        const signMatch = text.match(/(已签约|未签约)/);
        if (!name) {
            const linkText = link.textContent.trim();
            if (linkText) name = linkText;
            else name = '未命名作品';
        }
        results.push({
            bookId, name,
            chapters: chapterMatch ? chapterMatch[1] : '0',
            words: wordMatch ? wordMatch[1] + '万' : '0',
            status: (statusMatch ? statusMatch[1] : '') +
                    (signMatch ? ' · ' + signMatch[1] : ''),
        });
    }
    return results;
}"""


# JS: 作品列表页的「渲染完成」判据 + 失败取证。
#
# 2026-10-10 实测（domcontentloaded 之后按时间采样）：
#     0ms    body 全空（len=0），SPA 还没启动
#   700ms    侧栏文案出来了，骨架仍在转（1 个 spinner），一本作品都还没到
#  1500ms    列表落地，spinner 归零
# 所以「侧栏就绪 + 不再转圈」才是渲染完成；chapter-manage 链接是渲染完成的
# **结果**，不是它的信号——拿它当判据，见下面 wait_book_list_ready 的说明。
BOOK_PAGE_STATE_JS = r"""() => {
    const body = document.body.innerText || '';
    const ids = [...new Set([...document.querySelectorAll('a[href*="/main/writer/"]')]
        .map(a => (a.getAttribute('href') || '')
            .match(/\/main\/writer\/(\d{10,})/)?.[1])
        .filter(Boolean))];
    return {
        url: location.href,
        body_len: body.length,
        shell: /我的小说|作品管理/.test(body),
        spinning: document.querySelectorAll(
            '[class*="skeleton"], [class*="loading"], [class*="spin"], '
            + '[class*="placeholder"], [class*="Skeleton"]').length > 0,
        cards: document.querySelectorAll('a[href*="chapter-manage/"]').length,
        ids,
        short_story: /短故事/.test(body),
        empty_hint: (body.match(/还没有作品|暂无作品|去创建|新建作品|创建作品/g) || [])
            .slice(0, 3),
    };
}"""


async def wait_book_list_ready(page, *, timeout_s=15, poll_ms=500):
    """等作品列表页**渲染完成**，返回 (ready, state)。

    为什么不能拿 `a[href*="chapter-manage/"]` 当判据: 那样等于把
    「这个账号一本都没抓到」和「页面还没渲染完」混成同一件事。用户看到
    "系统繁忙/请稍后重试" 就会一直刷新，而真正的原因（书建在短故事分区 /
    新书还没有章节管理链接 / 平台改了页面结构）一个都不会被说出来。
    GitHub issue #4 就是这样被卡住的。

    ready=True 只说明"页面该长的样子长出来了"，不代表"页面上有书"——
    有没有书是拿到 state 之后的下一步判断。
    """
    state = {}
    deadline = time.monotonic() + timeout_s
    while True:
        state = await page.evaluate(BOOK_PAGE_STATE_JS)
        if state.get("shell") and not state.get("spinning"):
            return True, state
        if time.monotonic() >= deadline:
            return False, state
        await page.wait_for_timeout(poll_ms)


def describe_book_page(state, books=()):
    """把「页面实际长什么样」讲清楚，返回给人看的多行文本。

    主要用于空结果：这时没有现成结论，只能从页面上取证。只说页面上**能证实**
    的事，不猜原因——猜出来的原因会把人带偏（「可能是系统繁忙」这种话只会让人
    一直点刷新）。

    books 非空时返回一行正常状态：调用方不该在抓到书时调它，但真调了也不能
    反过来报「一条都没抓到」——那是一句彻头彻尾的假话，比没有诊断更坏。
    """
    state = state or {}
    cards = state.get("cards", 0)
    ids = state.get("ids") or []
    # 有书时只报正常状态。调用方不该在有书时调它，但真调了也不能反过来报
    # "一条都没抓到"——那是一句彻头彻尾的假话，比没有诊断更坏。
    if books:
        return ("作品列表页诊断：\n"
                f"  当前 URL: {state.get('url')}\n"
                f"  ✓ 页面已渲染完成，抓到 {len(books)} 本作品"
                f"（{cards} 条 chapter-manage 链接）")
    lines = ["作品列表页诊断：",
             f"  当前 URL: {state.get('url')}"]
    if not state.get("shell"):
        lines.append("  ✗ 侧栏都没渲染出来 —— 页面可能确实没加载完"
                     "（系统繁忙/网络慢/被风控拦下），可以稍后重试")
    elif state.get("spinning"):
        lines.append("  ✗ 侧栏已就绪但列表还在转圈 —— 平台返回慢，再等一会儿重试")
    else:
        lines.append("  ✓ 页面已渲染完成，但没有抓到任何作品")
    # 两个旁证要分开：cards 是**本工具自己的选择器**命中数，ids 是页面里
    # 另一套模式（/main/writer/<id>/）扫出来的。实测 3 本书的真实页面上
    # cards=3 而 ids 只有 1——所以 ids 弱、cards 强，判断时不能混为一谈。
    if cards:
        lines.append(f"  ⚠ 本工具的选择器命中了 {cards} 条 chapter-manage 链接，"
                     f"BOOKS_JS 却一条都没产出 —— 解析逻辑与页面结构已不匹配"
                     f"（平台改版）。请把这段诊断反馈到 issue")
    elif ids:
        lines.append(f"  ⚠ 页面上引用过 {len(ids)} 个作品 id（{ids[:3]}），"
                     f"却没有一条 chapter-manage 链接 —— 可能平台换了卡片结构，"
                     f"或这本书不在「我的小说」页。请把这段诊断反馈到 issue")
    if state.get("short_story"):
        lines.append("  · 页面里有「短故事」分区：若这本书建在短故事下，"
                     "它不会出现在「我的小说」页")
    hint = state.get("empty_hint") or []
    if hint:
        lines.append(f"  · 页面自带的空态文案: {'、'.join(hint)}")
    lines.append(f"  · 正文长度 {state.get('body_len', 0)}，"
                 f"chapter-manage 链接 {cards} 条")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 章节列表提取（修改模式用）— 单次 JS 调用完成全部翻页
# ---------------------------------------------------------------------------
_EXTRACT_ALL_JS = r"""async (opts) => {
    const WAIT_TIMEOUT = (opts && opts.waitTimeout) || 10000;
    const MAX_TIME = (opts && opts.maxTime) || 120000;

    // 等待表格出现
    const t0 = Date.now();
    while (!document.querySelector('tr td')) {
        if (Date.now() - t0 > WAIT_TIMEOUT) break;
        await new Promise(r => requestAnimationFrame(r));
    }

    const allChapters = [];
    const seenKeys = new Set();
    let totalPages = 0;
    let pageCount = 0;

    // 「发布/排期日期」那一列（修改排期要用；「检查缺口」据此判断已发布章
    // 是否还在 3 天可移动窗口内）。
    // 2026-10-31：这个 JS 过去还顺手算一个「最大时刻」当 lastPublish 返回，
    // 那是「队列排到」标签的唯一来源 —— 而「最大时刻」不是队尾、也不是末章，
    // 队列排期错乱时标签就报错了章号（实测：写着第5191章，平台实际有
    // 5196章）。队尾/末章统一由核心的 queue_state 按平台真状态算，
    // 这里不再算第二份。
    const dateRe = /(\d{4}[-\/]\d{2}[-\/]\d{2})\s+(\d{2}:\d{2})/;

    // 获取总页数
    for (const li of document.querySelectorAll('li.arco-pagination-item')) {
        const n = parseInt(li.textContent);
        if (!isNaN(n) && n > totalPages) totalPages = n;
    }

    const start = Date.now();

    for (let i = 0; i < 500 && Date.now() - start < MAX_TIME; i++) {
        let newCount = 0;
        for (const row of document.querySelectorAll('tr')) {
            const cells = row.querySelectorAll('td');
            if (cells.length < 2) continue;
            const title = cells[0].textContent.trim();
            if (!title) continue;

            // 编辑链接
            let editUrl = null;
            for (const a of row.querySelectorAll('a')) {
                const href = a.getAttribute('href') || '';
                if (/\/publish\//.test(href) || /chapter_id/.test(href)) {
                    editUrl = href; break;
                }
                const text = a.textContent.trim();
                if (text === '编辑' || text === '修改') {
                    editUrl = href; break;
                }
            }

            // 章节号。裸数字兜底带前视守卫，与本地侧 _extract_chapter_num
            // 对称——否则 "2024新春番外" 这类数字开头的特殊章节会被误编号，
            // 在按章节号筛选/匹配时被错误纳入（排期错位、内容写错章）
            let chapterNum = null;
            let m = title.match(/^第\s*(\d+)\s*[章回节话]/);
            if (m) chapterNum = parseInt(m[1], 10);
            else {
                m = title.match(/^(\d+)(?=$|[\s:：_\-.、章回节话])/);
                if (m) chapterNum = parseInt(m[1], 10);
            }

            const key = chapterNum + '|' + title;
            if (seenKeys.has(key)) continue;
            seenKeys.add(key);

            // 审核状态（待发布/已发布/审核中 等）
            let status = '';
            for (let ci = 1; ci < cells.length; ci++) {
                const ct = cells[ci].textContent.trim();
                // 「审核不通过」也要认：接口那条路认它（DISPLAY_STATUS_TEXT），
                // DOM 这条路不认的话，同一章在两条路上会得到不同的状态文案
                // ——修改模式报错时就会印出「未知状态」。
                if (/待发布|已发布|审核中|审核不通过|草稿|已拒绝/.test(ct)) {
                    status = ct; break;
                }
            }

            // 发布/排期日期（修改排期要用；「检查缺口」据此判断已发布章
            // 是否还在 3 天可移动窗口内）
            const dm = row.textContent.match(dateRe);
            const rowDate = dm ? dm[1].replace(/\//g, '-') : null;
            const rowTime = dm ? dm[2] : null;

            allChapters.push({ title, chapterNum, editUrl, status,
                               date: rowDate, time: rowTime,
                               rowIndex: allChapters.length });
            newCount++;
        }

        pageCount++;
        // 章节多的书要翻十几页，逐页回报进度，界面才不会看着像卡死。
        // 没暴露这个函数的调用方（CLI）自然跳过。
        if (typeof __fanqiePageProgress === 'function') {
            try { await __fanqiePageProgress(pageCount, totalPages,
                                             allChapters.length); } catch (e) {}
        }
        if (newCount === 0 && pageCount > 1) break;

        // 下一页
        let nextBtn = document.querySelector(
            'li.arco-pagination-item-next:not(.arco-pagination-item-disabled)');
        if (!nextBtn) {
            nextBtn = document.querySelector(
                "button[aria-label='next'], .next-page");
            if (nextBtn && (nextBtn.disabled
                || nextBtn.classList.contains('disabled'))) nextBtn = null;
        }
        if (!nextBtn) break;

        const firstTitle = document.querySelector('tr td')?.textContent?.trim() || '';
        nextBtn.click();

        // RAF 轮询等待表格变化（~60fps, 零 IPC 开销）
        await new Promise(resolve => {
            const deadline = Date.now() + 8000;
            (function check() {
                const c = document.querySelector('tr td')?.textContent?.trim() || '';
                if ((c && c !== firstTitle) || Date.now() > deadline) {
                    resolve(); return;
                }
                requestAnimationFrame(check);
            })();
        });
    }

    return { chapters: allChapters, totalPages, pageCount };
}"""


# ---------------------------------------------------------------------------
# JS: 检测章节管理页的卷列表
# ---------------------------------------------------------------------------
DETECT_VOLUMES_JS = r"""async () => {
    const selectEl = document.querySelector(
        '.chapter-select-left .serial-select.byte-select:not(.chapter-status-select)');
    if (!selectEl) return { hasVolumes: false, volumes: [], currentVolume: '' };

    const valueEl = selectEl.querySelector('.byte-select-view-value');
    const currentVolume = valueEl ? valueEl.textContent.trim() : '';

    // 展开下拉读取选项，然后关闭
    selectEl.click();
    await new Promise(r => setTimeout(r, 500));

    const volumes = [];
    for (const opt of document.querySelectorAll(
            '.byte-select-option.chapter-select-option')) {
        volumes.push({
            text: opt.textContent.trim(),
            isActive: opt.classList.contains('byte-select-option-selected'),
        });
    }

    // 关闭下拉
    selectEl.click();
    await new Promise(r => setTimeout(r, 300));

    return { hasVolumes: volumes.length > 1, volumes, currentVolume };
}"""


# ---------------------------------------------------------------------------
# JS: 选择指定卷（直接展开 → 点击目标 → 等待刷新）
# ---------------------------------------------------------------------------
SELECT_VOLUME_JS = r"""async (targetText) => {
    const selectEl = document.querySelector(
        '.chapter-select-left .serial-select.byte-select:not(.chapter-status-select)');
    if (!selectEl) return false;

    selectEl.click();
    await new Promise(r => setTimeout(r, 500));

    for (const opt of document.querySelectorAll(
            '.byte-select-option.chapter-select-option')) {
        if (opt.textContent.trim() === targetText) {
            opt.click();
            await new Promise(r => setTimeout(r, 800));
            return true;
        }
    }

    // 未找到目标卷，关闭下拉
    selectEl.click();
    await new Promise(r => setTimeout(r, 300));
    return false;
}"""


async def detect_volumes(page) -> dict:
    """检测章节管理页是否有多卷，返回 {hasVolumes, volumes, currentVolume}。"""
    try:
        return await page.evaluate(DETECT_VOLUMES_JS)
    except Exception as e:
        logger.debug(f"检测卷列表失败: {e}")
        return {"hasVolumes": False, "volumes": [], "currentVolume": ""}


async def select_volume(page, volume_text: str) -> bool:
    """在章节管理页选择指定卷，返回是否成功。选择后等待表格刷新。"""
    try:
        ok = await page.evaluate(SELECT_VOLUME_JS, volume_text)
        if ok:
            await page.wait_for_timeout(1000)
            logger.info(f"  已切换到: {volume_text}")
        else:
            logger.warning(f"  未找到卷: {volume_text}")
        return ok
    except Exception as e:
        logger.warning(f"选择卷失败: {e}")
        return False


async def _extract_via_api(page, book_id):
    """在已经打开的章节管理页上，用接口直接取当前卷的章节行。

    成功返回章节行列表；任何一处不对劲都返回 None，让调用方退回
    逐页点「下一页」的 DOM 抓取——慢 50 倍，但一定是页面上真正显示的那一卷。

    为什么要有那道"首行标题对得上"的校验: 签名 URL 是从 resource timing 里捞
    的，切卷后如果 SPA 的新请求还没发出，捞到的就是**上一卷**的签名。接口照样
    返回 code=0 的一整卷数据，没有任何报错——修改模式拿它去匹配章节号，就会把
    内容写进别的卷的同号章。宁可慢，不可错。
    """
    try:
        url = await page.evaluate(_SIGNED_CHAPTER_LIST_JS)
        if not url:
            return None
        res = await page.evaluate(_FETCH_ITEMS_JS, url)
        if res.get("error"):
            logger.debug(f"接口取章节列表失败，退回 DOM 翻页: {res['error']}")
            return None
        chapters = api_items_to_rows(res.get("items") or [], book_id)
        if chapters:
            first = await page.evaluate(
                "() => (document.querySelector('tr td')||{}).textContent || ''")
            if chapters[0]["title"] not in (first or ""):
                logger.debug("接口首行与页面首行对不上（签名可能是上一卷的），"
                             "退回 DOM 翻页")
                return None
        return chapters
    except Exception as e:
        logger.debug(f"接口取章节列表异常，退回 DOM 翻页: {e}")
        return None


async def extract_chapters_from_page(
    page, book_id: str = "", on_progress=None,
) -> list[dict]:
    """从章节管理页提取全部章节列表。

    on_progress(已翻页数, 总页数, 已抓章数): 可选。章节多的书要翻十几页、耗时十
    几秒，没有进度的话界面看着像卡死。CLI 不传，行为完全不变。

    2026-10-31：不再返回「最大时刻那一行」。那个数既不是队尾也不是末章，
    队列排期错乱时标签就报错了章号（实测：写着第5191章，平台实际有5196章）。
    队尾/末章统一由 queue_state 按平台真状态算 —— 只有一份判据。
    """
    rows = await _extract_via_api(page, book_id)
    if rows is not None:
        chapters = rows
        if on_progress is not None:
            try:
                on_progress(1, 1, len(chapters))
            except Exception:
                pass
        logger.info(f"  接口直取 {len(chapters)} 个章节")
        return chapters

    if on_progress is not None:
        try:
            await page.expose_function(
                "__fanqiePageProgress",
                lambda done, total, n: on_progress(done, total, n))
        except Exception:
            pass   # 同一个 page 上已暴露过（换卷时会复用），忽略即可
    result = await page.evaluate(
        _EXTRACT_ALL_JS,
        # maxTime = 8x: 自动翻页可能需要遍历多页，总时长需大于单页超时
        {"waitTimeout": _browser_timeout, "maxTime": _browser_timeout * 8},
    )
    chapters = result.get("chapters", [])
    total_pages = result.get("totalPages", 0)
    page_count = result.get("pageCount", 0)

    # DOM 这条路拿不到平台的位置字段（接口的 index），但表格默认按位置**倒序**
    # 排（实测：首页是 5196→5182），于是「总行数 - 行号」就是它的位置。
    # 前提是用户没在页面上改过排序；改过的话这个位置是错的 —— 接口那条路
    # （正常走的那条）不受影响，它带的是平台自己的 index。
    _total = len(chapters)
    for _i, _c in enumerate(chapters):
        _c.setdefault("pos", _total - _i)

    if total_pages:
        logger.info(f"  共 {page_count}/{total_pages} 页, {len(chapters)} 个章节")
    elif chapters:
        logger.info(f"  共 {page_count} 页, {len(chapters)} 个章节")

    return chapters


def match_chapters(
    local_parsed: list[tuple],
    platform_chapters: list[dict],
) -> tuple[list, list]:
    """
    按章节号匹配本地文件与平台章节。

    返回: (matched, unmatched_local)
      matched: [(local_idx, platform_ch, int_num, title, content), ...]
      unmatched_local: [(local_idx, chapter_num, title), ...]
    """
    # 平台章节按 chapterNum(int) 建字典
    platform_map: dict[int, dict] = {}
    dup_nums: list = []
    for ch in platform_chapters:
        num = ch.get("chapterNum")
        if num is None:
            continue
        if num in platform_map:
            # 多卷作品分卷重新编号时可能出现重复章节号，保留首个会导致改错章节
            dup_nums.append(num)
            continue
        platform_map[num] = ch
    if dup_nums:
        logger.warning(
            f"平台存在重复章节号 {sorted(set(dup_nums))}（可能是多卷分别编号）；"
            f"按章节号匹配时仅取首个，建议按卷分别操作以免改错章节。")

    matched = []
    unmatched = []
    used_nums: set[int] = set()
    dup_local: list[int] = []
    for i, (num, title, content) in enumerate(local_parsed):
        int_num = int(num) if num else None
        if int_num is not None and int_num in platform_map:
            if int_num in used_nums:
                # 本地重复章节号（多卷子文件夹各自从 1 编号 / 残留旧副本）：
                # 若都执行，会对同一平台章节先后写入两份内容、后写的静默
                # 覆盖前者——与平台侧重复处理对称，仅取首个，其余跳过
                dup_local.append(int_num)
                unmatched.append((i, num, title))
                continue
            used_nums.add(int_num)
            matched.append((i, platform_map[int_num], int_num, title, content))
        else:
            unmatched.append((i, num, title))
    if dup_local:
        logger.warning(
            f"本地存在重复章节号 {sorted(set(dup_local))}（多为分卷子文件夹"
            f"各自编号或残留旧副本）；按章节号匹配时仅取首个文件，其余跳过，"
            f"以免同一平台章节被后写的文件覆盖。")
    return matched, unmatched


async def click_next_step(page):
    """点击下一步按钮（进入发布流程）。"""
    # 精确定位「下一步」按钮（class 含 auto-editor-next），避开 React Tour 引导中的同名按钮
    # 点击限时 5s：唯一调用方是 _navigate_to_publish_settings 的轮询状态机，按钮被
    # 未知弹窗遮罩挡住时应快速失败回到轮询识别弹窗，而不是烧满 Playwright 默认 30s
    # （正常点击 <1s，5s 余量充足；超时后状态机下一轮会重试点击）。
    next_btn = page.locator("button.auto-editor-next")
    if await next_btn.count() > 0:
        await next_btn.click(timeout=5000)
    else:
        # 兜底：排除 React Tour 中的按钮
        next_btn = page.locator("button", has_text="下一步").locator(
            "visible=true"
        ).first
        await next_btn.click(timeout=5000)
    await page.wait_for_timeout(2000)


# ---------------------------------------------------------------------------
# 定时发布
# ---------------------------------------------------------------------------
def validate_times(raw: str) -> list[str]:
    """解析、校验、排序、去重时间字符串。

    输入: 逗号分隔的时间 (如 "20:00, 08:00, 12:00")
    输出: 合法的 HH:MM 列表, 已排序去重 (如 ["08:00", "12:00", "20:00"])
    不合法的条目静默丢弃。

    兼容: 全角标点 (，：；)、单位数小时 (8:00 -> 08:00)。
    """
    # 标准化分隔符: 全角逗号/分号 → 半角逗号
    raw = raw.replace("\uff0c", ",").replace("\uff1b", ",").replace(";", ",")
    result = []
    for t in raw.split(","):
        t = t.strip().replace("\uff1a", ":")  # 全角冒号 → 半角
        m = re.match(r"^(\d{1,2}):(\d{2})$", t)
        if not m:
            continue
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            result.append(f"{h:02d}:{mi:02d}")
    # 字符串排序对 HH:MM 格式等同时间排序; dict.fromkeys 保序去重
    return list(dict.fromkeys(sorted(result)))


def compute_schedule(
    file_count: int, start_date: str, pub_time: str, per_day: int
) -> list[tuple[str, str]]:
    """
    计算每章的定时发布日期和时间。

    pub_time 支持逗号分隔的多个时间（如 "08:00,12:00,20:00"），
    每天内的章节按顺序使用各时间点。

    规则:
      - 时间点数量 > per_day 时, 以时间点数量为准
      - 时间点不足时, 均匀分配到各时间点, 同一时间内每章 +1 分钟
      - 每个时间段上限为下一时间点前 1 分钟 (末尾为 23:59), 防止重叠
      - 保序保证: 同日内各章发布时刻严格递增（即「章节顺序 = 发布顺序」，
        且同日时刻唯一）。临近午夜挤在一起时把该串整体前移以放下而不打乱顺序
        （如 23:58×3 → 23:57/23:58/23:59），不跨日、不改每天章数

    返回: [(date_str, time_str), ...] 长度等于 file_count
    """
    per_day = max(1, per_day)
    base = datetime.strptime(start_date, "%Y-%m-%d")
    times = validate_times(pub_time)
    if not times:
        times = ["08:00"]
    # 时间点数量 > per_day 时，以时间点为准
    effective = max(per_day, len(times))
    # 时间点不足时，均匀分配到各时间点，每个时间点内 +1 分钟递增
    if len(times) < effective:
        n_times = len(times)
        cap_global = datetime.strptime("23:59", "%H:%M")
        parsed_times = [datetime.strptime(t, "%H:%M") for t in times]
        expanded = []
        for t_idx in range(n_times):
            count = effective // n_times + (1 if t_idx < effective % n_times else 0)
            base_t = parsed_times[t_idx]
            # 每个时间段的上限: 下一时间点前 1 分钟, 末尾为 23:59
            slot_cap = (parsed_times[t_idx + 1] - timedelta(minutes=1)
                        if t_idx + 1 < n_times else cap_global)
            for j in range(count):
                nxt = base_t + timedelta(minutes=j)
                if nxt > slot_cap:
                    nxt = slot_cap
                expanded.append(nxt.strftime("%H:%M"))
        times = expanded
    schedule = []
    for i in range(file_count):
        day_offset = i // effective
        d = base + timedelta(days=day_offset)
        slot = i % effective
        t = times[slot]
        schedule.append((d.strftime("%Y-%m-%d"), t))

    # 同日时刻必须唯一，且要保持「章节顺序 = 发布时刻顺序」（读者按序读）。
    # 时间点过近 / 临近午夜且每天章数过多时，槽位 +分钟 会被截顶为相同时刻。
    # 旧实现按冲突逐个向后顺延、排满再「向前回填」——回填会把靠后的章节塞进更早
    # 的分钟，导致同日章节乱序（如 23:58×3 → 第3章 23:57 反而早于第1、2章）。
    # 改为按天做「保序修复」（不跨日、不改每天章数，只前调临近午夜挤住的那一串）：
    #   正向：t_i = max(理想_i, t_{i-1}+1)  —— 严格递增（即唯一），且不早于理想
    #   末章越过 23:59 时再反向：t_i = min(t_i, t_{i+1}-1)，把尾部整体前移到放得下；
    #   早间/前面时间点的章节不受影响。严格递增 ⇒ 同日时刻天然唯一。
    DAY_LAST = 24 * 60 - 1   # 23:59

    def _to_min(t):
        return int(t[:2]) * 60 + int(t[3:])

    def _to_hhmm(m):
        return f"{m // 60:02d}:{m % 60:02d}"

    fixed = []
    adjusted = False
    saturated = False
    # schedule 中同日章节天然连续（day_offset = i // effective 单调不减），逐日分组
    i = 0
    n = len(schedule)
    while i < n:
        j = i
        d = schedule[i][0]
        while j < n and schedule[j][0] == d:
            j += 1
        ideals = [_to_min(t) for _, t in schedule[i:j]]
        mins = list(ideals)
        # 正向：严格递增、不早于理想
        for k in range(1, len(mins)):
            if mins[k] <= mins[k - 1]:
                mins[k] = mins[k - 1] + 1
        # 末章越界 → 反向把临近午夜的尾部整体前移
        if mins and mins[-1] > DAY_LAST:
            mins[-1] = DAY_LAST
            for k in range(len(mins) - 2, -1, -1):
                if mins[k] >= mins[k + 1]:
                    mins[k] = mins[k + 1] - 1
            if mins[0] < 0:
                # 当天章节多到一天 1440 分钟都排不下（per_day 极端，正常 UI 不可达）：
                # 夹回 [0,23:59] 后同日时刻不再保证唯一，告警；其余路径不受影响。
                saturated = True
                cur = 0
                for k in range(len(mins)):
                    m = min(max(ideals[k], cur), DAY_LAST)
                    mins[k] = m
                    cur = m + 1
        if mins != ideals:
            adjusted = True
        for m in mins:
            fixed.append((d, _to_hhmm(max(0, min(m, DAY_LAST)))))
        i = j

    if saturated:
        logger.warning(
            "排期：当天章节过多，一天 24 小时排不下唯一时刻，部分章节时刻可能重复，"
            "平台可能拒绝。建议减少每天章数或拉开发布时间点。")
    elif adjusted:
        logger.warning(
            "排期：个别时刻冲突/临近午夜，已自动微调以保证同日时刻唯一且顺序不乱。")
    return fixed


# ---------------------------------------------------------------------------
# 章节位置体检（CLI 工具 tools/remap 与 GUI「检查缺口」共用）
#
# 2026-08-20 实测: 番茄的目录顺序 = 章节 item 在卷内的位置（接口 chapter_list
# 的 index），既不是标题里的「第N章」（接口里根本没有章节号字段，编辑器那个框
# 只是拼进标题文本），也不是定时发布时间。新建章一律追加到全书末尾，网页端没有
# 任何插入/排序入口。已发布章的**位置**只能在手机 App 里「申请→审批→单章选中
# →移动位置」，且**只对发布 3 天内的章有效**，超期位置就永远动不了。
# ---------------------------------------------------------------------------
# DISPLAY_PUBLISHED 的章**内容是改得动的**——网页端的「编辑」按钮照常渲染，
# 可编辑与否平台只看一个 cant_modify_reason 字段（完结作品/审核中之类），跟
# display_status 无关。动不了的是**位置**，而位置一发布就永远改不了，只在
# 发布 3 天内能在手机 App 申请移动。所以「跳过已发布章」是 remap 的默认保守
# 策略（改线上内容代价大），不是平台限制——见 tools/remap --include-published。
DISPLAY_PUBLISHED = 1      # display_status: 已公开
DISPLAY_PENDING = 10       # display_status: 待发布，可改内容
# 下面三个是**实测反推**的，平台没有公开文档：
#   4 = 审核中     依据：它的 cant_modify_reason 原话「审核中暂不支持修改」
#   5 = 已发布章的修改审核中  依据同上（2026-10-30 实测：改已发布章后该章
#      变成 5，旧标题/正文仍在线上，审核通过前平台查重仍能看见旧内容）
#   7 = 审核不通过 依据：它后面紧跟着一大片 4，且它自己的编辑器能进、
#                      平台页面写着「审核不通过，请在右侧面板查看原因，
#                      修改后再提交」
DISPLAY_REVIEWING = 4
DISPLAY_REVIEWING_PUBLISHED = 5
DISPLAY_REVIEW_FAILED = 7
MOVE_WINDOW_H = 72         # App 里能申请移动的窗口（3 天）


def chapter_title_num(t):
    """平台章节标题里的章节号 —— 只是文本，不是平台的排序依据。

    判据与 _EXTRACT_ALL_JS 保持一致（两处都在解析同一批平台标题，不对称会让
    对账把「1 开端」这类裸数字标题当成"平台上没有第1章"而误报漏章）：
    先认「第N章/回/节/话」，再退到裸数字开头且后面是结尾/分隔符——后者的守卫
    是为了不把「2023年的夏天」误判成第 2023 章。
    """
    t = t or ""
    m = re.match(r"^第\s*(\d+)\s*[章回节话]", t)
    if m:
        return int(m.group(1))
    m = re.match(r"^(\d+)(?=$|[\s:：_\-.、章回节话])", t)
    return int(m.group(1)) if m else None


# 复用页面自己发出的已签名 chapter_list 请求，只换 page_index/page_count 翻页。
# 关键: 不能把"这一页没数据"一律当成翻完了。限流、鉴权失效、data=null 等异常
# 响应同样返回空 item_list，静默截断会让上层把"没抓到的章"当成"平台上没有"，
# 反过来制造大规模假漏章（对账要靠这份数据当真相，宁可报错也不能给半份）。
#
# 2026-08-27 在 1326 章的书上实测: 逐页串行(每页100条)要 15 次往返、7.8 秒，
# 是"获取目录"最大的一块。改成「一波并发取 WAVE 页、每页 PAGE_SIZE 条」后
# 一次往返 0.9 秒。两个常量只影响速度、不影响判据 —— 平台若把页大小压回 100
# （草稿接口实测 page_count>=50 就 code=-100），下面照样一波波翻到空页为止，
# 结果完全一致，只是多翻几波；整个大页请求被拒时自动退回 100 再来一遍。
_FETCH_ITEMS_JS = r"""async (u) => {
    const PAGE_SIZE = 500, WAVE = 4, MAX_PAGES = 60;
    // replace 匹配不上是静默 no-op：那样每一波都在取同一页（或服务端默认
    // 页大小），第 0 页短于预期就被当成"全书就这么多"。对账拿这份当真相，
    // 半份数据会把几百章报成"平台上没有"，用户照单补传就是几百章重复。
    if (!/page_index=\d+/.test(u) || !/page_count=\d+/.test(u)) {
        return {error: '签名 URL 里没有 page_index/page_count，无法翻页'};
    }
    const getPage = async (pg, size) => {
        const uu = u.replace(/page_index=\d+/, 'page_index=' + pg)
                    .replace(/page_count=\d+/, 'page_count=' + size);
        let r, j;
        try {
            r = await fetch(uu, {credentials: 'include'});
            j = await r.json();
        } catch (e) {
            return {error: '第' + pg + '页请求失败: ' + e};
        }
        if (!r.ok) return {error: '第' + pg + '页 HTTP ' + r.status};
        if (j && j.code !== undefined && j.code !== 0 && j.code !== '0') {
            return {error: '第' + pg + '页接口 code=' + j.code +
                           ' ' + (j.message || '')};
        }
        if (!j || !j.data) return {error: '第' + pg + '页响应无 data 字段'};
        // 2026-08-28 实测: 本卷总章数在 total_count（任何 page_index/page_count
        // 都返回它），j.data.total 恒为 null —— 早先只认 total 的写法等于这条
        // "少了就报错"的守卫从来没生效过。留着 total 兜底以防平台哪天换回去。
        const tc = typeof j.data.total_count === 'number' ? j.data.total_count
                 : (typeof j.data.total === 'number' ? j.data.total : null);
        return {list: j.data.item_list || [], total: tc};
    };
    const crawl = async (size) => {
        const out = [], seen = new Set();
        let total = null;
        for (let base = 0; base < MAX_PAGES; base += WAVE) {
            const pages = await Promise.all(Array.from(
                {length: WAVE}, (_, i) => getPage(base + i, size)));
            // 任何一页出错都得整体报错：静默丢一页 = 给半份数据。
            for (const pgres of pages) if (pgres.error) return {error: pgres.error};
            // 按 item_id 去重再累加（Promise.all 保序，页内顺序不乱）：既能拼出
            // 全量，也能发现"服务端没理会 page_index、每页都返回同一批"——那种
            // 情况下这一波 grew===0，下面就停了，不会空转到 MAX_PAGES。
            let grew = 0;
            for (const pgres of pages) {
                if (pgres.total !== null) total = pgres.total;
                for (const x of pgres.list) {
                    if (x.item_id !== undefined && seen.has(x.item_id)) continue;
                    if (x.item_id !== undefined) seen.add(x.item_id);
                    out.push({index: x.index, title: x.title,
                        display_status: x.display_status, timer_time: x.timer_time,
                        create_time: x.create_time, item_id: x.item_id,
                        cant_modify_reason: x.cant_modify_reason});
                    grew++;
                }
            }
            if (!grew) break;                 // 整波都是见过的 = 分页没生效
            // 只看这一波**最后一页**空不空。这里**不能**用"某页短于 PAGE_SIZE"
            // 提前收工：平台会把页大小压到请求值以下，那样第 0 页就"短"，整本书
            // 只取到半份。也不能"波里有空页就停"——中间一个空洞会截掉后面的章。
            // 多发一波（多是空页）是这里唯一划算的代价。
            if (!pages[pages.length - 1].list.length) break;
        }
        // 平台自己报的总章数就是判据: 少一条都不算数。这条守住了才谈得上"准"——
        // 翻页停在哪、有没有空洞、分页认不认 page_index 全都不必猜，对不上就炸。
        // 多出来不管（抓取途中刚发布了新章，不是数据丢失）。
        if (total !== null && out.length < total) {
            return {error: '章节列表只取到 ' + out.length + '/' + total +
                           ' 条（分页被平台截断？），拒绝返回半份数据'};
        }
        return {items: out};
    };
    const res = await crawl(PAGE_SIZE);
    if (!res.error) return res;
    // 大页被整体拒绝（平台改了页大小上限）时退回 100 —— 100 是平台一直认的值，
    // 慢一点也好过"对账整个不能用"。两种页大小都失败才把原始错误抛上去。
    const fallback = await crawl(100);
    return fallback.error ? res : fallback;
}"""


# ---------------------------------------------------------------------------
# 章节列表: 接口版（替代逐页点「下一页」的 DOM 抓取）
#
# 2026-08-27 在 1326 章的书上实测: DOM 翻页 47.2 秒（要点 67 次下一页、每次等
# 表格重渲染），同一批数据走 chapter_list 接口 1.0 秒。接口的每个 item 已经带
# 齐 DOM 那几列的原料，下面把它翻译成与 _EXTRACT_ALL_JS 完全相同的行结构，
# 调用方一个字都不用改。
# ---------------------------------------------------------------------------
# display_status -> DOM 那一列的中文。
# 4 / 7 这两个码的含义是实测反推的（平台没有公开文档），依据写在上面
# DISPLAY_REVIEWING / DISPLAY_REVIEW_FAILED 的注释里——只写一份，免得两处
# 说法漂移。
# 填进来主要是为了让人看得懂；能不能改另看 cant_modify_reason，外加「审核中」
# 一律不给编辑入口（见下面 editable 那一支）——只看 reason 会把正在审的章也放开。
_DISPLAY_STATUS_TEXT = {
    DISPLAY_PUBLISHED: "已发布",
    DISPLAY_PENDING: "待发布",
    DISPLAY_REVIEWING: "审核中",
    DISPLAY_REVIEW_FAILED: "审核不通过",
}

# 章节管理页「编辑」按钮的链接形状（2026-08-27 与 DOM 实测逐条比对一致）
_EDIT_URL_TPL = "/main/writer/{book_id}/publish/{item_id}/?enter_from=modifychapter"


def api_items_to_rows(items, book_id):
    """chapter_list 接口的 item -> _EXTRACT_ALL_JS 的行结构。

    返回 chapters: [{title, chapterNum, editUrl, status, date, time, rowIndex,
                     cant_modify_reason, display_status, timer_time, pos}]

    date/time 取哪个时间戳: **未公开**的章看 timer_time（排期时刻，改排期和
    算队尾都要用它），已发布章看 create_time（平台在发布时把它改写成实际发布
    时刻）。两者都是 unix 秒，按本机时区格式化 —— DOM 里那串也是浏览器按本机
    时区渲染的。

    2026-10-31 修：过去只有「待发布」用 timer_time，审核中(4)、审核不通过(7)
    的章被降级成 create_time —— 排期时刻直接丢了。而它们同样占着未来的发布
    坑位，队尾因此算短，新章会被排进已被占用的时刻（2026-10-10 实测：新章
    排在 2028-06-30 07:00~20:00，正好撞上第4783~4787章已占的坑位）。

    行里额外带 display_status / timer_time / pos: 下游算队尾要的是**平台真
    状态**，从格式化过的日期字符串反推会把这三个信息丢掉（DOM 兜底那条路
    没有 pos，见 extract_chapters_from_page 的说明）。

    2026-10-31 也去掉了「行里最大时刻那一行」这个返回值：那个数既不是队尾
    也不是末章，队列排期错乱时标签就报错了章号（实测：写着第5191章，平台
    实际有5196章）。队尾/末章统一由 queue_state 按平台真状态算。
    """
    rows = []
    for i, it in enumerate(items):
        title = it.get("title")
        if not isinstance(title, str):
            title = ""           # 平台给了非字符串的标题：别拿它去正则匹配
        ds = it.get("display_status")
        if not isinstance(ds, int) or isinstance(ds, bool):
            # bool 是 int 的子类：True 会被当成 1（已发布），于是拿到编辑
            # 入口。平台发来布尔值时当成「认不出的码」，一律不给编辑入口。
            ds = None            # 认不出的码（数组/对象/布尔）→ 走未知状态那一支
        reason = it.get("cant_modify_reason")
        if not isinstance(reason, str):
            reason = ""
        reason = reason.strip()
        status = _DISPLAY_STATUS_TEXT.get(ds)
        if status is None:
            # 没见过的 display_status：别猜成「已发布」——那会把它拉进各种
            # 名单；也不给编辑入口。我们只认得 1/4/7/10 四个码（都写进
            # _DISPLAY_STATUS_TEXT 了），其余的不知道平台会拿它做什么，
            # 一律按「别去动它」处理。凭「reason 为空」就当它能改，
            # 等于把工具的写权限开到一个没人验证过的状态码上——
            # 改内容要重过审，读者会收到更新，代价由用户承担。
            # 审核不通过（实测 status=7）不在这一支：它已经是个认得的码，
            # 走下面那条分支（reason 为空 → 可改），那正是解审核卡队列
            # 唯一能动的地方。
            status, editable = (reason or f"未知状态{ds}"), False
        else:
            # cant_modify_reason 非空时平台**根本不渲染「编辑」按钮**（2026-08-28
            # 在完结作品上实测: DOM 的 editUrl 是 None，理由是"完结作品不可修改"）。
            # 这里照办 —— 凭空拼一个编辑链接会让修改模式从"安全跳过"变成
            # "导航过去改一章平台明说不让改的章"。
            #
            # 「审核中」是唯一的例外：它在改前是个没人认得的码（不可编辑），
            # 现在成了认得的码，不能顺手跟着「reason 为空 → 可改」一起放开
            # ——那一章正在审，工具不该去改它（改内容要重过审，读者会收到更新）。
            # 放开「reason 为空 → 可改」的只有审核不通过（7）：它是解审核卡队列
            # 唯一能动的地方。
            editable = (not reason) and ds != DISPLAY_REVIEWING
        # 未公开的章一律用 timer_time（它占着的发布时刻）。已发布章用
        # create_time —— 那是它真正公开的时刻（平台在发布时改写该字段）。
        # 2026-10-31 修：过去只有「待发布」用 timer_time，审核中/审核不通过
        # 的章被降级成 create_time，排期时刻直接丢失，队尾因此算短。
        if ds in (DISPLAY_PUBLISHED, DISPLAY_REVIEWING_PUBLISHED):
            ts = it.get("create_time")
        else:
            ts = it.get("timer_time") or it.get("create_time")
        try:
            ts = int(ts or 0)
        except (TypeError, ValueError):
            ts = 0
        try:
            timer = int(it.get("timer_time") or 0)
        except (TypeError, ValueError):
            timer = 0
        if ts > 0:
            dt = datetime.fromtimestamp(ts)
            d, t = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
        else:
            d = t = None
        item_id = it.get("item_id")
        idx = it.get("index")
        rows.append({
            "title": title,
            "chapterNum": chapter_title_num(title),
            "editUrl": (_EDIT_URL_TPL.format(book_id=book_id, item_id=item_id)
                        if editable and item_id and book_id else None),
            "status": status,
            "date": d, "time": t,
            "rowIndex": i,
            # 平台真状态：算队尾、找末章都要用它们，别从格式化字符串反推。
            "display_status": ds,
            "timer_time": timer,
            # 卷内位置（接口的 index）。单卷书它就是全书位置；多卷书要靠
            # global_position 换算成全书位置（见 fetch_chapter_items）。
            "pos": idx if isinstance(idx, int) and not isinstance(idx, bool) else None,
            # 平台明说不能改的理由。带着它，修改模式才能说清「为什么改不了」
            # —— 只说「审核不通过的章可以改」，碰上带理由的那一种就是死路。
            "cant_modify_reason": reason,
        })
    return rows


# ---------------------------------------------------------------------------
# 发布队列状态（GUI 与命令行共用同一份判据）
#
# 2026-10-31 用户报「队列排到第5191章，实际有5196章」。查下来是两层问题叠在
# 一起，缺一层都修不掉：
#
# ① **口径错**：队列尾 ≠ 末章。
#    · 队列尾 = 未公开章里**最晚的排期时刻** —— 新章必须排在它后面。
#    · 末章   = **位置最后**的那一章 —— 读者最后看到的是它。
#    健康的书上两者重合；排期错乱的书上不重合（实测：末章第5196章排在
#    2028-06-30 20:00，而第5191章排在 2028-09-06 07:00）。过去只报一个，
#    报的还是「最大时刻」那一个 —— 于是标签写着第5191章，末章却是第5196章。
#    这两个数必须分开报，不能挑一个冒充另一个。
#
# ② **漏算**：队尾过去只统计 display_status=10（待发布）。审核中(4)、
#    审核不通过(7)的章**同样占着未来的发布坑位**，漏掉它们就会把新章排进
#    已被占用的时刻。2026-10-10 实测就是这么撞的：新章排在 2028-06-30
#    07:00~20:00，正好撞上第4783~4787章已占的坑位，而且整体排在第5191章
#    （2028-09-06）**前面** —— 位置顺序与发布时刻倒挂，读者看到的目录是乱的。
#    修法：**所有未公开且有排期时刻的章都算坑位**，不按状态码筛。
# ---------------------------------------------------------------------------

# 还没对外公开 = 还占着一个发布坑位。5（已发布章的修改审核中）章子本身早
# 就公开了，不占坑位。
_PUBLISHED_CODES = (DISPLAY_PUBLISHED, DISPLAY_REVIEWING_PUBLISHED)


def is_unpublished(display_status):
    """这一章还没公开吗（还占着一个发布坑位）。

    认不出的状态码一律当成「未公开」：宁可把队尾算长（排得更晚，浪费一点
    队列深度），也不能算短 —— 算短就是把新章塞进别人已占的坑位。
    """
    if display_status is None:
        return True
    return display_status not in _PUBLISHED_CODES


def item_position(it):
    """这一章在全书的位置（多卷书已换算过全书位置；单卷书就是 index）。

    位置是**读者看到的顺序**，跟标题里的「第N章」不是一回事 —— 这个项目
    存在的全部理由就是这两者会错开。
    """
    v = it.get("pos")
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    v = it.get("index")
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def chapter_slot_time(it):
    """这一章占着的发布时刻（unix 秒）；没占坑位返回 0。

    占坑 = 未公开 + 有排期时刻（timer_time）。
    """
    if not is_unpublished(it.get("display_status")):
        return 0
    try:
        tt = int(it.get("timer_time") or 0)
    except (TypeError, ValueError):
        return 0
    return tt if tt > 0 else 0


def queue_state(items):
    """平台的发布队列状态。

    返回:
      slots        所有占坑的章 [{pos, timer, title, display_status}]，按位置升序
      tail         队尾：最晚的那个发布时刻所占的章（{pos, timer, title, ...}）
      tail_dt      队尾时刻（datetime）
      last         末章：位置最后那一章（同 slots 的形状；位置未知时为 None）
      inverted     排期倒挂的章：位置更靠后，时刻却比前面某章更早
                   （读者会先看到它 → 目录顺序是乱的）
      clash        撞时刻：同一个发布时刻被两章以上占用 {timer: [pos, ...]}
      unpublished  占坑的章数

    位置未知（DOM 兜底那条路拿不到 index）时 last 为 None —— 宁可不说末章，
    也不把「列表里的最后一行」当成末章（接口那条路是**倒序**返回的）。
    """
    slots = []
    for it in items or []:
        tt = chapter_slot_time(it)
        if not tt:
            continue
        slots.append({"pos": item_position(it), "timer": tt,
                      "title": it.get("title") or "",
                      "display_status": it.get("display_status")})
    slots.sort(key=lambda s: s["pos"])
    tail = max(slots, key=lambda s: s["timer"]) if slots else None
    # 倒挂：位置更靠后的章，时刻比前面某章更早 → 读者会先看到它。
    # 记下「挡在它前面的是哪一章」（那一刻最晚的那章），报告才说得清是谁
    # 把它压到了后面 —— 只说「有 5 章倒挂」用户没法自己去改。
    inverted, run_max, run_at = [], 0, None
    for s in slots:
        if s["timer"] < run_max:
            inv = dict(s)
            inv["after_timer"] = run_max
            inv["after_pos"] = (run_at or {}).get("pos")
            inv["after_title"] = (run_at or {}).get("title")
            inverted.append(inv)
        else:
            run_max, run_at = s["timer"], s
    # 撞时刻：同一个发布时刻被两章以上占用（平台会自己挑一个先发，另一个
    # 就晚了 —— 或者干脆把两章同时放出去）。
    by_timer = {}
    for s in slots:
        by_timer.setdefault(s["timer"], []).append(s["pos"])
    clash = {t: ps for t, ps in by_timer.items() if len(ps) > 1}
    known_pos = all(s["pos"] for s in slots)
    return {
        "slots": slots,
        "tail": tail,
        "tail_dt": datetime.fromtimestamp(tail["timer"]) if tail else None,
        "last": slots[-1] if (slots and known_pos) else None,
        "inverted": inverted,
        "clash": clash,
        "unpublished": len(slots),
    }


def queue_tail_dt(items):
    """平台队列排到哪一刻（datetime，精确到分）。没有未公开章返回 None。

    口径：**所有未公开且有排期时刻的章**里最晚的那个 —— 不按状态码筛。
    2026-10-10 的续排出事正是因为这里只数「待发布」，把还在审核、已经占了
    未来坑位的章漏掉了，新章直接排进了别人占的时刻。
    """
    return queue_state(items)["tail_dt"]

def queue_tail_date(items, *, today=None):
    """平台队列排到哪一天了（返回 date）。没有未公开章就返回今天。"""
    dt = queue_tail_dt(items)
    return dt.date() if dt else (today or datetime.now().date())


# ---------------------------------------------------------------------------
# 排期顺序：发布顺序必须 = 位置顺序
#
# 2026-10-31 实测：全书 5196 章里，位置 5192~5196 被排在 2028-06-30，
# 而位置 5191 排在 2028-09-06 —— 读者会先看到第5196章、再看到第5191章。
# 根因是 2026-10-10 那次续排只统计「待发布」，把还在审核、同样占着坑位的
# 章漏掉了（见 queue_state 上面那段）。
#
# 判据只有一条：**发布时刻必须随位置递增，且不与别的章占用同一时刻**。
# 位置顺序 = 目录顺序 = 读者看到的顺序；发布时刻一旦倒过来，读者就会先看到
# 后面的章。位置本身没错（位置=章号全对），所以这一类错位「位置体检」看不出来。
# ---------------------------------------------------------------------------


def slot_timestamp(date_str, time_str):
    """'2028-06-30' + '07:00' -> unix 秒（本地时区，平台按本机时区渲染）。"""
    try:
        return int(datetime.strptime(
            f"{date_str} {time_str or '00:00'}", "%Y-%m-%d %H:%M").timestamp())
    except (ValueError, TypeError):
        return 0


def chapter_publish_ts(it):
    """这一章的「发布时刻」（unix 秒）：未公开的看排期，已发布的看实际公开时刻。"""
    try:
        if is_unpublished(it.get("display_status")):
            return int(it.get("timer_time") or 0)
        return int(it.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0


def _fmt_ts(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return str(ts)


def schedule_order_conflicts(items=(), *, changes=None, new_slots=None,
                             tail_dt=None):
    """排期之后「读者的阅读顺序 = 目录顺序」还成不成立。

    items      平台章节（pos / title / display_status / timer_time / create_time）
    changes    {位置: 新时刻(unix 秒)} —— 这次要改的已有章
    new_slots  [(日期, 时间)] —— 这次要新建的章（它们的位置在全书末尾）
    tail_dt    队列末尾时刻（items 为空时当锚点用）

    只报**与本次改动有关**的冲突：书上已有的错位不该在用户改别章时反复冒出来。

    返回冲突说明列表（空 = 安全）。
    """
    changes = changes or {}
    rows = []
    for it in items or []:
        pos = item_position(it)
        ts = changes.get(pos)
        if ts is None:
            ts = chapter_publish_ts(it)
        if ts:
            rows.append([pos, ts, it.get("title") or "", pos in changes])
    if tail_dt is not None and not rows:
        # 没有章节明细时只拿队尾当锚点（GUI 手填起始日期那条路就是这样）
        _ts = int(tail_dt.timestamp()) if hasattr(tail_dt, "timestamp") else int(tail_dt)
        if _ts:
            rows.append([0, _ts, "平台队列末尾", False])
    if new_slots:
        max_pos = max((r[0] for r in rows), default=0)
        for i, slot in enumerate(new_slots):
            d, t = (slot if isinstance(slot, (tuple, list)) else (slot, ""))
            ts = slot_timestamp(d, t)
            if ts:
                rows.append([max_pos + 1 + i, ts, f"新排的第{i + 1}章", True])
    if not rows:
        return []
    rows.sort(key=lambda r: r[0])
    n = len(rows)
    pre_max = [0] * (n + 1)      # 位置在它前面的章里最晚的时刻
    for i in range(n):
        pre_max[i + 1] = max(pre_max[i], rows[i][1])
    suf_min = [0] * (n + 1)      # 位置在它后面的章里最早的时刻
    for i in range(n - 1, -1, -1):
        suf_min[i] = min(suf_min[i + 1], rows[i][1])
    by_ts = {}
    for r in rows:
        by_ts.setdefault(r[1], []).append(r)
    out = []
    for i, r in enumerate(rows):
        if not r[3]:
            continue              # 只报与本次改动有关的
        pos, ts, title = r[0], r[1], r[2]
        lo, hi = pre_max[i], suf_min[i + 1]
        if lo and ts < lo:
            worst = max(rows[:i], key=lambda x: x[1])
            out.append(
                f"位置{pos}「{title[:20]}」排在 {_fmt_ts(ts)}，比它前面的"
                f"位置{worst[0]}（{_fmt_ts(worst[1])}）更早 —— 读者会先看到它")
        if hi and ts > hi:
            soonest = min(rows[i + 1:], key=lambda x: x[1])
            out.append(
                f"位置{pos}「{title[:20]}」排在 {_fmt_ts(ts)}，比它后面的"
                f"位置{soonest[0]}（{_fmt_ts(soonest[1])}）更晚 —— "
                "读者会先看到后面那章")
        same = [x for x in by_ts.get(ts, []) if x[0] != pos]
        if same:
            out.append(
                f"位置{pos}「{title[:20]}」的时刻 {_fmt_ts(ts)} 与位置"
                f"{'、'.join(str(x[0]) for x in same)} 撞了 —— "
                "平台只能挑一个先发")
    return out


# 「一键修复排期」没活可干时的那句话。GUI 面板与命令行 --fix-schedule 共用
# 这一份——同一句话在两个文件里各写一遍的话，改了措辞只记得改一边，
# 两个入口就开始说两套话（这仓库一贯的做法：同一份措辞只写一份）。
SCHEDULE_ORDER_CLEAN_LINE = ("排期顺序没问题：未公开段里没有「排在别人前面」的章，"
                             "也没有两个章占用同一时刻。")


def schedule_repair_plan(items, *, pub_time, per_day, now=None):
    """「一键修复排期」：把排到别人前面的那几章挪到队列末尾之后。

    返回 (方案, 说明行)：
      方案   [(位置, 标题, 新日期, 新时间)]，按位置升序
      说明行 给人看的几句（没有要修的章时为空列表）

    修法说明：光挪那几章不够 —— 它们后面的章也得跟着往后挪，否则修完还是
    乱的（挪走一章，它后面的章就变成「排在它前面」了）。所以要挪的是
    **从第一个错排的位置开始、到末尾的整段**。
    """
    st = queue_state(items)
    inverted = st["inverted"]
    clash = st["clash"]
    tail_dt = st["tail_dt"]
    if not tail_dt or not (inverted or clash):
        return [], []
    # 该从哪一章开始挪：
    #   · 倒挂的章 = 排在太早的那一章（挪它）；
    #   · 撞时刻的一对 = 挪**靠后**的那一章（挪靠前的要连带挪一大段）。
    cut = None
    for r in inverted:
        cut = r["pos"] if cut is None else min(cut, r["pos"])
    for _ts, ps in clash.items():
        p = max(ps)
        cut = p if cut is None else min(cut, p)
    moving = [it for it in (items or [])
              if is_unpublished(it.get("display_status"))
              and item_position(it) >= cut]
    moving.sort(key=item_position)
    if not moving:
        return [], []
    mod = _load_tool_module("keep_ahead")
    # 多排一些，把已被占用的时刻让开（撞时刻是最容易犯的错）
    slots = mod.schedule_after(tail_dt, len(moving) + 30, pub_time, per_day,
                                now=now)
    used = {chapter_publish_ts(it) for it in (items or [])}
    used.discard(0)
    free = [s for s in slots if slot_timestamp(*s) not in used]
    slots = free[:len(moving)]
    if len(slots) < len(moving):
        return [], []
    plan = []
    for it, (d, t) in zip(moving, slots):
        plan.append((item_position(it), it.get("title") or "", d, t))
    lines = [
        f"把位置 {cut}~{plan[-1][0]} 的 {len(plan)} 章挪到队尾之后：",
        f"   队尾 {tail_dt.strftime('%Y-%m-%d %H:%M')} → "
        f"新排期 {plan[0][2]} {plan[0][3]} ~ {plan[-1][2]} {plan[-1][3]}",
    ]
    for pos, title, d, t in plan[:8]:
        lines.append(f"   位置{pos}「{title[:20]}」→ {d} {t}")
    if len(plan) > 8:
        lines.append(f"   … 共 {len(plan)} 章")
    return plan, lines


def queue_summary(state):
    """queue_state → 界面/日志用的摘要（两处入口拿同一份，别各写各的）。

    date / time      队尾时刻（最新被占用的发布时刻）—— 起始日期按它推
    chapter          末章（位置最后那章）的标题
    last_date/time   末章自己的排期时刻
    tail_chapter     队尾时刻所占的那一章
    inverted/clash   排期错位计数（倒挂章数 / 被两章以上占用的时刻数）

    「队尾时刻」和「末章」是两个数：健康的书上它们重合，排期错乱的书上不
    重合（实测：末章第5196章排在 2028-06-30，第5191章却排在 2028-09-06）。
    过去只报后者（还是「最大时刻」那个），于是标签写着第5191章而平台实际
    有5196章 —— 用户看到的就是对不上。
    """
    tail = state.get("tail") or {}
    last = state.get("last") or {}
    out = {"date": None, "time": None, "chapter": "",
           "last_date": None, "last_time": None, "tail_chapter": "",
           "inverted": 0, "clash": 0, "last_inverted": False}
    if tail.get("timer"):
        dt = datetime.fromtimestamp(tail["timer"])
        out["date"] = dt.strftime("%Y-%m-%d")
        out["time"] = dt.strftime("%H:%M")
        out["tail_chapter"] = tail.get("title") or ""
    if last.get("timer"):
        dt = datetime.fromtimestamp(last["timer"])
        out["last_date"] = dt.strftime("%Y-%m-%d")
        out["last_time"] = dt.strftime("%H:%M")
        out["chapter"] = last.get("title") or ""
    if not out["chapter"]:
        # 位置未知（拿不到平台的 index）时没有末章可报，退回队尾那一章，
        # 总比空着强。
        out["chapter"] = out["tail_chapter"]
    inv = state.get("inverted") or []
    out["inverted"] = len(inv)
    out["clash"] = len(state.get("clash") or {})
    # 末章自己是不是那个「排在更早」的章（多数情况是：错位都发生在队尾）
    out["last_inverted"] = bool(
        last.get("pos") and any(r.get("pos") == last.get("pos") for r in inv))
    return out


# 行 → items 的唯一转换（GUI 的「自动接续」和「队列排到」都要用平台的
# **真状态**算队尾；各写一份转换，两份判据早晚会漂，漂了就出现「标签说
# 排到 5191、续排却按 5196 走」这种对不上的场面）。
_STATUS_TEXT_TO_CODE = {
    "待发布": DISPLAY_PENDING,
    "审核中": DISPLAY_REVIEWING,
    "审核不通过": DISPLAY_REVIEW_FAILED,
    "已发布": DISPLAY_PUBLISHED,
}


def rows_to_items(rows):
    """章节表行 -> items（pos / title / display_status / timer_time）。

    行里有的字段直接用（接口那条路带 display_status/timer_time/pos）；没有的
    才从中文状态和「发布时间」反推（DOM 兜底那条路）。反推只对**未公开**的
    章做：已发布章那一列是它真正公开的时刻，不是排期。
    """
    out = []
    for i, c in enumerate(rows or []):
        status = (c.get("status") or "").strip()
        ds = c.get("display_status")
        if not isinstance(ds, int) or isinstance(ds, bool):
            ds = _STATUS_TEXT_TO_CODE.get(status)
        try:
            tt = int(c.get("timer_time") or 0)
        except (TypeError, ValueError):
            tt = 0
        if not tt and status != "已发布":
            d, t = c.get("date"), c.get("time")
            if d:
                try:
                    tt = int(datetime.strptime(
                        f"{d} {t or '00:00'}", "%Y-%m-%d %H:%M").timestamp())
                except ValueError:
                    tt = 0
        pos = c.get("pos")
        if not isinstance(pos, int) or isinstance(pos, bool):
            pos = None
        out.append({"index": pos if pos is not None else i + 1,
                    "pos": pos,
                    "title": c.get("title", ""),
                    "display_status": ds,
                    "timer_time": tt})
    return out


# 页面自己发过的已签名 chapter_list URL —— 从 resource timing 里捞，不必额外
# 挂 request 监听器（调用方拿到的往往已经是导航完成后的页面，监听器挂晚了）。
# 取最新一条: 用户切卷后 SPA 会带新的 volume_id 再请求一次，旧的那条是别的卷。
# ponytail: resource timing 缓冲区默认 250 条，实测这页载入 88 条、之后每分钟
# 才涨 3 条（埋点轮询），撑满要半小时以上；真撑满了也只是捞不到最新那条，被
# _extract_via_api 的首行校验挡下退回 DOM——慢，但不会错。真遇上再在
# create_context 里 add_init_script 调大缓冲区。
_SIGNED_CHAPTER_LIST_JS = r"""() => {
    let best = null, bestT = -1;
    for (const e of performance.getEntriesByType('resource')) {
        if (e.name.indexOf('chapter/chapter_list') < 0) continue;
        if (e.startTime > bestT) { bestT = e.startTime; best = e.name; }
    }
    return best;
}"""


VOLUME_INDEX_STRIDE = 10000    # index = 卷序号(0起) * 10000 + 卷内位置


def global_position(index, offsets):
    """把 chapter_list 的 index 换算成「全书第几个位置」。

    2026-08-20 在真多卷作品（3 卷 100+150+115=365 章）上实测:
      卷1 index 1~100、卷2 index 10001~10150、卷3 index 20001~20115
    即 index = 卷序号(0 起) * 10000 + 卷内位置。全书位置 = 前面各卷章数之和
    + 卷内位置，365 章逐条比对「全局位置 == 标题第N章」零偏差。

    offsets: {卷序号: 前面各卷 item_count 之和}。单卷书 offsets={0:0}，
    此时返回值就等于 index，与单卷逻辑完全一致（所以调用方不必分叉）。
    """
    vol = index // VOLUME_INDEX_STRIDE
    return offsets.get(vol, 0) + index % VOLUME_INDEX_STRIDE


async def fetch_volume_list(page, signed_volume_url):
    """按 index 升序返回 [{volume_id, volume_name, item_count, index}]。"""
    data = await page.evaluate(
        "async (u) => (await (await fetch(u, {credentials:'include'})).json())",
        signed_volume_url)
    vols = ((data or {}).get("data") or {}).get("volume_list") or []
    return sorted(vols, key=lambda v: v.get("index", 0))


async def fetch_chapter_items(page, book_id):
    """抓平台章节的真实状态（全书、跨卷），返回 (items, signed_url, volumes)。

    章节列表接口带 volume_id，一次只返回一卷。这里遍历每一卷（把签名 URL 里
    的 volume_id 换掉，实测接口认），拼成全书视图——漏章对账必须看全书，
    只看当前卷会把别卷的章全判成"平台上没有"。

    每个 item 额外带:
      pos         全书第几个位置（跨卷连续，见 global_position）
      volume_id / volume_name
    单卷作品 pos == index，与单卷逻辑完全一致。

    signed_url 供调用方继续按页回读做对账；volumes 是卷列表（长度即卷数）。

    防错位铁律（错了会让 remap 把章改写成不相干正文，必须炸而不是猜）:
      · 每卷抓回的 item 必须满足 index//10000 == 卷序号——这同时抓住
        「volume_id 替换没生效、其实每次都在抓当前卷」和「平台改了编号规则」；
      · 抓到带卷偏移的 index 却没有卷列表 → 多卷书按单卷算，pos 全错，直接报错。
    """
    seen_ch, seen_vol = [], []

    def _grab(r):
        if "chapter/chapter_list" in r.url:
            seen_ch.append(r.url)
        elif "volume/volume_list" in r.url:
            seen_vol.append(r.url)

    # 用完必须摘掉：本函数在长任务里会被反复调用（每次对账都可能重取签名），
    # 监听器只加不减会一路累积到页面销毁。
    page.on("request", _grab)
    try:
        if not await goto_with_login_retry(
                page, CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)):
            raise RuntimeError("打不开章节管理页（登录失效或导航未到达），具体原因见上一条日志")
        for _ in range(40):
            if seen_ch:
                break
            await page.wait_for_timeout(250)
        if not seen_ch:
            raise RuntimeError("没抓到 chapter_list 请求，页面结构可能已变")
        # volume_list 通常先于 chapter_list 发出，但别赌时序——再宽限几秒。
        # 多卷书漏了卷列表不是"降级"，是 pos 全错（见铁律②），所以必须等。
        for _ in range(6):
            if seen_vol:
                break
            await page.wait_for_timeout(500)
        ch_url = seen_ch[-1]

        vols = []
        if seen_vol:
            try:
                vols = await fetch_volume_list(page, seen_vol[-1])
            except Exception as e:
                logger.debug(f"取分卷列表失败，按单卷处理: {e}")

        # 逐卷抓；偏移量按卷序累加，得到跨卷连续的全书位置
        items, acc = [], 0
        targets = vols or [None]
        for ordinal, v in enumerate(targets):
            # 2026-12-20 实测确认：番茄后台删过分卷后，volume_list 的 index 会跳号
            # （例如 1, 3, 4），章节 index 仍按 (v["index"] - 1) * 10000 + 卷内位置 编码
            # （对应 0, 20001..20116, 30001），而不是紧密枚举下标 ordinal (0, 1, 2)。
            vol_slot = (
                int(v["index"]) - 1
                if (v is not None and isinstance(v.get("index"), int) and v["index"] >= 1)
                else ordinal
            )
            # volume_id=\d* 兼容空参数值（\d+ 匹配不上会静默抓成当前卷）
            url = ch_url if v is None else re.sub(
                r"volume_id=\d*", f"volume_id={v['volume_id']}", ch_url, count=1)
            res = await page.evaluate(_FETCH_ITEMS_JS, url)
            if res.get("error"):
                raise RuntimeError(f"抓取章节列表失败: {res['error']}")
            got = res.get("items") or []
            bad = [it["index"] for it in got
                   if it["index"] // VOLUME_INDEX_STRIDE != vol_slot]
            if bad:
                raise RuntimeError(
                    f"卷{ordinal + 1} 抓回的 index 不符（如 {bad[:3]}，期望槽位 {vol_slot}），"
                    f"疑似 volume_id 替换未生效或平台编号规则已变——中止以防错位")
            if v is not None and got and len(got) != (v.get("item_count") or len(got)):
                logger.warning(f"  卷「{v.get('volume_name')}」抓到 {len(got)} 章，"
                               f"与卷信息声明的 {v.get('item_count')} 不一致")
            for it in got:
                # 走 global_position 而不是内联公式: demo 里的多卷断言测的就是它，
                # 内联一份等于断言盖不住生产路径（卷偏移算错=全书错位，代价极大）
                it["pos"] = global_position(it["index"], {vol_slot: acc})
                if v is not None:
                    it["volume_id"] = v.get("volume_id")
                    it["volume_name"] = v.get("volume_name")
            items.extend(got)
            acc += len(got)
        if not vols and any(it["index"] >= VOLUME_INDEX_STRIDE for it in items):
            raise RuntimeError(
                "抓到带卷偏移的 index 但没取到卷列表——多卷作品按单卷算会全错，"
                "请重试（多为 volume_list 请求未捕获）")
        # 顺手检一次审核卡队列：这份数据刚抓到，检测是纯 CPU 的（实测
        # 5196 章 0.7 毫秒）。命中就警告 —— 这类故障不会自己好，而用户正要
        # 往队列里加章时正是最该知道的时刻。
        # 结论只在这里用一次（日志），不往外存：以前存进模块级全局变量，
        # 界面上那个 ⚠ 徽标再去读它，于是「上次查出来的结论」永远撤不掉，
        # 改成「这次查出来的结论」就没法做（要分清"这次没查"和"这次查了
        # 但没有"，靠全局变量分不出来）。真要用，调用方自己拿 items 调
        # find_review_block —— 判据只有这一份。
        _blk = find_review_block(items)
        if _blk:
            logger.warning(
                review_block_headline(_blk)
                + f"。被卡的是「{_blk['title'][:24]}」——平台按位置顺序审，"
                  f"它不会自己过审，得先改这一章重新提交。")
        return items, ch_url, vols
    finally:
        try:
            page.remove_listener("request", _grab)
        except Exception:
            pass


def volume_count(volumes):
    """卷数（拿不到就当 1 卷）。兼容 detect_volumes 结果与 fetch 返回的卷列表。"""
    try:
        if isinstance(volumes, dict):
            return max(1, len(volumes.get("volumes") or []))
        return max(1, len(volumes or []))
    except Exception:
        return 1


# 卡队列的最小规模：一章审核中不算异常，十章以上才说明是"被前面某章卡住"
# 而不是恰好同时有十章在审。
_REVIEW_BLOCK_MIN = 10


def find_review_block(items):
    """找出被拒、导致后面整批卡在审核中的那一章。

    返回 None，或 {"index","title","status","blocked","blocked_to"}：
      index      被拒章的位置（全书位置）
      title      它的标题
      status     它的 display_status（没官方文档，只作为排查线索给出）
      blocked    被它卡住的后续章数
      blocked_to 一直卡到的那个位置（没记到就是 None）

    判据：某一章 display_status 既不是已发布也不是待发布，且 cant_modify_reason
    里没有「审核中」，而**紧接其后**连续 N 章 reason 含「审核中」
    （N >= _REVIEW_BLOCK_MIN）。实测（2026-10-10）：位置 4783 状态 7，
    4784~5196 共 413 章状态 4，一路卡到全书末尾。

    检测本身是纯诊断：它挂了（平台少给一个字段之类）不该让调用方的整份
    报告报废——所以这里自己兜住，失败就当「没查出来」。两个调用点原来各
    写了一份一样的 try/except，现在只有这一份。
    """
    try:
        return _find_review_block(items)
    except Exception as _e:
        # 用 warning 而不是 debug：日志级别是 INFO，debug 根本不落盘——
        # 检测失败会被彻底静默掉（一次真卡队列就这么被漏掉了，而用户看到的
        # 是「没有卡队列」）。
        logger.warning(f"审核卡队列检测失败（本次当成没有）: {_e}")
        return None


def review_block_headline(blk):
    """「审核卡住了」那句的头一行 —— GUI 面板、命令行日志、remap 输出共用。

    这是整个工具里最要紧的一条警报（不处理就一直卡着）。三处各写一遍的话，
    改了措辞只记得改一边，两个入口就会开始报不同的章数/后果 —— 而这条
    恰恰是「748 章那次漏 151 章」那一类静默故障的告警。
    """
    to = (f"（一直排到位置 {blk['blocked_to']}）"
          if blk.get("blocked_to") else "")
    return (f"⚠ 审核卡住了：位置 {blk['index']} 这一章没过审核，"
            f"后面 {blk['blocked']} 章全卡在审核中{to}")


def review_block_where(blk):
    """被卡住的是哪一章（位置 + 标题）——同上，共用一份。"""
    return f"   被卡的那章：位置 {blk['index']}「{blk['title'][:24]}」"


def review_block_never_passes(blk):
    """「它不会自己过审」那句 —— GUI 面板与 remap 输出共用。

    卡队列警报里最要紧的一句（放一放不会自己好）。两边各写一遍的话，改了
    只记得改一边，两个入口就会一个说「不会自己过审」另一个不说。
    """
    return (f"   ⚠ 它不会自己过审：平台按位置顺序审，这一章不解决，"
            f"后面这 {blk['blocked']} 章就一直卡着不发布")


def order_break_line(brk):
    """「顺序断在位置 N…」那句（不含缩进，各入口自己加）—— GUI 与 remap 共用。"""
    return (f"顺序断在位置 {brk['at']}：从那儿往后 "
            f"{brk['affected']} 章的顺序被隔断"
            f"（它们自己的位置大多是对的，重排会自动跳过）")


def batch_summary_line(success, failed, skipped=None):
    """「修改完成! 成功: N 失败: M」这行 —— GUI 与命令行共用同一份。

    这是改写内容批末的账，是用户判断「这批到底成没成」的唯一一行。图形界面
    （_on_upload_edit）和命令行（cmd_edit）做的是同一件事，各写一遍的话，
    改了只记得改一边，两个入口就会给出不一样的账。
    """
    skip_str = f"  跳过: {skipped}" if skipped else ""
    return f"  修改完成! 成功: {success}  失败: {failed}{skip_str}"


def schedule_order_warning(inverted, clash):
    """「平台未公开段排期有错」那条告警 —— GUI 与命令行共用同一份。

    「修改排期」是这套工具对这件事的统称（界面里的「修改排期」模式、
    命令行的 reschedule --fix-schedule、README 里的同名小节），所以这句
    两个入口都能用，不必各写一份。
    """
    return (f"⚠ 平台未公开段排期有错：{inverted} 章排在比它前面那章更早的时刻、"
            f"{clash} 个时刻被两章以上占用 —— 新章会排在队尾之后，"
            "但已有的错位要自己用「修改排期」改回来")


def mid_gap_headline(gaps):
    """「平台中段还缺 N 章」的头一段 —— 共用一份。

    中段缺口是「发上去也补不回原位」那一类，最要紧的就是缺了几章、是哪
    几章：几个入口各写一遍的话，改了只记得改一边就会报出不同的章数。
    「怎么修」各入口不同（命令行说 remap 子命令，工具里说脚本路径），
    由调用方自己接在这句后面。
    """
    return (f"⚠ 平台中段还缺 {len(gaps)} 章（如 第"
            + "、第".join(str(n) for n in gaps[:5])
            + "章…）——这些不能靠发布补回原位")


def _find_review_block(items):
    # x.get("pos", x["index"]) 里的默认值是**先算出来**的：x 没有 "index"
    # 时就算有 "pos" 也会 KeyError（平台少给字段就抛）。用 .get() 逐个拿。
    def _pos_of(x):
        v = x.get("pos")
        return v if isinstance(v, int) else (x.get("index") or 0)

    def _title_of(x):
        # 标题也可能是 None 或数字：下面要切片（[:24]），非字符串会 TypeError，
        # 而这会让整次抓取失败（上传/体检/remap 全断）。
        t = x.get("title")
        return t if isinstance(t, str) else ""

    rows = sorted(items, key=_pos_of)
    for i, it in enumerate(rows):
        st = it.get("display_status")
        if st in (DISPLAY_PUBLISHED, DISPLAY_PENDING):
            continue
        reason = (it.get("cant_modify_reason") or "").strip()
        if "审核中" in reason:
            continue                      # 它自己在审，不是被拒的那章
        n, last = 0, None
        # 按下标往后走，不要 rows[i+1:]：切片每次都要复制一遍剩下的列表，
        # 5291 章全被判成异常时就是 5291 次复制（实测 28.5ms）。下标遍历
        # 语义完全一样，一次复制都没有。
        for j in range(i + 1, len(rows)):
            nx = rows[j]
            if "审核中" in (nx.get("cant_modify_reason") or ""):
                n += 1
                last = _pos_of(nx)
                continue
            break                         # 连续段结束
        if n >= _REVIEW_BLOCK_MIN:
            return {"index": _pos_of(it), "title": _title_of(it),
                    "status": st, "blocked": n, "blocked_to": last}
    return None


def reader_view_around(items, pos, span=2):
    """位置 pos 前后各 span 个位置，读者在目录里实际看到的章号。

    报告「读者看到什么」比报告「哪些 item 错位」有用得多——前者才是作者在意的
    后果（读到第694章之后突然接第480章），后者只是内部状态。倒挂章往往只有
    几章，但底下被顶偏的可能是几百章，光看倒挂数完全看不出工作量。

    GUI 的体检报告和 CLI 的重排收尾都用这一份（2026-10-31 移到共享核心）。
    """
    by_pos = {}
    for x in items:
        p = x.get("pos")
        if not isinstance(p, int):
            p = x.get("index") or 0
        by_pos[p] = x
    out = []
    for p in range(pos - span, pos + span + 1):
        it = by_pos.get(p)
        n = chapter_title_num(it["title"]) if it is not None else None
        out.append(f"第{n}章" if n is not None else "（无章号）")
    return out


# 体检报告里「位置与章号这一维没查出问题」时的结论行。GUI 面板、GUI 弹窗、
# 命令行体检三处共用这一份措辞——三处各写一遍的话，早晚会有一处没跟上。
# 为什么值得单独提一句：报告原来恒定输出三段零值（「A …：0 个」「B …：0 章」
# 「C 已公开段：正常」），像一张填了零的表，用户得自己判断「0 是不是好消息」
# （2026-10-31 用户反馈）。空段不该占位置——没有错位就只说结论。
AUDIT_CLEAN_LINE = "✓ 没查出问题：位置与章号全部对得上，不需要修。"

# 体检报告里「这一段没有错位」的三句。GUI 面板与命令行共用同一份——
# 同一句话在两个入口各写一遍的话，改了只记得改一边，两个入口就开始说不同的话。
AUDIT_SEG_CLEAN = {
    "A": "A 未公开段：位置与章号都对得上",
    "B": "B 已公开段：没有还能在 3 天内靠 App 移动的错位章",
    "C": "C 已公开段：位置与章号都对得上",
}


def audit_position_counts(rep):
    """位置与章号这一维，三段各有多少章错位。

    返回 (未公开段 A, 已公开·3 天内 B, 已公开·超 3 天 C)。GUI 与 CLI 共用：
    两边各数一遍的话，迟早会数出不一样的数（那就是「面板说 32 章、真改时
    改了 33 章」）。
    """
    return (len(rep.get("pending_bad") or []),
            len(rep.get("in_window") or []),
            len(rep.get("misplaced_pub") or []))


def audit_chapter_positions(items, *, now_ts=None, window_h=MOVE_WINDOW_H):
    """缺口体检: 按「谁能修」把问题分三段。

    A pending_bad 未公开段位置与章号不符 → 可用 tools/remap 自动改写内容。
    B in_window  已公开、位置与章号对不上、发布在 window_h 内、且确实被挤到
                 了更大的章号后面 → 只能手机 App 申请+审批+逐章移动，很贵，
                 必须在窗口内知道。
    blocked      某一章审核被拒、后面整批卡在审核中（平台侧结论，工具改不了，
                 但不告诉用户就会一直卡下去，见 find_review_block）
    C expired    已公开、位置与章号对不上、且超窗口 → App 移动窗口已经关掉了。
                 **但不是无解**：内容改写得动（tools/remap --include-published），
                 把位置 i 改回装第 i 章即可 —— 只是内容层面的修正，位置本身
                 永远动不了。所以 --include-published 跑完后 C 段会清空。

    misplaced_pub 已发布段里「位置 ≠ 章号」、且这一章改得动的那一批
                 （display_status=1；或 7=审核不通过且平台没给「不可修改」
                 的理由）。它就是 --include-published 会改写的范围——
                 compute_remap 的判据一样：位置≠章号才改。
    order_break  读者顺序的断点：第一个「排在更大章号后面」的已发布章的位置，
                 以及从那儿往后有多少章被它隔断。只用来解释，不用来计数。

    为什么「位置对不上」和「读者看到顺序倒了」必须分开（2026-10-31 实测）：
    原来这里只按「章号 < 前面出现过的最大章号」判倒挂。可只要**一章**冲到了
    前面（实测：第5290章卡在位置 480），它后面每一章都比它小——640 章全被判
    成「顺序断裂」，而其中绝大多数（实测：第481章在481、第482章在482…）
    位置明明是对的。报告照抄那份清单，用户看到的是「位置都对，怎么还报错」。
    所以现在：
      · 要改写的是 misplaced_pub（位置≠章号）；
      · in_window / expired 从它里面再挑**确实被挤到后面**的那些（均匀偏移
        不算，见下），in_window 再要求在 3 天窗口内；
      · order_break 只回答「断在哪儿、后面多少章被隔断」。

    「App 移动」只对**被挤到后面**的章有效：顺序单调的均匀偏移（缺号顺延）
    把它挪回自己的号位反而会制造新的倒挂，那种不报（实测：位置 1/2/3 装
    第 1/3/4 章——读者看到的是 1、3、4，不该让人去动它）。

    已发布章的 create_time 就是实际发布时刻（平台在发布时改写该字段）。

    sched_inverted / sched_clash 是**未公开段**的排期体检（2026-10-31 加）：
    前面那些检查看的都是「位置 ≠ 章号」，可排期本身也能错 —— 位置对的章被排到
    了比它前面那章更早的时刻（倒挂），或者两章占了同一个时刻（撞时刻）。
    实测踩过：第5192~5196章排在 2028-06-30，而第5191章排在 2028-09-06，
    于是读者先看到第5196章、再看到第5191章；同一批时刻还被第4783~4787章
    占了一遍。这种错位靠「位置体检」一个都看不出来，而它恰恰是续排出事
    （新章排进了已占用的坑位）的直接后果，必须能被工具自己发现。
    """
    now_ts = int(time.time()) if now_ts is None else now_ts
    pend_bad, in_window, expired, misplaced_pub = [], [], [], []
    reviewing = []      # 审核中：平台在审，现在动不了
    rejected = []       # 审核不通过：被平台驳回
    inverted_pos = []      # 被前面更大章号隔断的已发布章（诊断用）
    running_max = 0
    # 平台给的字段可能缺（JSON 序列化会丢掉 undefined 的键）：下面全部用
    # .get() 拿，缺了就当没有——体检是**只读诊断**，不该因为平台少给一个
    # 字段就整份报告都出不来（之前 find_review_block 已经这么兜住了，
    # 同一个函数里却还留着会抛 KeyError 的写法）。
    # 位置换算只有一份（item_position）：多卷作品的 index 带卷序号偏移
    # （见 global_position），直接拿 index 和「第N章」比会把整卷判成错位。
    # 单卷时 pos 缺省等于 index。
    for it in sorted(items, key=item_position):
        pos = item_position(it)
        title = it.get("title") or ""
        ds = it.get("display_status")
        n = chapter_title_num(title)
        if ds == DISPLAY_PUBLISHED:
            if n is not None:
                # 读者看到的顺序：这一章排在比它大的章号后面了吗？
                inverted = n < running_max
                if inverted:
                    inverted_pos.append(pos)
                if n != pos:
                    # 位置和章号对不上 —— 这才是要改写/要移动的那一批
                    try:
                        pub_at = int(it.get("create_time") or 0)
                    except (TypeError, ValueError):
                        pub_at = 0
                    left_h = (pub_at + window_h * 3600 - now_ts) / 3600
                    row = {"index": pos, "num": n, "title": title,
                           "pub_at": pub_at, "left_h": left_h,
                           "published": True}
                    misplaced_pub.append(row)
                    # App 移动只对「被挤到后面」的章有效：顺序单调的均匀偏移
                    # （缺号顺延）挪了反而更乱，不报。
                    if inverted:
                        (in_window if left_h > 0 else expired).append(row)
                running_max = max(running_max, n)
        elif ds in (DISPLAY_REVIEWING, DISPLAY_REVIEWING_PUBLISHED):
            # 审核中：平台不让改，等审完。位置不对的那些审完再跑一次就能改，
            # 所以单独记下来「有几章白等」——不然用户只看到"要改 32 章"，
            # 跑完发现有 12 章纹丝不动，却不知道为什么。
            reviewing.append({
                "index": pos, "title": title, "status": ds,
                "reason": (it.get("cant_modify_reason") or "").strip(),
                "wrong": bool(n is not None and n != pos)})
        elif ds == DISPLAY_REVIEW_FAILED:
            _reason = (it.get("cant_modify_reason") or "").strip()
            rejected.append({
                "index": pos, "title": title, "status": ds, "reason": _reason,
                # 平台没给「不可修改」的理由 → 编辑器进得去 → 改得动（实测）
                "editable": not _reason,
                "wrong": bool(n is not None and n != pos)})
            if not _reason and n is not None and n != pos:
                # 审核不通过、平台又没给「不可修改」的理由 → 改得动（实测）。
                # 位置≠章号的话，它也是 remap 要改写的那一批；它从没发布过，
                # App 的移动窗口跟它无关，不进 B 段。
                misplaced_pub.append({"index": pos, "num": n, "title": title,
                                      "pub_at": 0, "left_h": -1.0,
                                      "published": False, "review_failed": True})
        elif (ds == DISPLAY_PENDING and n is not None and n != pos):
            # n is None = 标题里没有「第N章」（楔子/番外/作者的话）。它本来就
            # 不参与主线编号，拿 pos 去比必然不等 —— 判成错位会让 remap 把它
            # 排进改写计划，标题和正文被第pos章的内容覆盖。
            pend_bad.append(pos)
    # 卡队列是**诊断**：检测挂了（平台少给一个字段之类）不该让整份体检报告
    # 报废——那会让用户以为体检失败，而其实只是少了一条附加信息。
    # 兜底在 find_review_block 里面（两个调用点原来各写一份一样的）。
    # 未公开段的排期体检（倒挂 / 撞时刻）：位置对不对是另一回事，排期本身
    # 也能错，而排期错位才是续排出事的直接后果。判据与 queue_state 同一份。
    _qs = queue_state(items)
    return {"pending_bad": pend_bad, "in_window": in_window,
            "expired": expired, "misplaced_pub": misplaced_pub,
            "reviewing": reviewing, "rejected": rejected,
            "order_break": ({"at": inverted_pos[0], "affected": len(inverted_pos)}
                            if inverted_pos else None),
            "review_block": find_review_block(items),
            "sched_inverted": _qs["inverted"],
            "sched_clash": _qs["clash"],
            "queue_tail": _qs["tail"],
            "queue_last": _qs["last"]}


def schedule_order_lines(rep, *, limit=5):
    """未公开段排期错位（倒挂 / 撞时刻）的说明行。GUI 与 CLI 共用这一份。

    为什么单列一段：位置体检查的是「位置 ≠ 章号」，可**排期本身**也能错 ——
    位置对的章被排到了比它前面那章更早的时刻（读者会先看到它），或者两章
    占了同一个时刻。2026-10-31 实测踩过：第5192~5196章排在 2028-06-30，
    而第5191章排在 2028-09-06 —— 位置全对，时刻全乱。这种错位「位置体检」
    一个都看不出来，而它恰恰是续排出事（新章排进已占用的坑位）的直接后果。

    没有这类问题时返回空列表——正常书不该多这一段。
    """
    inv = rep.get("sched_inverted") or []
    clash = rep.get("sched_clash") or {}
    if not inv and not clash:
        return []
    out = []
    if inv:
        out.append(f"⚠ 未公开段排期顺序有错：{len(inv)} 章排在比它前面那章更早的"
                   "时刻 —— 读者会先看到它们，目录顺序是乱的")
        for r in inv[:limit]:
            _t = datetime.fromtimestamp(r["timer"]).strftime("%Y-%m-%d %H:%M")
            _a = datetime.fromtimestamp(r["after_timer"]).strftime("%Y-%m-%d %H:%M")
            _at = (r.get("after_title") or "").split(" ")[0] or f"位置{r.get('after_pos')}"
            out.append(f"   位置{r['pos']}「{(r.get('title') or '')[:20]}」排在 {_t}，"
                       f"比它前面的{_at}（{_a}）更早")
        if len(inv) > limit:
            out.append(f"   … 共 {len(inv)} 章")
    if clash:
        out.append(f"⚠ {len(clash)} 个发布时刻被两章以上占用："
                   "平台只能挑一个先发，另一个会被推迟")
        for _ts, _ps in list(clash.items())[:limit]:
            _t = datetime.fromtimestamp(_ts).strftime("%Y-%m-%d %H:%M")
            out.append(f"   {_t} —— 位置 {'、'.join(str(p) for p in _ps)}")
        if len(clash) > limit:
            out.append(f"   … 共 {len(clash)} 个时刻")
    _tail = rep.get("queue_tail") or {}
    if _tail.get("timer"):
        _dt = datetime.fromtimestamp(_tail["timer"])
        _t = _dt.strftime("%Y-%m-%d %H:%M")
        _next = (_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        out.append(f"   修：切到「修改排期」模式，选中这几章，起始日期填 {_next}"
                   f"（队尾 {_t} 的次日）—— 位置动不了（3 天窗口早过了），"
                   "只能改时刻")
    return out


def queue_label_text(info, *, label="队列排到"):
    """「队列排到」标签的文案（GUI 与日志共用同一份措辞，好测）。

    第一行：队列排到 <队尾时刻>（<末章>）
      · 队尾时刻 = 最新被占用的发布时刻 —— 新章要排在它后面；
      · 末章     = 位置最后那章 —— 读者最后看到的是它。
      健康的书上两者重合；排期错乱的书上不重合（2026-10-31 实测：末章排在
      2028-06-30，第5191章却排在 2028-09-06）。
    第二行（只在排期错乱时）：把错在哪说清楚，并给出修法。
    """
    date_str = info.get("date")
    time_str = info.get("time")
    if not date_str or not time_str:
        return "暂无发布记录"
    chapter = info.get("chapter", "")
    text = f"{label}：{date_str} {time_str}"
    if chapter:
        text += f"（{chapter}）"
    inverted = int(info.get("inverted") or 0)
    clash = int(info.get("clash") or 0)
    if not (inverted or clash):
        return text
    bad = []
    if inverted:
        bad.append(f"{inverted} 章排在比它前面那章更早")
    if clash:
        bad.append(f"{clash} 个时刻被两章以上占用")
    if info.get("last_inverted") and info.get("last_date"):
        # 末章自己就是那个排在更早的章 —— 说清它到底排在几点，别让
        # 「队列排到 X（第N章）」让人以为第N章就排在 X。
        text += (f"\n⚠ 末章排在 {info['last_date']} {info['last_time']}，"
                 f"比队尾更早（" + "、".join(bad) + "）")
    else:
        text += "\n⚠ 排期反了：" + "、".join(bad)
    return text + " —— 用「修改排期」挪回来"


def review_status_lines(rep):
    """审核状态清单（审核中 / 被驳回）——给人看的几行。GUI 与 CLI 共用这一份。

    为什么要单列：体检原来只报「卡队列」那一种（某一章被驳回、后面一大片
    卡在审核中）。散着的审核中/被驳回章一个字都不提，作者不知道「有几章
    现在动不了」「哪几章被平台驳回了」「被驳回的那几章还能不能自己救」
    （2026-10-31 用户反馈：整书检查时该不该看这些？该看就该说清楚）。

    没有这类章时返回空列表——正常书不该多这一段。
    """
    rev = rep.get("reviewing") or []
    rej = rep.get("rejected") or []
    if not rev and not rej:
        return []
    out = []
    if rev:
        _pos = [r["index"] for r in rev]
        _wrong = sum(1 for r in rev if r.get("wrong"))
        out.append(f"审核中 {len(rev)} 章（位置 {min(_pos)}-{max(_pos)}）："
                   f"平台正在审，现在动不了")
        if _wrong:
            out.append(f"  · 其中 {_wrong} 章的位置也不对：等审完再跑一次就能改")
    if rej:
        _pos = [r["index"] for r in rej]
        _ed = [r for r in rej if r.get("editable")]
        _lock = [r for r in rej if not r.get("editable")]
        out.append(f"被平台驳回 {len(rej)} 章（位置 {min(_pos)}-{max(_pos)}）："
                   f"没通过审核")
        if _ed:
            out.append(f"  · {len(_ed)} 章改得动（平台没给「不可修改」的理由）"
                       f"：重排会一并写回正确内容")
        if _lock:
            out.append(f"  · {len(_lock)} 章改不动（平台给了「"
                       f"{_lock[0]['reason'][:16]}」）：只能去番茄后台改")
    return out


# ---------------------------------------------------------------------------
# 无人值守外壳（tools/ 下的定时作业共用：remap 重排、keep_ahead 续排…）
#
# 放在这里而不是各工具各写一份：日志接管、告警弹窗、崩溃兜底这几件事每个
# 定时作业都要，抄第二遍就会漂移（一个改了另一个没改）。
# ---------------------------------------------------------------------------
def start_task_log(log_dir, prefix):
    """把本进程输出接到带时间戳的日志文件，并接管 logger 的控制台 handler。

    无人值守跑（Windows 计划任务用 pythonw / cron）时没有终端接输出：
    print 会打到不存在的 stdout，logger 的 StreamHandler 也写不出去。这里
    统一换成写同一个文件对象——共用一个句柄，两路输出不会互相截断。
    返回日志路径。
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{prefix}_{datetime.now():%Y%m%d_%H%M}.log"
    f = open(path, "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = f
    for h in list(logger.handlers):
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
            logger.removeHandler(h)
    fh = logging.StreamHandler(f)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                                      datefmt="%H:%M:%S"))
    logger.addHandler(fh)
    return path


def alert(title, text):
    """弹窗提醒。tkinter 是本项目已有依赖（GUI 就用它），跨平台可用。

    没有图形环境（headless 服务器 / cron）时静默失败——日志里已经写了原因，
    弹不出来不该把整次运行搞崩。
    """
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showwarning(title, text)
        root.destroy()
    except Exception as e:
        print(f"（弹窗失败，仅记日志: {e}）", flush=True)


def verify_content_matches_book(items, num2path, *, sample=8):
    """确认「本地这批稿子」确实属于「平台这本书」。返回 (ok, 说明)。

    为什么必须查: 无人值守作业的 book_id 取自 .gui_state.json 的 last_book_id、
    章节目录取自 config.json 的 chapters_dir——**在 GUI 里切一次作品，今晚的
    定时任务就换了目标**。而这些作业都是真写入（改写正文 / 发布新章），把 A 书
    的稿子发进 B 书，后果和漏章一个量级且更难收拾。

    做法: 取平台上已发布的若干章，跟本地同章号文件的标题比。标题是作者自己
    写的、跨书重合概率极低，比对不上就是拿错目录。平台标题形如
    「第N章 标题」，去掉章号前缀和自动去重后缀后比对，避免短标题误中其他书。
    """
    pub = [x for x in items if x.get("display_status") == DISPLAY_PUBLISHED]
    return _compare_book_titles(pub, num2path, lambda path: parse_md_file(Path(path))[1], sample)


def _title_key(title, number):
    text = unicodedata.normalize("NFKC", title)
    return re.sub(r"\s+", "", re.sub(rf"\({number}\)$", "", text)).casefold()


def _compare_book_titles(items, local, title_of, sample=8):
    checked = matched = 0
    misses = []
    for it in sorted(items, key=item_position, reverse=True):
        if checked >= sample:
            break
        n = it.get("chapterNum") or chapter_title_num(it.get("title"))
        if n is None or n not in local:
            continue
        checked += 1
        try:
            local_title = title_of(local[n]).strip()
        except (OSError, UnicodeError):
            continue
        platform_title = _strip_chapter_prefix(it.get("title") or "")
        if local_title and _title_key(local_title, n) == _title_key(platform_title, n):
            matched += 1
        else:
            misses.append(f"第{n}章 平台「{(it.get('title') or '')[:22]}」≠ 本地「{local_title[:16]}」")
    if checked == 0:
        return True, "无可比对样本（平台已发布章都不在本地），跳过校验"
    if matched * 2 < checked:      # 过半对不上 = 拿错目录
        return False, (f"抽查 {checked} 章仅 {matched} 章标题吻合，"
                       f"本地目录疑似不属于这本书：" + "；".join(misses[:3]))
    return True, f"抽查 {checked} 章，{matched} 章标题吻合"


def book_title_warning(items, parsed):
    """用筛选前的标题比对，只有新章的目录没有交集，不据此误判。"""
    titles = {}
    for n, title, _ in parsed:
        if n is not None and str(n).isdigit():
            titles.setdefault(int(n), title)
    ok, detail = _compare_book_titles(items, titles, str)
    if not ok:
        return detail + "。请核对作品和章节文件夹。"
    return ""


def require_chapter_dir(raw):
    # 空串传给 Path 会变成工作目录，其中的 README 等也会被当作章节。
    if not raw or not str(raw).strip() or not Path(raw).is_dir():
        raise ValueError("章节文件夹为空或不存在，请重新选择存放章节的文件夹。")
    return Path(raw).resolve()


def daily_batch_size(raw):
    value = str(raw).strip()
    if not value.isdecimal() or not PER_DAY_MIN <= int(value) <= PER_DAY_MAX:
        raise ValueError(f"每日循环每次发布章数须为 {PER_DAY_MIN}–{PER_DAY_MAX} 的整数。")
    return int(value)


# 每日/每月上限的**区分**用：_DAILY_LIMIT_RE 已经把「每月/本月/单月/月度」也收进去
# （撞上限一律中止整批），这里只多问一句「这一条到底是按月还是按天」——
# 因为两者的下一步完全不同（见 is_monthly_limit）。
_MONTHLY_LIMIT_RE = re.compile(r"(每月|本月|单月|月度)[^，。;；]{0,12}上限")


def is_monthly_limit(msg):
    """这条上限提示是「每月」而不是「每日」吗？

    两者的处置完全不同，不该混为一谈:
      · 撞每日上限 —— 常态，明天接着跑，进度不受影响（每月额度才是硬顶）。
      · 撞每月上限 —— 本月到此为止，后面十几二十天一章都改不动，而发布前沿
        仍在推进。此时必须立刻检查"余量够不够撑到下月"，不够就得再降速。
    """
    return bool(_MONTHLY_LIMIT_RE.search(str(msg or "")))


def limit_label(msg) -> str:
    """撞的是「每月」还是「每日」上限——两者的下一步完全不同，别混着说。

    每日: 常态，明天接着跑。每月: 本月剩下的日子一章都发不动，"明天再来"
    是错的，得当场算余量够不够撑到下月（tools/remap 据此提醒降速）。
    is_monthly_limit 早就在了，却只有 remap 用——三条中止分支一律硬写"每日"，
    于是 2026-08-06/08-10/08-13 三次撞的其实是**每月**上限，日志却说每日。
    """
    return "每月字数上限" if is_monthly_limit(msg) else "每日字数上限"


def limit_reached_msg(toast_text) -> str:
    """撞上限时的统一说法：档位（每日/每月）我们说准，平台原文照带。

    2026-11-01 实测：改期时平台回的是「提交字数超出每月上限」，日志与失败清单
    却一律写「当日发布字数已达上限」——那几处前缀是各自硬写的，只改一处、
    两个入口就开始说不同的账。这里收成一份，四个抛错点（两个 toast、
    两个接口 code）都走它。每日档沿用原措辞（用户已经读惯了），每月档才换字。
    """
    kind = "每月发布字数" if is_monthly_limit(toast_text) else "当日发布字数"
    return f"{kind}已达上限: {toast_text}"


# 新章确认: 只拉列表第一页（新建章必是最新的），1 个请求就够
# 必须区分「平台确实没这章」和「这次问不出来」: 接口 429 / code=-100
# （平台真会返回"服务器开小差了"）时 j.data 为空，若当成"没有"就会判定
# 新章没落地 -> 中止整批 + 记入补传清单 -> 用户照单补传 -> 书尾多一章重复，
# 而重复章按番茄的追加序永远移不回去。宁可报 unknown 让上层继续轮询。
_PROBE_LATEST_JS = r"""async (u) => {
    const uu = u.replace(/page_index=\d+/, 'page_index=0')
                .replace(/page_count=\d+/, 'page_count=30');
    try {
        const r = await fetch(uu, {credentials: 'include'});
        if (!r.ok) return {error: 'http ' + r.status};
        const j = await r.json();
        if (j && j.code !== undefined && j.code !== 0)
            return {error: 'code ' + j.code + ' ' + (j.message || '')};
        if (!j || !j.data || !Array.isArray(j.data.item_list))
            return {error: 'no item_list'};
        return {titles: j.data.item_list.map(x => x.title)};
    } catch (e) {
        return {error: String(e)};
    }
}"""


def watch_chapter_list_url(page):
    """持续记录页面自己发出的、最新的已签名 chapter_list 请求 URL。

    返回 (holder, detach)。holder[-1] 就是最新可用的签名 URL。
    发布成功后 SPA 会跳回 chapter-manage，那次跳转天然带来一条新鲜签名——
    所以不必为了确认新章而额外导航，也不怕签名过期。
    """
    holder = []

    def _grab(r):
        if "chapter/chapter_list" in r.url:
            # 只留最新一条: 调用方只读 holder[-1]，而每次确认轮询都会
            # 触发一次 chapter_list 请求，748 章的批次会攒下几千条长 URL。
            holder[:] = [r.url]

    page.on("request", _grab)

    def detach():
        try:
            page.remove_listener("request", _grab)
        except Exception:
            pass

    return holder, detach


async def confirm_chapter_on_platform(page, url_holder, num, *,
                                      window_s=90, poll_s=10, volume_id=None):
    """确认「第num章」真的出现在平台上了。返回 True/False。

    **只有"新建"类操作需要它**（定时发布/立即发布/续排），因为失败不可逆:
    章节根本不存在，而新建只能追加到全书末尾，中段缺口再也补不回原位
    （2026-07-24 那次 748 章漏 151 章正是如此: "按钮消失=成功"误判，
    日志全绿、平台没有，三周后发现时已超过手机 App 的 3 天移动窗口）。
    改内容/改排期则相反——item 还在，重来一次即可，不该为确认牺牲吞吐。

    拿不到签名 URL 时返回 True（无从确认，不阻断任务）；调用方已有批末对账兜底。

    volume_id: 多卷作品必须传。章节列表接口一次只返回一卷，而签名 URL 里
    烘的是 chapter-manage 当时渲染的那一卷。新建章永远追加到全书末尾，也就是
    **最后一卷**——两者对不上时，探针会在卷 1 里找卷 3 的章，永远找不到。
    阴险之处在于接口好好的、clean_probe 为 True，于是 90 秒后当成真的没落地，
    把一个已经发成功的章判成失败并中止整批。单卷作品传与不传等价。
    """
    if not url_holder:
        # 静默返回 True 等于「这一章不确认了」。整批都没捕获到签名请求时，
        # 防漏章的守卫就整批关闭了却没人知道 —— 至少要留一条日志，
        # 让批末对账的告警有迹可循。
        logger.warning(
            f"  第{num}章 无法确认: 还没捕获到章节列表的签名请求，"
            f"本章跳过确认（批末对账仍会核对）")
        return True
    deadline = time.monotonic() + window_s
    clean_probe = False   # 窗口内是否至少成功问到过一次章节列表
    last_err = ""
    while True:
        try:
            probe_url = url_holder[-1]
            if volume_id:
                # 与 fetch_chapter_items 用同一条替换规则（\d* 兼容空参数值）
                probe_url = re.sub(r"volume_id=\d*",
                                   f"volume_id={volume_id}", probe_url, count=1)
            res = await page.evaluate(_PROBE_LATEST_JS, probe_url)
        except Exception as e:
            res = {"error": str(e)}
        if isinstance(res, dict) and res.get("error"):
            # 问不出来 ≠ 平台上没有。继续轮询，别拿一次网络抖动去中止整批。
            last_err = str(res["error"])
        else:
            clean_probe = True
            titles = (res or {}).get("titles") or []
            if any(chapter_title_num(t) == num for t in titles):
                return True
        if time.monotonic() >= deadline:
            if not clean_probe:
                # 整个窗口一次都没问通（接口挂了/限流）——此时判"没落地"会造成
                # 假失败并诱发重复补传，而重复章补不回原位。放行交给批末对账，
                # 那条路会拿完整章节列表核对，代价只是晚一点发现。
                logger.warning(
                    f"  确认第{num}章时始终读不到章节列表（{last_err}），"
                    f"本章不判失败，交由批末对账核实")
                return True
            return False
        await page.wait_for_timeout(poll_s * 1000)


def find_missing_after_batch(items, claimed_nums):
    """纯函数: 我们以为发成功的章号里，平台上实际不存在的是哪些（升序）。

    claimed_nums: 本批"日志记成功"的章节号集合。
    items: 平台真实章节（fetch_chapter_items 的返回）。
    平台上一章是否存在，只看它的标题里有没有那个「第N章」——章节号在番茄
    只是标题文本，但对"这一章到底发出去没有"这个问题，它就是唯一可比的键。
    """
    present = {chapter_title_num(x.get("title")) for x in items}
    present.discard(None)
    return sorted(n for n in claimed_nums if n is not None and n not in present)


# 草稿接口的每页上限比章节接口低: 实测 page_count=30 可以、50 起就返回
# code=-100「服务器开小差了」（章节接口 100 没问题）。别照抄那边的 100。
_DRAFT_PAGE = 30
_DRAFT_LIST_JS = r"""async ([u, per]) => {
    const out = [];
    let total = null;
    for (let pg = 0; pg < 200; pg++) {
        const uu = u.replace(/page_index=\d+/, 'page_index=' + pg)
                    .replace(/page_count=\d+/, 'page_count=' + per);
        let r, j;
        try {
            r = await fetch(uu, {credentials: 'include'});
            // 先判 r.ok 再 json(): 502/429 常返回 HTML，先 json() 会直接抛，
            // 而外层没有 try 包 evaluate，于是走不到下面那句友好报错，
            // clean_drafts 拿到的是一条生的 Playwright 异常。
            if (!r.ok) return {error: '第' + pg + '页 HTTP ' + r.status};
            j = await r.json();
        } catch (e) {
            return {error: '第' + pg + '页请求失败: ' + e};
        }
        if (j && j.code !== undefined && j.code !== 0 && j.code !== '0') {
            return {error: '第' + pg + '页接口 code=' + j.code};
        }
        const d = j && j.data;
        if (!d) return {error: '第' + pg + '页响应无 data'};
        if (total === null) total = d.total_count;
        const list = d.draft_list || [];
        if (!list.length) break;
        out.push(...list.map(x => ({title: x.title, word_number: x.word_number,
                                    item_id: x.item_id})));
        if (list.length < per) break;
    }
    // 平台自己报了总数就必须对上。per 是调过的（实测 page_count>=50 会 code=-100），
    // 所以短页收尾通常是对的；但万一平台又把页大小往下压，上面那句就会在第 0 页
    // 收工、只返回半份。clean_drafts 的安全检查拿这份逐条比对本地源文件——半份
    // 意味着没被看见的那些草稿从未参与检查，而 --force 会照删不误。
    if (typeof total === 'number' && out.length < total) {
        return {error: '草稿列表只取到 ' + out.length + '/' + total +
                       ' 条（分页被平台截断？），拒绝返回半份数据'};
    }
    return {drafts: out, total: total};
}"""


async def fetch_draft_list(page, book_id):
    """抓草稿箱真实内容，返回 (drafts, total_count)。

    草稿箱走 /api/author/chapter/draft_list/v1（与章节列表不是同一个接口）。
    """
    seen = []

    def _grab(r):
        if "chapter/draft_list" in r.url:
            seen.append(r.url)

    page.on("request", _grab)
    try:
        if not await goto_with_login_retry(
                page, CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)):
            raise RuntimeError("打不开章节管理页（登录失效或导航未到达），具体原因见上一条日志")
        await page.wait_for_timeout(2000)
        # 点「草稿箱」标签，让页面自己发出带签名的 draft_list 请求
        await page.evaluate("""() => {
            for (const el of document.querySelectorAll('*')) {
                if (el.children.length === 0 &&
                    (el.textContent || '').trim() === '草稿箱') { el.click(); return; }
            } }""")
        for _ in range(20):
            await page.wait_for_timeout(500)
            if seen:
                break
        if not seen:
            raise RuntimeError("没抓到 draft_list 请求，页面结构可能已变")
        res = await page.evaluate(_DRAFT_LIST_JS, [seen[-1], _DRAFT_PAGE])
        if res.get("error"):
            raise RuntimeError(f"抓取草稿列表失败: {res['error']}")
        _drafts = res.get("drafts") or []
        # total 必须是 int: 接口偶尔不给 total_count，返回 None 会让调用方的
        # min(limit, total) 直接崩，GUI 的 if not total 又会误报「草稿箱是
        # 空的」而不去清理。拿不到就退回已抓到的条数。
        _total = res.get("total")
        if not isinstance(_total, int):
            _total = len(_drafts)
        return _drafts, _total
    finally:
        try:
            page.remove_listener("request", _grab)
        except Exception:
            pass


async def reconcile_drafts_after_batch(page, book_id, claimed_nums, fail_list):
    """存草稿批次收尾对账: 拿草稿箱真实内容核对"日志记已存"的章。

    **草稿只做批末对账，不做逐章确认**——判据仍是"失败可不可逆":
    草稿丢了重传即可、不影响正文顺序，为一次确认失败中止整批得不偿失；
    而定时/立即发布漏一章是位置层面的永久缺口，才值得逐章确认+失败即停。

    这里补的是一个真盲区: 原本只能靠"草稿ID 被复用"**推断**上一章被覆盖，
    读不到草稿ID 时只能提示"请到草稿箱核对"。改成拿平台真实草稿列表比对，
    漏了哪几章直接列出来（番茄会把连续两次新建章草稿并到同一槽位，
    覆盖丢失是这条路径的常见故障）。
    """
    if not claimed_nums:
        return []
    try:
        drafts, total = await fetch_draft_list(page, book_id)
    except Exception as e:
        logger.warning(f"草稿对账失败（不影响已存草稿）: {e}")
        return []
    present = {chapter_title_num(d.get("title")) for d in drafts}
    present.discard(None)
    missing = sorted(n for n in claimed_nums if n not in present)
    logger.info(f"草稿对账: 本批 {len(claimed_nums)} 章，草稿箱共 {total} 条")
    if missing:
        logger.error(f"⚠ 有 {len(missing)} 章日志记已存草稿但草稿箱里没有: "
                     f"{'、'.join(f'第{n}章' for n in missing[:20])}"
                     f"{' …' if len(missing) > 20 else ''}")
        logger.error("  多为番茄把相邻两章并到同一草稿槽导致覆盖；重存这些章即可"
                     "（草稿无顺序问题，重传无副作用）")
        for n in missing:
            fail_list.append((f"第{n}章 ", "对账: 日志记已存草稿但草稿箱里没有"))
    else:
        logger.info("草稿对账通过: 本批章节在草稿箱里都能查到")
    return missing


async def reconcile_after_batch(page, book_id, claimed_nums, fail_list):
    """批次收尾对账：拿平台真实数据核对"日志说发成功的章"是不是真的在。

    为什么必须有: 提交判定再严也只是页面/接口层面的信号。2026-07-24 那次
    748 章定时发布，日志记"成功 736"，平台上却少 151 章——直到三周后人工
    只读枚举才发现，那时早已超过手机 App 的 3 天移动窗口，全部落进错位段。
    发完立刻对一次账，漏章当天就暴露，窗口还剩 72 小时、要手动移的是 1 章。

    漏掉的章写入 fail_list，由 log_fail_list 压进可直接补传的章节号。
    返回漏掉的章号列表；对账本身失败（网络/会话）只告警，不影响批次结果。
    """
    if not claimed_nums:
        return []
    try:
        items, _, volumes = await fetch_chapter_items(page, book_id)
    except Exception as e:
        logger.warning(f"批次对账失败（不影响已发章节）: {e}")
        return []
    if volume_count(volumes) > 1:
        logger.info(f"  （本作品 {volume_count(volumes)} 卷，已跨卷合并 {len(items)} 章对账）")
    missing = find_missing_after_batch(items, claimed_nums)
    if missing:
        logger.error(f"⚠ 对账发现 {len(missing)} 章日志记成功但平台上没有: "
                     f"{'、'.join(f'第{n}章' for n in missing[:20])}"
                     f"{' …' if len(missing) > 20 else ''}")
        logger.error("  这些章需要重发；番茄新建章只会追加到全书末尾，所以越早补越好"
                     "（已发布章的位置只能在手机 App 里申请移动，限 3 天；"
                     "错过窗口仍可用 tools/remap --include-published 改写内容补正）")
        for n in missing:
            fail_list.append((f"第{n}章 ", "对账: 日志记成功但平台上不存在"))
    else:
        logger.info(f"对账通过: 本批 {len(claimed_nums)} 章在平台上都能查到")
    return missing


# 按【精确文本】点击可见元素：用于选项不是标准 <button> 的弹窗（如内容检测方式
# 的"仅基础检测"卡片/单选项）。优先交互元素，再退到 span/div；只点最内层叶子，
# 避免点到把整段文本聚合进来的父容器误触其它选项。
_CLICK_BY_TEXT_JS = r"""(label) => {
    const sels = ['button', '[role="button"]', '.arco-radio', 'label',
                  '.arco-card', 'li', 'span', 'div'];
    for (const sel of sels) {
        for (const el of document.querySelectorAll(sel)) {
            if (el.getClientRects().length === 0) continue;
            if ((el.textContent || '').trim() !== label) continue;
            // 叶子优先：若有同样只含该文本的子节点，留给更内层的迭代
            const inner = el.querySelector(sel);
            if (inner && (inner.textContent || '').trim() === label) continue;
            el.click();
            return true;
        }
    }
    return false;
}"""


async def _navigate_to_publish_settings(page, *, use_ai: bool = False, draft_action="继续编辑"):
    """
    从编辑器完整走到"发布设置"对话框。

    点击"下一步"后可能出现两种流程:
      A) 直接弹出对话框序列（常见）:
         发布提示(错别字确认) -> 是否进行内容风险检测 -> 发布设置
      B) 先打开右侧智能纠错面板:
         纠错面板 -> 忽略全部 -> 再次下一步 -> 对话框序列

    本函数统一处理两种情况。

    draft_action: 点"下一步"后弹出"是否继续编辑"草稿弹窗时，按此按钮处理（状态机分支 2）。
                  本函数的所有调用方（新建/定时/立即发布/修改）都是在 fill_chapter 填好
                  内容【之后】才调用——此时弹窗里的草稿正是我们刚填的内容，必须"继续编辑"
                  保留它。"放弃"会把刚填的标题/正文/章节号整个丢弃，表单变空，之后点
                  "下一步"被平台校验拦住（"标题至少输入5个字/正文至少输入1000字"），空转
                  14 轮 + 15s 误报"发布设置超时"（2026-07-02 截图实证：定时发布每章如此）。
                  故默认即"继续编辑"；新建/定时一般不弹此窗，但失败重试会留下草稿、再跑就弹。
                  （进编辑器【之前】丢弃上次遗留的旧草稿是另一回事，由 wait_for_editor_ready
                  里的 dismiss_overlays 用"放弃"处理，与本参数无关。）
    """
    # 统一状态机：轮询页面状态并按状态推进，直到到达"发布设置"。
    # 初次"下一步"与被吞后的自愈走同一条 "仍在编辑器 -> 点下一步" 分支；
    # 草稿恢复弹窗由分支 2 用非阻塞的 .count()+click 处理（不用 add_locator_handler：
    # 它会让每个动作都强制等弹窗消失、关不掉时死等 30s 超时）。
    for _ in range(14):
        # 平台当日字数上限检测
        await _check_daily_limit(page)

        # 1) 已到达发布设置 -> 应用选项后完成
        if await page.locator("text=发布设置").count() > 0:
            await _apply_publish_options(page, use_ai=use_ai)
            return

        # 1.5) 字段校验失败 toast（章节号非数字/正文字数不足等）-> 立即抛错。
        #      未到发布设置才查（上面已 return），故可见的校验 toast 是真实拦截。
        #      不识别它就会反复点"下一步"被拦、空转 14 轮 + 15s 误报"发布设置超时"，
        #      真实原因（哪个字段没填好）丢失（实测每章空转 ~43s）。
        await _check_editor_validation(page)

        # 2) 草稿恢复弹窗"是否继续编辑" -> 按 draft_action 关闭
        if await page.locator("text=是否继续编辑").count() > 0:
            draft_btn = page.locator("button", has_text=draft_action)
            if await draft_btn.count() > 0:
                await draft_btn.first.click()
                await page.wait_for_timeout(500)
                continue

        # 2.5) 信息提示弹窗（如"请在发布时间前30分钟提交修改内容，否则无法完成修改"）
        #      -> 点"我知道了"关闭。此类弹窗可能晚于编辑器就绪才出现，入口处的
        #      dismiss_edit_hint 会漏掉；不点掉则遮罩挡住"下一步"，每轮点击烧满
        #      可操作性超时（曾导致每章空转 448s 后才进入整章重试）。
        try:
            ack_btn = page.locator("button", has_text="我知道了")
            if await ack_btn.count() > 0 and await ack_btn.first.is_visible():
                await ack_btn.first.click()
                logger.info("    已关闭提示弹窗(我知道了)")
                await page.wait_for_timeout(500)
                continue
        except Exception:
            pass

        # 3) 智能纠错面板 -> "忽略全部"
        try:
            ignore_btn = page.locator("button", has_text="忽略全部")
            if await ignore_btn.count() > 0 and await ignore_btn.first.is_visible():
                await ignore_btn.first.click()
                await page.wait_for_timeout(600)
                continue
        except Exception:
            pass

        # 4) 错别字确认对话框（实测文案："检测到你还有错别字未修改，是否确定提交？"
        #    按钮：取消 / 提交）-> 点"提交"，带着错别字照常提交（不采纳平台纠错改动）。
        #    触发认"错别字未修改"或"是否确定提交"两种锚点：只认死文案易因平台微调
        #    （确认/确定提交）漏匹配 -> 对话框没人确认 -> 一直点不动 -> 误报"发布设置超时"。
        if (await page.locator("text=错别字未修改").count() > 0
                or await page.locator("text=是否确定提交").count() > 0):
            submit_btn = page.locator("button", has_text="提交")
            n = await submit_btn.count()
            clicked = False
            # 只点【可见】的"提交"，绝不点"取消"。逐个挑可见的（背景里可能另有
            # 含"提交"二字、不可见或非当前对话框的按钮，.first 会点错）。
            for idx in range(n):
                try:
                    btn = submit_btn.nth(idx)
                    if await btn.is_visible():
                        await btn.click()
                        clicked = True
                        break
                except Exception:
                    continue
            if clicked:
                logger.info("    错别字确认 -> 提交")
                await page.wait_for_timeout(800)
                continue

        # 5) 内容风险检测"是否进行内容风险检测" -> 取消跳过（旧版弹窗）
        if await page.locator("text=是否进行内容风险检测").count() > 0:
            cancel_btn = page.locator("button", has_text="取消")
            if await cancel_btn.count() > 0:
                await cancel_btn.first.click()
                await page.wait_for_timeout(800)
                continue

        # 5.5) 内容检测方式选择"请选择内容检测方式"（仅基础检测 / 全面检测）
        #      -> 选"仅基础检测"。平台新版用它取代了旧的"是否进行内容风险检测?取消"，
        #      不再有"跳过"选项、必须二选一；基础检测最快、干预最少。
        #      选项可能是按钮/卡片/单选项，故用按文本精确点击（不限 button 标签）。
        if await page.locator("text=内容检测方式").count() > 0:
            picked = await page.evaluate(_CLICK_BY_TEXT_JS, "仅基础检测")
            if picked:
                logger.info("    内容检测方式 -> 仅基础检测")
                await page.wait_for_timeout(500)
                # 选完可能还需点"确定/确认"才推进（标准 Arco 弹窗页脚）。
                # 必须整词匹配：has_text 是子串匹配，"确认"会命中「确认发布」——
                # 若此时「发布设置」弹窗已经挂上，就等于跳过定时开关直接立即发布，
                # 而且不可逆。至今没炸只是因为弹窗一般 500ms 后才起来。
                for label in ("确定", "确认"):
                    btn = page.locator(
                        "button", has_text=re.compile(rf"^\s*{label}\s*$"))
                    try:
                        if await btn.count() > 0 and await btn.first.is_visible():
                            await btn.first.click()
                            break
                    except Exception:
                        continue
                await page.wait_for_timeout(800)
                continue

        # 5.9) 编辑器内联字段校验提示（如「正文至少输入1000字」）-> 立即抛错。
        #      与 1.5 同理，但来源是编辑器自己的 .serial-editor-tip 而非 toast。
        #      **放在"点下一步"之前而不是 1.5 那个位置**：草稿恢复弹窗在场时编辑器
        #      是空的、内联提示也可能在场，而那个中间态点"继续编辑"就能自愈——
        #      在 1.5 查会把它误判成校验失败。只有真要往前推的时候，这条提示
        #      才确定是拦路石。
        await _check_editor_tip(page)

        # 6) 仍停在编辑器（含首次进入、以及"下一步"被吞的情况）-> 点"下一步"推进。
        #    仅当编辑器的 next 按钮可见时才点，避免误点其它流程的"下一步"。
        editor_next = page.locator("button.auto-editor-next")
        try:
            if await editor_next.count() > 0 and await editor_next.first.is_visible():
                await click_next_step(page)
                continue
        except Exception:
            pass

        # 7) 未知中间态 -> 短等后重查
        await page.wait_for_timeout(800)

    # 兜底: 仍未到达发布设置则等待超时，交由上层重试
    await page.wait_for_selector("text=发布设置", timeout=_browser_timeout)
    await _apply_publish_options(page, use_ai=use_ai)


async def _apply_publish_options(page, *, use_ai: bool = False):
    """在发布设置对话框中，设置各选项。"""
    # 是否使用AI
    target = "否" if not use_ai else "是"
    await page.evaluate("""(target) => {
        const labels = document.querySelectorAll('label, span');
        for (const el of labels) {
            const text = el.textContent.trim();
            if (text === target) {
                let parent = el;
                for (let i = 0; i < 6; i++) {
                    if (!parent.parentElement) break;
                    parent = parent.parentElement;
                    if (parent.textContent.includes('是否使用AI')) {
                        const radio = el.querySelector('input[type="radio"]');
                        if (radio) { radio.click(); return; }
                        el.click();
                        return;
                    }
                }
            }
        }
    }""", target)
    await page.wait_for_timeout(500)


async def _read_back(inp, expected: str, what: str):
    """键盘填完日期/时间后回读输入框，没填上就抛错（交给重试），绝不带着空值去点确认。

    键盘操作没有回执：焦点被弹窗/公告抢走、或格式不合 Arco 校验时，Enter 之后
    框里是空的（2026-09-03 真机实测：抢焦点→日期框='' 时间框=''），而流程照样点
    「确认发布」——章节按平台默认时刻发出去，日志却记着"-> 定时发布 2027-02-16 12:00"。
    批末对账只查"章在不在"、不比 timer_time，这种错发永远没人发现。
    用 startswith 而非 ==：时间框格式若是 HH:mm:ss，回读 '12:00:00' 也算填上。
    """
    got = (await inp.input_value()).strip()
    if not got.startswith(expected):
        raise RuntimeError(f"{what}没填上: 期望 {expected!r}，输入框里是 {got!r}")


async def publish_scheduled(page, date_str: str, time_str: str, *, use_ai: bool = False):
    """
    完整的定时发布流程:
    1. 通过纠错面板和弹窗走到"发布设置"对话框
    2. 开启定时发布开关
    3. 设置日期和时间（Arco DatePicker/TimePicker）
    4. 点击确认发布
    """
    # 1. 走完纠错流程，到达发布设置对话框
    await _navigate_to_publish_settings(page, use_ai=use_ai)

    # 2. 开启定时发布 (Arco Switch)
    #    精确定位: 找到"定时发布"文字旁边的 switch，避免点到"是否使用AI"等其他开关
    switched = await page.evaluate("""() => {
        // 找到包含"定时发布"文字的元素
        const walker = document.createTreeWalker(
            document.body, NodeFilter.SHOW_TEXT, null
        );
        while (walker.nextNode()) {
            if (walker.currentNode.textContent.includes('定时发布')) {
                // 从该文本节点向上找共同父容器，再在其中找 switch
                let parent = walker.currentNode.parentElement;
                for (let i = 0; i < 5; i++) {
                    if (!parent) break;
                    const sw = parent.querySelector('button[role="switch"]');
                    if (sw) {
                        if (sw.getAttribute('aria-checked') !== 'true') {
                            sw.click();
                            return 'clicked';
                        }
                        return 'already_on';
                    }
                    parent = parent.parentElement;
                }
            }
        }
        // 兜底: 点击第一个 switch
        const sw = document.querySelector('button[role="switch"]');
        if (sw && sw.getAttribute('aria-checked') !== 'true') {
            sw.click();
            return 'clicked_fallback';
        }
        return 'not_found';
    }""")
    logger.info(f"    定时发布开关: {switched}")
    if switched == "not_found":
        # 开关没找到，日期框必然不出现——直接快速失败，不空等整个 timeout，
        # 也给出真因而非误导性的"等待日期输入框超时"
        raise RuntimeError(
            "未找到定时发布开关（未签约作品后台通常不开放平台定时发布，"
            "请选「立即发布」并勾选「每日循环」，或使用命令行 local-schedule；"
            "若已签约则可能为页面结构已变更）"
        )
    # 等待日期输入框出现
    try:
        await page.wait_for_selector("input[placeholder='请选择日期']", timeout=_browser_timeout)
    except PWTimeout:
        raise RuntimeError("等待日期输入框超时")
    await page.wait_for_timeout(300)

    # 3. 填写日期 (Arco DatePicker)
    #    键盘方式: 点击输入框 -> 全选 -> 输入日期 -> Enter 确认
    date_input = page.locator("input[placeholder='请选择日期']")
    if await date_input.count() == 0:
        raise RuntimeError("未找到日期输入框")
    else:
        await date_input.click()
        await page.wait_for_timeout(300)
        await page.keyboard.press(f"{_MOD_KEY}+a")
        await page.keyboard.type(date_str, delay=50)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(500)
        await _read_back(date_input, date_str, "日期")

    # 4. 填写时间 (Arco TimePicker)
    time_input = page.locator("input[placeholder='请选择时间']")
    if await time_input.count() == 0:
        raise RuntimeError("未找到时间输入框")
    else:
        await time_input.click()
        await page.wait_for_timeout(300)
        await page.keyboard.press(f"{_MOD_KEY}+a")
        await page.keyboard.type(time_str, delay=50)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(500)
        await _read_back(time_input, time_str, "时间")
        # Enter 已把面板关了，这里绝不能再按 Escape "保险"：面板关着时 Escape
        # 穿透到 Arco Modal（escToExit 默认开）把「发布设置」整个关掉，~0.3s 后卸载，
        # 正好撞上下面的「确认发布」点击——日志只剩 15s Locator.click 超时
        # (element was detached from the DOM)，真因全被盖住。2026-09-03 419 次里
        # 21 次(5%)中招，第1783章 三次重试全撞上 → 整批中止、剩 3483 章没发。
        # 面板也不需要另外关：改期路径同样填法、从不按 Escape，1005 次无一
        # 被面板挡住（两份日志 0 次 intercepts pointer events）。

    # 5. 确认发布
    await _submit_confirm_publish(page)


async def _submit_confirm_publish(page):
    """点页脚提交按钮（「确认提交」/「确认发布」，见 _CONFIRM_SUBMIT_RE）并等接口判定。

    三条提交路径共用同一份动作。

    调用方: publish_scheduled（定时发布）、publish_one_chapter（立即发布）、
    edit_one_chapter（修改内容）。

    这是全流程最关键的一步——判定"是否真的提交成功"。曾经按"按钮消失"算成功，
    对话框异常关闭时按钮同样消失，748 章漏了 151 章。散成三份写就意味着以后改
    判定逻辑可能只改到其中一两处。

    定位用 _CONFIRM_SUBMIT_RE 而非死文案：平台 2026-09 把按钮改名成「确认提交」，
    按死文案找 count()==0，每一章都在这里抛错、整批中止（issue #3）。改文案的
    风险不止"找不到"——判定成功后按钮消失的信号也走同一个 locator，故必须让
    locator 本身认得两种文案。
    """
    await _check_daily_limit(page)
    confirm_btn = page.locator("button", has_text=_CONFIRM_SUBMIT_RE)
    if await confirm_btn.count() == 0:
        raise RuntimeError("未找到确认提交按钮（确认发布/确认提交）")
    try:
        await confirm_btn.first.click(
            no_wait_after=True, timeout=_browser_timeout)
    except Exception as e:
        # 点击期间按钮被卸载 -> Playwright 只会报"Timeout ... exceeded"，
        # 看日志的人无从知道是弹窗自己没了。查一下弹窗还在不在，把真因写出来。
        try:
            gone = await page.locator("text=发布设置").count() == 0
        except Exception:
            gone = False
        if gone:
            raise RuntimeError(
                f"「发布设置」对话框在点击提交按钮前消失，本章未提交（原始错误: {e}）"
            ) from e
        raise
    await _wait_publish_result(page, confirm_btn.first)


# ---------------------------------------------------------------------------
# 命令: login
# ---------------------------------------------------------------------------
async def cmd_login():
    logger.info("正在打开浏览器，请在网页中完成登录...")
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=False)
        page = await context.new_page()
        await page.goto(ZONE_URL)
        await settle_page(page)

        logger.info("")
        logger.info("=" * 50)
        logger.info("  请在浏览器中登录番茄作家账号")
        logger.info("  登录成功后回到此处按 Enter 保存会话")
        logger.info("=" * 50)
        await asyncio.get_running_loop().run_in_executor(None, input)

        saved = await save_auth(context)
        await close_browser_safely(browser)
        if saved:
            logger.info("登录状态已保存。")
        else:
            logger.error(
                "登录状态未能保存（浏览器可能已被提前关闭），请重新运行 login")


# ---------------------------------------------------------------------------
# 命令: books
def record_rest_unprocessed(fail_list, parsed, start, stop, **kw):
    """中止整批时把 [start, stop) 的剩余章节记入补传清单，返回失败增量。

    CLI 和 GUI 的每条中止分支（每日上限、提交后查不到、不可逆失败、
    连续失败熔断、页面已死、用户取消 等）原来两边各写一份这个生成器表达式。漏掉一处的
    表现是汇总里"成功 + 失败 < 总数"，而且补传清单缺这几章——创建路径缺章
    补不回原位（番茄目录按追加序排，后补的只会吊在书尾）。
    """
    return record_unprocessed(
        fail_list, ((parsed[j][0], parsed[j][1]) for j in range(start, stop)),
        **kw)


async def run_creation_batch(page, parsed, new_chapter_url, *, book_id,
                             schedule=None, is_draft=False, use_ai=False,
                             max_retries=2, delay=3,
                             cancel_check=None, progress_cb=None,
                             err_tag_fn=None, target_volumes=None, directory_chapters=None,
                             expected_schedule=None):
    """新建类批次（定时发布 / 立即发布 / 存草稿）的完整执行循环。

    这段循环就是当初 748 章漏 151 章的那条路径。它曾在 CLI 和 GUI 各写一份
    （约 190 行逐行相同），历史上的每一类 bug 都是修一边漏一边；现在只有这一份，
    两个入口只做参数收集和结果展示。

    策略（判据 = 失败可不可逆）:
      · 发布类逐章确认新章真落地；确认不到或提交失败 → 中止整批——新建只能
        追加到书尾，跳过失败继续发会把缺口永久卡在中段，停在队尾才是无害的。
      · 存草稿保留连续 3 次熔断（草稿丢失不影响正文顺序），批末拿草稿箱对账。
      · 撞字数上限（每日或每月，措辞走 limit_label）→ 中止整批，本章与
        剩余章节全部记入补传清单。
      · 原语泄漏的意外异常（浏览器崩溃/页面被关）在循环里兜住，按不可逆
        规则处理——绝不让它穿透执行器，否则汇总与补传清单一起丢。
      · 收尾统一走 reconcile_batch_auto: 日志记成功 ≠ 平台上真有。

    cancel_check(): 返回 True 则在章节边界停下（GUI 的「停止」按钮；CLI 不传）。
        停下时剩余章节同样记入 fail_list（原因写明是取消）并计入 failed，
        口径与其余中止路径一致——补传章节号就是靠它生成的。
    progress_cb(done, total): 每章之后与各中止点回报进度（GUI 进度条；CLI 不传）。
    err_tag_fn(i): 第 i 章失败截图的文件名标签。
    返回 (success, failed, fail_list)。
    """
    success = 0
    failed = 0
    consec_fail = 0
    fail_list: list[tuple[str, str]] = []  # (章节标签, 失败原因)
    draft_owner: dict[str, tuple] = {}  # 防覆盖漏账: draftId -> (章节标签, 章号)
    claimed_nums: list[int] = []      # 日志记成功的章号，收尾与平台对账
    # 新建类模式要逐章确认新章真落地了；签名 URL 从页面自己的请求里捡。
    # 必须先主动取一条: watch 只记录「挂上之后」页面自己发的请求，而发布走
    # 接口判定成功时 SPA 未必会跳回 chapter-manage —— 那样整批都捡不到签名，
    # confirm_chapter_on_platform 每章都走 not url_holder 的放行分支，
    # 防漏章的守卫整批静默关闭。keep_ahead 一直是先 append 再跑的。
    sig_urls, detach_sig = watch_chapter_list_url(page)
    # 调用方进来时页面停在编辑器（它们用 goto+wait_for_editor_ready
    # 做登录校验），所以第一章本可以省一次导航。但下面的签名预取会把
    # 页面导到 chapter-manage，那个前提就不成立了——必须跟着改，否则
    # 第 1 章会在章节管理页上填正文：max_retries>0 时白烧一个超时再重试成功，
    # max_retries=0 时直接失败——而新建类是失败即停，整批当场中止。
    on_editor = True
    tail_vol = None        # 新章追加到的那一卷（全书最后一卷）；单卷书为 None
    known_vols: list[dict] = []
    inventory = None
    if not is_draft and (not sig_urls or directory_chapters is not None or expected_schedule is not None):
        try:
            inventory, _seed, _vols = await fetch_chapter_items(page, book_id)
            on_editor = False      # fetch_chapter_items 内部 goto 了 chapter-manage
            known_vols = list(_vols or [])
            if _vols and len(_vols) > 1:
                # 章节列表接口一次只回一卷，而签名里烘的是 chapter-manage
                # 当时看的那一卷。不指定的话，逐章确认会在卷 1 里找卷 3 的章，
                # 永远找不到 → 把发成功的章判成失败 → 中止整批。
                tail_vol = _vols[-1].get("volume_id")
                logger.info(f"  本作品 {len(_vols)} 卷，逐章确认针对末卷"
                            f"「{_vols[-1].get('volume_name') or tail_vol}」")
            if _seed:
                sig_urls.append(_seed)
                logger.info("  已预取章节列表签名，逐章确认就绪")
        except Exception as e:
            on_editor = False      # 异常也可能发生在导航之后，不能再当停在编辑器
            logger.warning(f"  预取章节列表签名失败: {e}")

    if expected_schedule is not None:
        from fanqie_ext import schedule_snapshot
        try:
            if inventory is None or schedule_snapshot(inventory, known_vols) != expected_schedule:
                raise RuntimeError("平台章节或分卷清单已变化，或无法重新读取。")
        except RuntimeError as exc:
            detach_sig()
            reason = f"{exc}已停止本轮续发，请刷新核对后再启动。"
            logger.error(reason)
            record_rest_unprocessed(fail_list, parsed, 0, len(parsed), reason=reason)
            return 0, len(parsed), fail_list

    if not is_draft and directory_chapters is not None:
        warning = (book_title_warning(inventory, directory_chapters) if inventory is not None
                   else "无法读取平台章节，不能核对目标作品，请刷新后重试。")
        if warning:
            detach_sig()
            logger.error(warning)
            record_rest_unprocessed(fail_list, parsed, 0, len(parsed), reason=warning)
            return 0, len(parsed), fail_list

    total = len(parsed)
    if err_tag_fn is None:
        err_tag_fn = str
    _progress = progress_cb or (lambda done, tot: None)

    for i in range(total):
        if cancel_check and cancel_check():
            # 与其余中止路径同款记账。取消确实不是"失败"，但这里的
            # fail_list 本质是「没做成的都在这」——log_fail_list 末尾那行压缩
            # 章节号（可直接粘回筛选框续跑）就是靠它生成的，原因文案已写明
            # 是取消。曾短暂改成"只打日志不记账"，结果 run_edit_batch 主循环
            # 与它自己的批末二次尝试对同一次点击给出两种数，是更糟的分叉。
            logger.info("用户取消，中止批次。")
            failed += record_rest_unprocessed(
                fail_list, parsed, i, total, reason="用户取消，未处理")
            break

        chapter_num, title, content = parsed[i]
        tvol = target_volumes[i] if (target_volumes and i < len(target_volumes)) else None
        num_str = f"第{chapter_num}章 " if chapter_num else ""
        vol_info = f" [卷:{tvol}]" if tvol else ""
        sched_info = f" -> {schedule[i][0]} {schedule[i][1]}" if schedule else ""
        logger.info(f"[{i+1}/{total}] {num_str}{title}{vol_info}{sched_info}")

        ok = False
        daily_limit = False
        this_draft_id = None
        try:
            if is_draft:
                ok, this_draft_id, err = await draft_one_chapter(
                    page, new_chapter_url, chapter_num, title, content,
                    max_retries=max_retries, skip_first_goto=(i == 0 and on_editor),
                    err_tag=err_tag_fn(i), target_volume=tvol)
            else:
                ok, err = await publish_one_chapter(
                    page, new_chapter_url, chapter_num, title, content,
                    schedule=schedule[i] if schedule else None,
                    use_ai=use_ai, max_retries=max_retries,
                    skip_first_goto=(i == 0 and on_editor), err_tag=err_tag_fn(i),
                    target_volume=tvol)
            if not ok:
                # 重试与失败截图都在原语里做过了，这里只记账
                fail_list.append((f"{num_str}{title}", err))
        except DailyLimitReached as e:
            # 字数额度耗尽。继续提交后续章节只会重复撞限或触发别的拦截
            # （实测续发会产生额外错误），故中止整批；本章与所有剩余章节
            # 如实记入清单。**每日**明天接着发，**每月**得等下月——所以
            # 措辞走 limit_label，别一律说成"每日"（见那里的注释）。
            lab = limit_label(e)
            logger.warning(f"  达{lab}（{e}），中止整批")
            if lab.startswith("每月"):
                logger.warning("  这是每月额度耗尽，明天再跑同样发不动；"
                               "请先核对余量够不够撑到下月（tools/remap 会算）")
            fail_list.append((f"{num_str}{title}", str(e)))
            daily_limit = True
        except Exception as e:
            # 兜底浏览器崩溃/页面被关等意外——原语正常不会漏非上限异常，但它
            # 重试间隔的 wait_for_timeout 在页面已死时就会抛，而这里原先只接
            # DailyLimitReached：异常穿透整个执行器 → 入口的外层 except →
            # **汇总与补传清单一起丢掉**。日志里 5 次
            # "上传异常: Target page, context or browser has been closed"
            # 全是这么没的账，用户根本不知道哪些章没发。
            # run_edit_batch 早有这道兜底，创建路径漏了——而创建缺章补不回原位。
            # ok 仍为 False，下面的失败分支会照常记账、按不可逆规则中止，并把
            # 剩余章记入补传清单。
            logger.error(f"  本章发生未预期异常: {e}")
            fail_list.append((f"{num_str}{title}", f"未预期异常: {e}"))

        if daily_limit:
            failed += 1
            # 中止整批：把所有剩余未处理章节如实记入清单（不是静默丢弃）。
            rest = record_rest_unprocessed(fail_list, parsed, i + 1, total,
                                           reason=f"{lab}，未处理")
            failed += rest
            if rest:
                logger.warning(f"  剩余 {rest} 章未处理（{lab}），已记入清单")
            _progress(total, total)
            break
        elif ok:
            # 新建类（定时/立即发布）必须逐章确认: 失败不可逆——章节根本
            # 不存在，而新建只能追加到书尾，中段缺口补不回原位。改内容/
            # 改排期不需要（item 还在，重来即可），存草稿也不需要。
            cnum_int = None
            if not is_draft and chapter_num is not None:
                try:
                    cnum_int = int(chapter_num)
                except (TypeError, ValueError):
                    cnum_int = None
            confirm_vol_id = tail_vol
            if cnum_int is not None and tvol:
                # 新建卷可能不在预取列表里。刷新后仍无法唯一定位时，不能改查尾卷。
                from fanqie_ext import resolve_unique_volume
                try:
                    try:
                        target = resolve_unique_volume(known_vols, tvol)
                    except ValueError:
                        _, seed, volumes = await fetch_chapter_items(page, book_id)
                        known_vols = list(volumes or [])
                        if seed:
                            sig_urls.append(seed)
                        if known_vols:
                            tail_vol = known_vols[-1].get("volume_id")
                        target = resolve_unique_volume(known_vols, tvol)
                    confirm_vol_id = target["volume_id"]
                except Exception as exc:
                    reason = f"已提交，无法确认分卷「{tvol}」，请先到后台核对再续发：{exc}"
                    logger.error(f"  {num_str}{title} {reason}")
                    fail_list.append((f"{num_str}{title}", reason))
                    failed += 1 + record_rest_unprocessed(
                        fail_list, parsed, i + 1, total, reason="前方中止，未处理")
                    _progress(total, total)
                    break
            if cnum_int is not None and not await confirm_chapter_on_platform(
                    page, sig_urls, cnum_int, volume_id=confirm_vol_id):
                logger.error(
                    f"  ✗ 提交说成功，但平台上查不到 第{cnum_int}章 —— 中止整批"
                    f"（继续发下去会把缺口永久卡在中段）")
                failed += 1
                fail_list.append((f"{num_str}{title}", "提交后平台查不到该章"))
                failed += record_rest_unprocessed(
                    fail_list, parsed, i + 1, total, reason="前方中止，未处理")
                _progress(total, total)
                break
            success += 1
            consec_fail = 0
            if cnum_int is not None:
                claimed_nums.append(cnum_int)
            elif is_draft and chapter_num is not None:
                # 草稿也记账，收尾拿草稿箱真实内容对账（不逐章确认）
                try:
                    claimed_nums.append(int(chapter_num))
                except (TypeError, ValueError):
                    pass
            # 存草稿防覆盖漏账：番茄有时把"新建章"复用到同一个进行中的草稿上，
            # 本章会覆盖上一章。若检测到 draftId 被复用，说明上一占用者其实已被
            # 覆盖、未独立保存——把它移出成功、记入补传清单（第N章号会被
            # log_fail_list 压进补传号），避免"报存成功却实际丢章"。
            if is_draft and this_draft_id:
                prev = draft_owner.get(this_draft_id)
                if prev is not None:
                    prev_label, prev_num = prev
                    logger.warning(
                        f"  ⚠ 本章复用草稿ID {this_draft_id}，"
                        f"覆盖了上一章「{prev_label.strip()}」")
                    fail_list.append(
                        (prev_label, "草稿被后续章节覆盖（平台复用草稿ID），未独立保存"))
                    success -= 1
                    failed += 1
                    # 必须同时从对账名单里摘掉：它已经在这里记过一次失败了，
                    # 而批末对账在草稿箱里同样找不到它（本来就是同一件事），
                    # 不摘就会被重复计一次 —— 成功数能被减成负的，
                    # 而 _upload_done 把 success<0 当成运行异常报「定时执行失败」。
                    if prev_num is not None and prev_num in claimed_nums:
                        claimed_nums.remove(prev_num)
                _cur_num = None
                if chapter_num is not None:
                    try:
                        _cur_num = int(chapter_num)
                    except (TypeError, ValueError):
                        _cur_num = None
                draft_owner[this_draft_id] = (f"{num_str}{title}", _cur_num)
            elif is_draft and not this_draft_id:
                logger.warning("  ⚠ 未能读取草稿ID，无法确认是否独立保存，请到草稿箱核对")
        else:
            failed += 1
            consec_fail += 1
            if not is_draft:
                # 新建类失败即停: 跳过这一章继续发，缺口就永久卡在中段了
                # （新建只能追加到书尾，补不回原位）。停在队尾无害——
                # 修好原因后按补传清单接着发即可。
                logger.error(
                    f"  发布失败且不可逆（缺章补不回原位），中止整批，"
                    f"剩余 {total - (i + 1)} 章未处理")
                failed += record_rest_unprocessed(
                    fail_list, parsed, i + 1, total, reason="前方中止，未处理")
                _progress(total, total)
                break
            if consec_fail >= 3:
                rest = total - (i + 1)
                logger.error(
                    f"连续 {consec_fail} 章原因不明失败，疑似流程异常，"
                    f"中止任务，剩余 {rest} 章未处理")
                # 与每日上限路径一致：剩余章节记入清单并计数，
                # 否则汇总"成功+失败<总数"、且补传清单缺这些章节。
                failed += record_rest_unprocessed(
                    fail_list, parsed, i + 1, total, reason="流程异常中止，未处理")
                _progress(total, total)
                break

        _progress(i + 1, total)

        if i < total - 1 and delay > 0:
            try:
                await page.wait_for_timeout(delay * 1000)
            except Exception:
                # 章节间等待时页面已死（如用户关掉浏览器窗口）：停止循环，
                # 但仍走收尾对账与汇总，保住失败清单。剩余未发章节记入清单，
                # 否则汇总漏账、补传清单缺这些章。
                failed += record_rest_unprocessed(
                    fail_list, parsed, i + 1, total, reason="页面已失效，未处理")
                break

    # 解绑请求监听：每次确认轮询都会往 sig_urls 追加一条完整签名 URL，
    # 748 章的批次会攒下几千条字符串，监听器还要对页面的每个请求做子串判断。
    # fetch_chapter_items / _wait_publish_result 都在 finally 里解绑，这里同理。
    try:
        detach_sig()
    except Exception:
        pass

    # 收尾对账：日志记成功 ≠ 平台上真有（漏 151 章的教训）
    miss = await reconcile_batch_auto(
        page, book_id, claimed_nums, fail_list, is_draft=is_draft)
    success -= len(miss)
    failed += len(miss)
    return success, failed, fail_list


async def run_edit_batch(page, matched, *, use_ai=False, max_retries=2,
                         delay=3, cancel_check=None, progress_cb=None):
    """修改内容批次的完整执行循环（含批末二次尝试）。

    曾在 CLI 和 GUI 各写一份，且各自带着对方没有的防护——CLI 的二次尝试有
    「页面死亡短路」（页面关了不再逐个 goto 刷屏），GUI 有「用户取消」记账；
    合并后两个入口都同时具备。

    策略: 修改可逆（item 还在，重来即可）→ 单章失败记清单继续，连续 3 次
    原因不明失败才熔断；「标题重复」是本地重新编号的临时冲突，留待批末二次
    尝试（此时占用旧标题的章多已更新、冲突自然解除）。

    每条中止路径（熔断 / 字数上限 / 页面已死 / 用户取消）都把剩余章记入
    fail_list 并计入 failed，口径与主循环、批末二次尝试三处一致。

    matched: [(local_idx, plat_ch, ch_num, title, content), ...]
    返回 (success, failed, skipped, fail_list)。
    """
    success = 0
    failed = 0
    skipped = 0
    consec_fail = 0
    fail_list: list[tuple[str, str]] = []  # (章节标签, 失败原因)
    dup_pending: list[tuple] = []  # "重复标题"暂存，批末二次尝试
    total = len(matched)
    _progress = progress_cb or (lambda done, tot: None)

    def _breaker_abort(i):
        """连续失败熔断: 记账剩余章并推满进度，返回失败增量。

        必须记入清单 —— 只累加 skipped 的话，这些章不会出现在 log_fail_list
        末尾那行压缩章节号里，用户就拿不到可直接粘贴续跑的补传清单
        （创建路径的每条中止分支都是这么做的）。
        """
        rest = total - (i + 1)
        logger.error(
            f"连续 {consec_fail} 章原因不明失败，疑似流程异常，"
            f"中止任务，剩余 {rest} 章未处理")
        n = record_unprocessed(
            fail_list, ((m[2], m[3]) for m in matched[i + 1:]),
            reason="流程异常中止，未处理")
        _progress(total, total)
        return n

    for i, (local_idx, plat_ch, ch_num, title, content) in enumerate(matched):
        if cancel_check and cancel_check():
            # 记账口径与批末二次尝试的取消分支保持一致（见那里）
            logger.info("用户取消，中止批次。")
            failed += record_unprocessed(
                fail_list, ((m[2], m[3]) for m in matched[i:]),
                reason="用户取消，未处理")
            break

        logger.info(f"[{i+1}/{total}] 修改第{ch_num}章 {title}")

        status = plat_ch.get("status", "")
        if "审核中" in status:
            logger.warning(f"  状态「{status}」审核中，不可编辑，跳过")
            skipped += 1
            _progress(i + 1, total)
            continue

        edit_url = plat_ch.get("editUrl")
        if not edit_url:
            # 说清「为什么改不了」。原来这句是无条件说「审核不通过的章可以改」，
            # 但能不能改还看平台有没有给「不可修改」的理由：给了理由的那一种
            # （比如完结作品）根本没有编辑入口，照原来的说法用户会一直试、
            # 每次都被跳过，死路一条。
            _reason = (plat_ch.get("cant_modify_reason") or "").strip()
            if _reason:
                logger.error(
                    f"无法获取编辑链接，跳过——这一章当前是「{plat_ch.get('status') or '未知状态'}」，"
                    f"平台给的理由是「{_reason}」。")
            else:
                logger.error(
                    f"无法获取编辑链接，跳过——这一章当前是「{plat_ch.get('status') or '未知状态'}」。"
                    "审核中的章要等审完；审核不通过且平台没给理由的章可以改，"
                    "用「修改内容」模式指定它的章号就能改。")
            skipped += 1
            _progress(i + 1, total)
            continue

        if edit_url.startswith("/"):
            edit_url = BASE_URL + edit_url

        try:
            ok, err = await edit_one_chapter(
                page, edit_url, ch_num, title, content,
                use_ai=use_ai, max_retries=max_retries)
            if ok:
                success += 1
                consec_fail = 0
            elif "重复" in err:
                # 标题在章节间搬移的临时冲突（实测: 本地重新编号后，
                # 新章先于旧章提交同名标题被拒；旧章稍后更新即释放）。
                # 留待批末二次尝试；属已识别原因，不计熔断。
                logger.info("  标题暂被其他章节占用，留待批末二次尝试")
                dup_pending.append((ch_num, title, content, edit_url))
                consec_fail = 0
            else:
                failed += 1
                fail_list.append((f"第{ch_num}章 {title}",
                                  err or "重试后仍失败(见日志/截图)"))
                consec_fail += 1
                if consec_fail >= 3:
                    failed += _breaker_abort(i)
                    break
        except DailyLimitReached as e:
            # 字数额度耗尽（每日或每月，措辞走 limit_label，别一律说成"每日"——
            # 每月耗尽时"明天接着发"是错的，见 limit_label 的注释）。继续提交
            # 后续章节只会重复撞限或触发别的拦截（实测续发产生额外错误），
            # 故中止整批；本章与所有剩余章节（含批末待二次尝试的）如实记入清单。
            lab = limit_label(e)
            logger.warning(f"  达{lab}（{e}），中止整批")
            fail_list.append((f"第{ch_num}章 {title}", str(e)))
            failed += 1
            # 剩余主循环章节 + 批末待二次尝试的章节都记为未处理。
            failed += record_unprocessed(
                fail_list, ((m[2], m[3]) for m in matched[i + 1:]),
                reason=f"{lab}，未处理")
            failed += record_unprocessed(
                fail_list, ((d[0], d[1]) for d in dup_pending),
                reason=f"{lab}，未处理")
            dup_pending = []
            rest = total - (i + 1)
            if rest:
                logger.warning(f"  剩余 {rest} 章未处理（每日字数上限），已记入清单")
            _progress(total, total)
            break
        except Exception as e:
            # edit_one_chapter 正常不会泄漏非上限异常（内部已含重试+吞错），
            # 这里兜底浏览器崩溃/页面被关等意外，按原因不明失败计入熔断，
            # 保证 save_auth/汇总仍能执行而不是整批裸抛中止。
            logger.error(f"  本章发生未预期异常: {e}")
            fail_list.append((f"第{ch_num}章 {title}", f"未预期异常: {e}"))
            failed += 1
            consec_fail += 1
            if consec_fail >= 3:
                failed += _breaker_abort(i)
                break

        _progress(i + 1, total)

        if i < total - 1 and delay > 0:
            try:
                await page.wait_for_timeout(delay * 1000)
            except Exception:
                # 章节间等待时页面已死：停止循环，仍走收尾与汇总，保住失败
                # 清单。剩余未改章节记入清单（dup_pending 由其专属循环计数）。
                failed += record_unprocessed(
                    fail_list, ((m[2], m[3]) for m in matched[i + 1:]),
                    reason="页面已失效，未处理")
                break

    # 批末二次尝试: 主循环跑完后，占用旧标题的章节多已更新、标题已释放
    if dup_pending:
        if not (cancel_check and cancel_check()):
            logger.info("")
            logger.info(f"二次尝试 {len(dup_pending)} 个标题重复的章节"
                        f"（标题搬移的临时冲突，此时多已解除）…")
        dead = False
        for k, (ch_num, title, content, edit_url) in enumerate(dup_pending):
            if cancel_check and cancel_check():
                # 中途/事前取消: 剩余章节如实计入失败清单
                for ch_num2, title2, *_ in dup_pending[k:]:
                    fail_list.append((f"第{ch_num2}章 {title2}",
                                      "标题重复(用户取消，未二次尝试)"))
                    failed += 1
                break
            if dead:
                # 页面已死，剩余条目逐个 goto 只会重复快速失败+刷屏，
                # 直接如实记失败，不再尝试
                failed += 1
                fail_list.append((f"第{ch_num}章 {title}", "页面已失效，未二次尝试"))
                continue
            logger.info(f"[二次] 修改第{ch_num}章 {title}")
            try:
                ok, err = await edit_one_chapter(
                    page, edit_url, ch_num, title, content,
                    use_ai=use_ai, max_retries=0)
                if ok:
                    success += 1
                else:
                    failed += 1
                    fail_list.append((f"第{ch_num}章 {title}",
                                      err or "标题重复，二次尝试仍失败"))
            except DailyLimitReached as e:
                # 二次尝试阶段撞字数上限（每日或每月，措辞走 limit_label）：与主循环一致，
                # 中止整批，本条与剩余二次条目如实记入清单。
                lab = limit_label(e)
                logger.warning(f"  达{lab}（{e}），中止二次尝试")
                fail_list.append((f"第{ch_num}章 {title}", str(e)))
                failed += 1
                failed += record_unprocessed(
                    fail_list, ((d[0], d[1]) for d in dup_pending[k + 1:]),
                    reason=f"{lab}，未处理")
                break
            except Exception as e:
                logger.error(f"  二次尝试异常: {e}")
                fail_list.append((f"第{ch_num}章 {title}", f"二次尝试异常: {e}"))
                failed += 1
                if page.is_closed():
                    dead = True
            if delay > 0:
                try:
                    await page.wait_for_timeout(delay * 1000)
                except Exception:
                    pass  # 页面已死也要走完计数与汇总

    return success, failed, skipped, fail_list


def apply_cli_filters(files, parsed, args):
    """对 (files, parsed) 应用 --modified-after/before 与 --chapters。

    返回 (files, parsed)；筛完为空或参数非法时打印原因并返回 None，调用方直接
    return。**upload 和 edit 都必须调它**：这两个筛选参数挂在 upload 子命令上，
    而 --edit 也走同一个子命令 —— 只在 cmd_upload 里做筛选的话，
    `upload ... --edit --chapters 5-10` 会照单全收地把平台上**每一个**匹配到的
    章节正文都覆盖掉（而正文覆盖是不可逆的），且一声不吭。
    """
    for flag, newer in (("modified_after", True), ("modified_before", False)):
        spec = getattr(args, flag, None)
        if not spec:
            continue
        ts = parse_time_spec(spec)
        if ts is None:
            logger.error(f"时间格式错误: {spec}（应为 YYYY-MM-DD 或 "
                         f"YYYY-MM-DD HH:MM）")
            return None

        def mtime_ok(f, _ts=ts, _newer=newer):
            # 云盘「仅在线」占位文件 stat 会抛 OSError，越界 mtime 会抛
            # Overflow/ValueError —— GUI 的同一段一直有这个兜底，CLI 曾经没有，
            # 一个占位文件就能让整条命令在上传前裸崩。
            try:
                return (f.stat().st_mtime >= _ts) == _newer
            except (OSError, OverflowError, ValueError):
                logger.warning(f"  跳过读不到修改时间的文件: {f.name}")
                return False

        before = len(parsed)
        pairs = [(f, p) for f, p in zip(files, parsed) if mtime_ok(f)]
        files = [f for f, _ in pairs]
        parsed = [p for _, p in pairs]
        logger.info(f"按修改日期筛选（{'晚于' if newer else '早于'} {spec}）: "
                    f"{len(parsed)}/{before} 章")
        if not parsed:
            logger.warning("筛选后没有章节，退出。")
            return None

    if getattr(args, "chapters", None):
        try:
            pairs, active = filter_by_chapter_spec(
                list(zip(files, parsed)), args.chapters, key=lambda pf: pf[1][0])
        except ValueError as e:
            logger.error(str(e))
            return None
        if active:
            before = len(parsed)
            files = [f for f, _ in pairs]
            parsed = [p for _, p in pairs]
            logger.info(f"按章节号筛选「{args.chapters}」: {len(parsed)}/{before} 章")
            if not parsed:
                logger.warning("筛选后没有章节，退出。")
                return None
    return files, parsed


def require_login_cli():
    """没登录就提示并返回 False。四个 CLI 命令原来各写一份这个判断。"""
    if AUTH_FILE.exists():
        return True
    logger.warning("请先运行 login 命令登录。")
    return False


def load_local_chapters(directory, args):
    """upload / edit 共同的开场：读配置 → 扫目录 → 解析文件。

    返回 (cfg, headless, delay, files, parsed)；任一步走不下去返回 None，
    提示已经打过了，调用方直接 return。两条命令曾各抄一份，加一种文件类型
    或改一句提示就得改两处。
    """
    cfg = load_config()
    headless = args.headless or cfg.get("headless", False)
    delay = args.delay if args.delay is not None else cfg.get(
        "delay_between_chapters", 3)
    if not directory.is_dir():
        logger.error(f"目录不存在: {directory}")
        return None
    files = get_md_files(directory)
    if not files:
        logger.warning(f"在 {directory} 及其子文件夹中没有找到 .md/.txt 文件")
        return None
    # 跳过扫描后变得无法读取的文件，保持 files/parsed 对齐
    files, parsed = parse_md_files(files)
    if not files:
        logger.warning("目录中的文件均无法读取（可能是云端离线文件或权限不足）")
        return None
    return cfg, headless, delay, files, parsed


# ---------------------------------------------------------------------------
async def cmd_books():
    if not require_login_cli():
        return

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=True)
        page = await context.new_page()

        if not await goto_with_login_retry(page, BOOK_MANAGE_URL):
            logger.error("登录状态已失效，请重新运行 login")
            await close_browser_safely(browser)
            return
        await settle_page(page)
        ready, state = await wait_book_list_ready(page)

        books = await page.evaluate(BOOKS_JS)

        logger.info("")
        if not books:
            # 原来这里只分两种情况，并且第二种直接让用户"重新运行 login"——
            # 而 issue #4 的用户明明登着录、书也建好了。空结果的原因不止一个，
            # 先把页面证据摊开，再给对应的那一句建议。
            for line in describe_book_page(state, books).split("\n"):
                logger.error(line)
            if not ready:
                logger.error("→ 页面没在 15 秒内加载完，稍后重试；"
                             "反复出现请把上面这段诊断发到 issue")
            elif state.get("ids"):
                logger.error("→ 这更像工具的选择器跟不上平台改版，"
                             "请把上面这段诊断发到 issue")
            else:
                logger.error("→ 若这个账号确实有作品，请确认它建在"
                             "「我的小说」而不是「短故事」下")
        else:
            logger.info(f"找到 {len(books)} 部作品:")
            logger.info("-" * 60)
            for i, b in enumerate(books):
                logger.info(f"  {i+1}. {b['name']}")
                logger.info(f"     ID: {b['bookId']}")
                logger.info(f"     {b['chapters']}章 | {b['words']}字 | {b['status']}")
                logger.info("")
            logger.info("-" * 60)
            logger.info("上传时使用:  python fanqie_upload.py upload <目录> --book-id <ID>")

        await save_auth(context)
        await close_browser_safely(browser)


# ---------------------------------------------------------------------------
# 命令: upload
# ---------------------------------------------------------------------------
async def cmd_upload(directory: Path, book_id: str, publish: bool, args):
    if not require_login_cli():
        return

    got = load_local_chapters(directory, args)
    if got is None:
        return
    cfg, headless, delay, files, parsed = got
    directory_chapters = parsed

    # 定时发布参数
    schedule_date = getattr(args, "schedule", None)
    schedule_time = getattr(args, "time", "08:00") or "08:00"
    per_day = getattr(args, "per_day", 1) or 1
    unique_titles = getattr(args, "unique_titles", False)
    use_ai = getattr(args, "use_ai", False)

    # 检测重复标题
    title_counts = Counter(title for _, title, _ in parsed)
    dup_titles = {t: c for t, c in title_counts.items() if c > 1}

    if dup_titles:
        logger.warning("检测到重复标题 (番茄作家不允许同名章节):")
        for t, c in dup_titles.items():
            indices = [
                i + 1 for i, (_, title, _) in enumerate(parsed) if title == t
            ]
            logger.info(f'  "{t}" × {c} 次  (第 {", ".join(map(str, indices))} 章)')

        if unique_titles:
            parsed = deduplicate_titles(parsed)
            logger.info("  -> 已自动追加章节号后缀去重")
        else:
            logger.info("  提示: 使用 --unique-titles 可自动追加章节号去重")

    got = apply_cli_filters(files, parsed, args)
    if got is None:
        return
    files, parsed = got

    # 自动接续队列: 起始日期和章号范围都由平台队列决定，不用手填。
    # 与 GUI 的「自动接续队列」勾选框对等，共用 tools/keep_ahead 的纯函数。
    schedule = None
    if getattr(args, "auto_continue", False):
        parsed, files, schedule = await _auto_continue_plan(
            book_id, parsed, files, per_day, schedule_time, headless, args)
        if not parsed:
            logger.info("本地章节都已经在平台上了，没有可接续的。")
            return
        schedule_date = schedule[0][0]

    # 计算排期（自动接续已经算好；这里只剩手填日期的情况）
    if schedule is None and schedule_date:
        try:
            datetime.strptime(schedule_date, "%Y-%m-%d")
        except ValueError:
            logger.error(f"日期格式错误: {schedule_date}  (应为 YYYY-MM-DD)")
            return
        schedule = compute_schedule(len(parsed), schedule_date, schedule_time, per_day)

    # 确定模式
    if schedule:
        validated = validate_times(schedule_time)
        eff = max(per_day, len(validated)) if validated else per_day
        mode_str = f"定时发布 (从 {schedule_date} 起, 每天 {eff} 章, {schedule_time})"
    elif publish:
        mode_str = "立即发布"
    else:
        mode_str = "存草稿"

    # 预览文件列表
    logger.info(f"找到 {len(files)} 个 MD 文件:")
    logger.info("-" * 60)
    total_words = 0
    for i, (num, title, content) in enumerate(parsed):
        wc = len(strip_md_formatting(content))
        total_words += wc
        num_str = f"第{num}章" if num else "   ?  "
        sched_str = f"  [{schedule[i][0]} {schedule[i][1]}]" if schedule else ""
        logger.info(f"  {i+1:3d}. {num_str} {title}  ({wc} 字){sched_str}")
    logger.info("-" * 60)
    logger.info(f"总计: {len(files)} 章, {total_words} 字")
    logger.info(f"目标: Book ID {book_id}")
    logger.info(f"模式: {mode_str}")
    if schedule:
        last_date = schedule[-1][0]
        total_days = (datetime.strptime(last_date, "%Y-%m-%d")
                      - datetime.strptime(schedule_date, "%Y-%m-%d")).days + 1
        logger.info(f"排期: {schedule_date} ~ {last_date} ({total_days} 天)")
    logger.info("")

    confirm = input("确认上传? (y/N): ").strip().lower()
    if confirm != "y":
        logger.info("已取消。")
        return

    # 构造新建章节 URL（直接导航即可创建，无需点按钮）
    new_chapter_url = NEW_CHAPTER_URL_TPL.format(book_id=book_id)

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()

        # 排期顺序校验（必须在写平台之前）：新章只能追加到全书末尾 ——
        # 排在已排好的章前面，读者会先看到它（2026-10-10 那次续排就是这么
        # 把 5 章排到别人前面的）。
        if schedule and not getattr(args, "auto_continue", False):
            try:
                _items, _sig, _vols = await fetch_chapter_items(page, book_id)
            except Exception as e:
                logger.warning(f"读不到平台队列，跳过排期顺序校验: {e}")
                _items = None
            if _items:
                _conf = schedule_order_conflicts(_items, new_slots=schedule)
                if _conf:
                    logger.error("这个起始日期会把发布顺序弄乱，已中止：")
                    for _ln in _conf[:6]:
                        logger.error("  " + _ln)
                    _tail = queue_tail_dt(_items)
                    if _tail:
                        logger.error(
                            f"平台队列排到 {_tail:%Y-%m-%d %H:%M} —— "
                            f"请把 --schedule 改到 "
                            f"{(_tail + timedelta(days=1)):%Y-%m-%d} 或更晚"
                            "（或用 --auto-continue 让工具自己接在队尾后）。")
                    return

        # 先验证登录态：打开新建章节页看是否能进入编辑器
        await page.goto(new_chapter_url)
        try:
            await wait_for_editor_ready(page)
        except Exception as e:
            # 不止 PWTimeout：dismiss_overlays/evaluate 等可能抛非超时错误，
            # 漏接会让异常逃出 async with、浏览器未 close 即 pw.stop → 收尾挂死
            logger.error(f"无法进入编辑器（{e}），请检查:")
            logger.info("  1. Book ID 是否正确")
            logger.info("  2. 登录状态是否有效 (重新运行 login)")
            try:
                await page.screenshot(path=str(SCRIPT_DIR / "error_navigate.png"))
            except Exception:
                pass
            await close_browser_safely(browser)
            return

        max_retries = cfg.get("max_retries", 2)
        is_draft = not publish and not schedule
        target_volumes = None
        if _auto_volume_enabled(args, cfg):
            from fanqie_ext import build_target_volumes_for_files
            target_volumes = build_target_volumes_for_files(files, directory)
        # 批次循环与收尾对账都在共用执行器里（CLI/GUI 同一份实现）；
        # 这里只保留 CLI 特有的 err_tag（失败截图按文件名命名）。
        success, failed, fail_list = await run_creation_batch(
            page, parsed, new_chapter_url, book_id=book_id,
            schedule=schedule, is_draft=is_draft, use_ai=use_ai,
            max_retries=max_retries, delay=delay,
            err_tag_fn=lambda i: f"{i}_{files[i].stem}",
            target_volumes=target_volumes, directory_chapters=directory_chapters)

        await save_auth(context)
        await close_browser_safely(browser)

        logger.info("")
        logger.info("=" * 40)
        logger.info("  上传完成!")
        logger.info(f"  成功: {success}  失败: {failed}")
        log_fail_list(fail_list)
        logger.info("=" * 40)


# ---------------------------------------------------------------------------
# 发布单章（CLI / GUI / tools 共用）
# ---------------------------------------------------------------------------
async def publish_one_chapter(page, new_chapter_url, chapter_num, title, content,
                              *, schedule=None, use_ai=False, max_retries=2,
                              skip_first_goto=False, err_tag=None, target_volume=None):
    """新建并发布单章（schedule=(日期,时间) 走定时发布，否则立即发布）。

    与 edit_one_chapter 对称的原语: 一个负责"改已有章"，一个负责"发新章"，
    CLI 上传、GUI 上传、tools/keep_ahead 续排都调这里，不各写一遍循环。

    返回 (是否成功, 最后一次错误信息)。DailyLimitReached 直接向上抛——
    本章重试无意义（字数不会变），该由上层中止整批并记录剩余章节。
    """
    # 别再抬这个次数: 翻过两份日志共 225 段重试，第 2 次救回 151 段、第 3 次
    # 救回 21 段，**没有一段活到第 4 次**（第1385章 2026-07-24 那次正是第 3 次
    # 成的）。剩下 53 段的终局原因是错别字/重复内容、浏览器已关这类确定性失败，
    # 多试 7 次只是每章白烧 5 分钟。真要调，config.json 的 max_retries 就是旋钮。
    last_err = ""
    for attempt in range(1, max_retries + 2):
        try:
            # 首章首次可复用当前页面，其余情况都要导航到干净的新建页
            if not (skip_first_goto and attempt == 1):
                await page.goto(new_chapter_url)
                await wait_for_editor_ready(page)
            if target_volume:
                from fanqie_ext import ensure_editor_volume
                await ensure_editor_volume(page, target_volume)
            await fill_chapter(page, chapter_num, title, content)
            if schedule:
                date_str, time_str = schedule
                await publish_scheduled(page, date_str, time_str, use_ai=use_ai)
                logger.info(f"  -> 定时发布 {date_str} {time_str}")
            else:
                await _navigate_to_publish_settings(page, use_ai=use_ai)
                await _submit_confirm_publish(page)
                logger.info("  -> 已发布")
            return True, ""
        except DailyLimitReached:
            raise
        except Exception as e:
            last_err = str(e)
            await after_attempt_failed(page, attempt, max_retries, e, err_tag)
    return False, last_err


async def draft_one_chapter(page, new_chapter_url, chapter_num, title, content,
                            *, max_retries=2, skip_first_goto=False, err_tag=None,
                            target_volume=None):
    """存草稿单章。返回 (是否成功, 草稿ID或None, 最后错误)。

    **同一章要连存两次**: 番茄会把连续两次"新建章存草稿"并到同一个草稿槽
    （第 2 次覆盖第 1 次后该槽才提交），只存 1 次会被下一章覆盖丢失。对同一章
    再存一次同内容，让"被覆盖的那次"就是本章自己，本章占满并提交自己的槽，
    下一章自然拿到新槽——逐章独立、不再隔章丢章（实测有效）。

    返回的草稿ID 供调用方做"槽位复用"检测: 两章拿到同一个 draftId 说明先存的
    那章已被覆盖，必须移出成功、记入补传清单，绝不"报存成功却实际丢章"。
    """
    last_err = ""
    for attempt in range(1, max_retries + 2):
        try:
            if not (skip_first_goto and attempt == 1):
                await page.goto(new_chapter_url)
                await wait_for_editor_ready(page)
            if target_volume:
                from fanqie_ext import ensure_editor_volume
                await ensure_editor_volume(page, target_volume)
            await fill_chapter(page, chapter_num, title, content)
            await save_draft(page)
            # 第二次: 占满本章自己的槽（见上）
            await page.goto(new_chapter_url)
            await wait_for_editor_ready(page)
            await fill_chapter(page, chapter_num, title, content)
            await save_draft(page)
            draft_id = _extract_draft_id(page.url)
            logger.info("  -> 已存草稿")
            return True, draft_id, ""
        except DailyLimitReached:
            raise
        except Exception as e:
            last_err = str(e)
            await after_attempt_failed(page, attempt, max_retries, e, err_tag)
    return False, None, last_err


# ---------------------------------------------------------------------------
# 修改单章（CLI 和 GUI 共用）
# ---------------------------------------------------------------------------
async def edit_one_chapter(
    page, edit_url: str, ch_num: int, title: str, content: str,
    *, use_ai: bool = False, max_retries: int = 2, set_num=None,
) -> tuple[bool, str]:
    """编辑单个已有章节（含重试；内容/限流类终局拒绝不重试）。
    返回 (是否成功, 最后一次错误信息)。

    错误信息供上层写入失败清单（真实原因优于"见日志"），并用于识别
    "重复标题"类可二次尝试的失败。

    set_num: 同时改写编辑器里的「第 __ 章」章节号。默认 None=不动（按章节号
    匹配的"修改内容"模式，号是现成的）。重排工具要把某个 item 改成另一章，
    必须连号一起改——番茄的目录顺序按 item 在卷内的位置排，章号只是标题文本。
    DailyLimitReached 不在此处捕获（本章重试无意义，字数不会变），
    直接向上抛出，由上层中止整批并记录剩余章节。
    """
    last_err = ""
    for attempt in range(1, max_retries + 2):
        try:
            await page.goto(edit_url)
            # 打开时若有「上次遗留」的旧草稿 -> "放弃"，从已发布内容开始干净重填。
            await wait_for_editor_ready(page, draft_action="放弃")
            await dismiss_edit_hint(page)
            # 只清/填标题+正文，章节号默认不动（已发布章节的号是现成的）；
            # set_num 非空时连章节号一起改写。_prepare_body 已去 md+空行。
            await clear_editor(page)
            await fill_chapter(page, set_num, title, content)
            await page.wait_for_timeout(800)
            # 关键修复：填入新内容后，番茄会把它自动存成草稿；点"下一步"时会弹
            # 「有刚刚更新的章节，是否继续编辑？」。这里必须点"继续编辑"保留我们刚填的
            # 新标题+新正文；若点"放弃"会把这次编辑整个丢掉、最终发布的还是原章节
            # （这正是"标题/正文改不动"的根因，CDP 实测确认）。
            await _navigate_to_publish_settings(
                page, use_ai=use_ai, draft_action="继续编辑")
            await _submit_confirm_publish(page)
            logger.info("  -> 已保存修改")
            return True, ""
        except DailyLimitReached:
            raise
        except Exception as e:
            last_err = str(e)
            retryable = is_retryable_publish_error(last_err)
            await after_attempt_failed(page, attempt, max_retries, e,
                                       f"edit_{ch_num}", retryable=retryable)
            if not retryable:
                break
    return False, last_err


# 时钟图标在中间列，平台没给稳定 class，只能按候选链探。
# 这条链探测和点击都要用: 分开写过两份，平台 DOM 一改就得同步改两处，
# 漏一处的表现是「探测到了选择器但点不动」——错误还会被超时掩盖。
_CLOCK_ICON_PICK_JS = (
    "cell.querySelector('svg')"
    " || cell.querySelector('i[class]')"
    " || cell.querySelector('span[class*=\"icon\"]')"
    " || cell.querySelector('button')"
    " || cell.querySelector('[role=\"button\"]')"
    " || cell.querySelector('[role=\"img\"]')")

_DETECT_CLOCK_ICON_JS = r"""() => {
        for (const row of document.querySelectorAll('tr')) {
            const cells = row.querySelectorAll('td');
            if (cells.length < 3) continue;
            for (let i = 1; i < cells.length - 1; i++) {
                const cell = cells[i];
                const el = ICON_PICK;
                if (el) {
                    const tag = el.tagName.toLowerCase();
                    const cls = el.className || '';
                    if (tag === 'svg') return 'svg';
                    if (tag === 'i' && cls) return 'i.' + cls.split(' ')[0];
                    if (cls) return tag + '.' + cls.split(' ')[0];
                    return tag;
                }
            }
        }
        return null;
    }""".replace("ICON_PICK", _CLOCK_ICON_PICK_JS)

_CLICK_CLOCK_ICON_JS = r"""(targetTitle) => {
                        for (const row of document.querySelectorAll('tr')) {
                            const cells = row.querySelectorAll('td');
                            if (cells.length < 3) continue;
                            if (cells[0].textContent.trim() !== targetTitle)
                                continue;
                            for (let i = 1; i < cells.length - 1; i++) {
                                const cell = cells[i];
                                const el = ICON_PICK;
                                if (el) { el.click(); return true; }
                            }
                            return false;
                        }
                        return false;
                    }""".replace("ICON_PICK", _CLOCK_ICON_PICK_JS)


def build_schedule_map(chapters, schedule):
    """按章配排期，返回 ({标题: (date, time)}, 同名标题列表, 排期未变的章数, 处理顺序)。

    排期和平台上现有的一模一样（date/time 都同）就不进 map：改一章就是一次
    提交，续排批次里大半章本来就原地不动，白点几百次不说，还多几百次撞
    "每日上限"toast 的机会。同名判定看全部章节（含被跳过的）：改期在管理页
    按标题找行，同名章哪怕只剩一章要改，也可能点到另一章的时钟。

    处理顺序 'asc'=旧→新、'desc'=新→旧（管理页本来的顺序）。平台按**目标日**
    累计字数设上限：一天里"旧占位还没搬走 + 新的已搬进来"就会被拒——2026-09-04
    实证，整体提前一天、新→旧处理，每天首槽章（第 12 章）全报"提交字数超出每日
    上限"，改期接口本身并不消耗当日额度。排期整体提前要先把目标日的旧占位搬走，
    即旧→新；推后则反之。
    另有**每月**一档：额度按目标月的字数算，改期不提交正文，但这一章将来在哪个月
    发布、字数就记进那个月，所以挪进排满的月会被拒。每月上限**跟着作家等级走，各
    账号不同**，代码里不预设这个数（2026-11-01 那本号：本月已累计 599,816 字仍收得进、
    下一章要到 599,890 字就被拒，即它的额度落在 60 万量级），只认平台回的原文。
    每日档靠换顺序能绕开，每月档不能——某个月要塞的字数超了就是超了，
    只能把密度降下来或换个目标月份（那本号 9 章/天让 11 月要塞 63 万字、超出自己
    额度 5%，最后 13 章被拒；12 月同样 279 章却只要 50 万字，全过）。

    CLI 与 GUI 原各抄一份这个循环，漏改一边行为就不一样。
    """
    smap, dups, unchanged, seen = {}, [], 0, set()
    earlier = later = 0
    for ch, (d, t) in zip(chapters, schedule):
        title = ch.get("title", "")
        if title in seen:
            dups.append(title)
        seen.add(title)
        old = (ch.get("date"), ch.get("time"))
        if old == (d, t):
            unchanged += 1
            continue
        smap[title] = (d, t)
        if old[0] and old[1]:
            if (d, t) < old:
                earlier += 1
            else:
                later += 1
    if earlier and later:
        # ponytail: 有提前也有推后时只能顾多数；少数方向可能撞上限、记为失败，
        # 重跑一次即可补上。真要一次到位得按方向分两轮扫。
        logger.warning(f"排期提前 {earlier} 章、推后 {later} 章，按多数方向处理；"
                       "少数方向可能撞每日上限，重跑一次即可补上")
    return smap, dups, unchanged, ("asc" if earlier > later else "desc")


def platform_current_times(src) -> dict[str, tuple[str, str]]:
    """章节标题 → 它在平台上**现在**的排期时刻。

    改期失败清单要同时说清两件事：这一章现在停在哪（平台现值）、这次想把它
    改到哪（计划目标）。2026-11-01 实测：清单里只写了计划目标，还把它标成
    「原定」，用户对着平台一看全是错的日期——平台实况是那批章仍停在 12 月中。

    两种输入都收：平台行（date/time 字符串，改期那条路拿到的）与 items
    （timer_time 时间戳，体检/修复排期那条路拿到的）。
    """
    out = {}
    for it in src or []:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        d, t = it.get("date"), it.get("time")
        if not (d and t):
            try:
                ts = int(it.get("timer_time") or 0)
            except (TypeError, ValueError):
                ts = 0
            if ts:
                dt = datetime.fromtimestamp(ts)
                d, t = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
        if d and t:
            out[title] = (str(d), str(t))
    return out


async def _flip_page(page, btn) -> bool:
    """点一个翻页控件，等表格首格变化；9 秒没变返回 False（翻页卡住/跨页首格同名）。"""
    first_cell = "() => document.querySelector('tr td')?.textContent?.trim() || ''"
    before = await page.evaluate(first_cell)
    await btn.click()
    for _ in range(30):
        await page.wait_for_timeout(300)
        cur = await page.evaluate(first_cell)
        if cur and cur != before:
            return True
    return False


async def _goto_last_page(page) -> None:
    """跳到章节表最后一页（旧→新顺序从这里倒着翻）。

    先点分页条最大的页码（DOM 抓取那段 JS 早就靠它数总页数），若分页条没有页码
    就一路点「下一页」到 disabled；单页表两者都是空操作，一次都不点。
    """
    nums = page.locator("li.arco-pagination-item", has_text=re.compile(r"^\s*\d+\s*$"))
    if await nums.count():
        last = nums.last
        if "arco-pagination-item-active" not in (await last.get_attribute("class") or ""):
            await _flip_page(page, last)
    nxt = page.locator("li.arco-pagination-item-next:not(.arco-pagination-item-disabled)")
    for _ in range(500):
        if await nxt.count() == 0 or not await _flip_page(page, nxt):
            break


async def _dismiss_resched_dialog(page) -> bool:
    """关掉残留的「修改定时」对话框，并确认它真的关了。

    Arco Modal 默认响应 Escape；只在对话框还开着时才按（没弹窗时裸按 Escape
    会关掉别的东西，见 publish_scheduled 里「绝不能再按 Escape」那段），按完要等
    「确认修改」按钮消失才算数——键盘操作不验证生效等于没做。
    """
    btn = page.locator("button", has_text="确认修改").first
    for _ in range(3):
        try:
            if not await btn.is_visible():
                return True
            await page.keyboard.press("Escape")
            await btn.wait_for(state="hidden", timeout=2000)
            return True
        except Exception:
            pass
    return False


async def reschedule_on_manage_page(
    page,
    book_id: str,
    schedule_map: dict[str, tuple[str, str]],
    *,
    max_retries: int = 2,
    delay: float = 1,
    cancel_check=None,
    progress_cb=None,
    volume_text: str = "",
    volume_texts: list[str] | None = None,
    order: str = "desc",
    current_times: dict | None = None,
) -> tuple[int, int]:
    """在章节管理页上批量修改待发布章节的定时发布设置。

    schedule_map: {章节标题: (date_str, time_str), ...}
    cancel_check: 返回 True 时中止
    progress_cb:  (done, total) 回调
    volume_text:  多卷时选择的卷名（空字符串表示不切换）
    volume_texts: 多卷索引模式时传入所有卷名列表（优先级高于 volume_text）
    order:        'desc' 新→旧（页面顺序）/ 'asc' 旧→新，取 build_schedule_map 算的
    current_times:{章节标题: (date, time), ...} 平台现值，失败清单里要说清"还在哪"
    返回 (success, failed)。
    """
    total = len(schedule_map)
    success = 0
    failed = 0
    fail_list = []                  # (章节, 原因)，末尾统一汇报
    remaining = dict(schedule_map)  # 未处理的

    chapter_manage_url = CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)
    await page.goto(chapter_manage_url)
    await settle_page(page)

    # 等待表格出现
    try:
        await page.wait_for_selector("tr td", timeout=_browser_timeout)
    except Exception:
        logger.error("章节管理页表格未加载")
        return 0, total
    if order == "asc":
        logger.info("排期整体提前：按旧→新顺序处理，先把目标日的旧占位搬走再搬新的进来")

    # 单卷 = "只有一卷"的特例，走同一条循环。这两条路曾各写一份调用，
    # 给 _reschedule_current_volume 加参数时漏改一处，单卷和多卷行为就会不一样。
    if volume_texts:
        # 卷的顺序也跟着方向走：推后（新→旧）先动最新的卷，否则旧卷搬进的目标日
        # 还被新卷的旧占位占着，一样撞每日上限；提前（旧→新）则从第一卷起
        targets = list(volume_texts) if order == "asc" else list(reversed(volume_texts))
    else:
        if volume_text:
            await select_volume(page, volume_text)
        targets = [None]

    for vi, vt in enumerate(targets):
        if not remaining:
            break
        if cancel_check and cancel_check():
            break
        if vt is not None:
            logger.info(f"切换到分卷 ({vi+1}/{len(targets)}): {vt}")
            if not await select_volume(page, vt):
                # 切换失败若不拦截，下一步会扫到当前(错误的)卷，把这一卷
                # 的章节当"未处理"统计且诊断误导——跳过本卷，留待"未处理"汇报
                logger.error(f"  切换到分卷失败，跳过本卷: {vt}")
                continue
        try:
            s, f, aborted = await _reschedule_current_volume(
                page, remaining, total,
                max_retries=max_retries, delay=delay,
                cancel_check=cancel_check, progress_cb=progress_cb,
                success_so_far=success, failed_so_far=failed, order=order,
                fail_list=fail_list, current_times=current_times)
        except Exception as e:
            # 扫描里的意外（翻页被残留弹窗挡住、浏览器被关…）不能让整批以
            # "修改排期异常"收场——那样剩余章节没人记账。停下，走下面的未处理清单。
            logger.error(f"  扫描中断: {e}，停止修改排期")
            break
        success += s
        failed += f
        if aborted:
            # 页面已死 / 对话框关不掉：换卷继续只会在同一张坏页上错改章
            break

    if remaining:
        # 和真失败记进同一份清单：log_fail_list 会把这一片同因条目折叠成一行，
        # 中止时才不会刷几百行"未处理: xxx"，把上面真正的失败原因冲出屏幕。
        failed += record_unprocessed(
            fail_list, ((None, t) for t in remaining), reason="未处理")
    # 横幅连同清单都在这里打：CLI/GUI 各抄一份的话，改一处漏一处，
    # 而且失败明细会落在"完成!"横幅上面——最该看的东西被结论盖住。
    logger.info("=" * 40)
    logger.info(f"  修改排期完成! 成功: {success}  失败: {failed}")
    log_fail_list(fail_list, fix_hint=reschedule_fail_hint(fail_list))
    logger.info("=" * 40)

    return success, failed




async def _reschedule_current_volume(
    page,
    remaining: dict[str, tuple[str, str]],
    total: int,
    *,
    max_retries: int = 2,
    delay: float = 1,
    cancel_check=None,
    progress_cb=None,
    success_so_far: int = 0,
    failed_so_far: int = 0,
    order: str = "desc",
    fail_list: list,
    current_times: dict | None = None,
) -> tuple[int, int]:
    """扫描当前卷的所有页面，处理 remaining 中匹配到的章节。

    order='asc' 时从最后一页起倒着翻、页内行也倒序，整体就是旧→新。

    会直接从 remaining 中删除已处理的条目；失败的章以 (标题, 原因+时刻) 追加进
    fail_list，由调用方连同"未处理"一起汇报。
    current_times: 章节标题 → 平台现值（失败清单里要说清"还在哪"）。
    返回本轮 (success, failed, aborted)；aborted=True 表示页面已死或残留对话框
    关不掉，调用方不该再换卷继续（换卷是 JS 点击，不会被弹窗挡住）。
    """
    success = 0
    failed = 0

    # 诊断行结构，找出时钟图标的选择器
    icon_selector = await page.evaluate(_DETECT_CLOCK_ICON_JS)
    logger.debug(f"  时钟图标元素: {icon_selector or '未检测到'}")

    if order == "asc":
        await _goto_last_page(page)

    page_num = 0
    while remaining:
        page_num += 1
        if cancel_check and cancel_check():
            logger.info("用户取消修改定时。")
            break

        # 扫描当前页所有行的标题
        page_titles = await page.evaluate(r"""() => {
            const result = [];
            for (const row of document.querySelectorAll('tr')) {
                const cells = row.querySelectorAll('td');
                if (cells.length < 3) continue;
                const title = cells[0].textContent.trim();
                if (title) result.push(title);
            }
            return result;
        }""")

        # 去重：同一标题在本页若出现多行，remaining 是按标题键的字典只能存一条，
        # 处理后会 del remaining[title]，重复迭代会在 remaining[title] 处抛 KeyError。
        matched_on_page = list(dict.fromkeys(
            t for t in page_titles if t in remaining))

        if order == "asc":
            matched_on_page = list(reversed(matched_on_page))
        for title in matched_on_page:
            if cancel_check and cancel_check():
                logger.info("用户取消修改定时。")
                break

            date_str, time_str = remaining[title]
            done_so_far = success_so_far + failed_so_far + success + failed
            logger.info(f"[{done_so_far + 1}/{total}] {title} -> {date_str} {time_str}")

            ok = False
            err = ""
            for attempt in range(1, max_retries + 2):
                try:
                    # 点击时钟图标: 在匹配行的中间列中查找可点击元素
                    clicked = await page.evaluate(_CLICK_CLOCK_ICON_JS, title)

                    if not clicked:
                        raise RuntimeError("未找到时钟图标")

                    # 等待"修改定时"对话框出现
                    confirm_btn = page.locator(
                        "button", has_text="确认修改")
                    await confirm_btn.wait_for(timeout=_browser_timeout)
                    await page.wait_for_timeout(300)

                    # 填写日期
                    date_input = page.locator(
                        "input[placeholder='请选择日期']")
                    await date_input.click()
                    await page.wait_for_timeout(200)
                    await page.keyboard.press(f"{_MOD_KEY}+a")
                    await page.keyboard.type(date_str, delay=50)
                    await page.keyboard.press("Enter")
                    await page.wait_for_timeout(500)
                    await _read_back(date_input, date_str, "日期")

                    # 填写时间（点击时间输入框会自动关闭日期面板）
                    time_input = page.locator(
                        "input[placeholder='请选择时间']")
                    await time_input.click()
                    await page.wait_for_timeout(200)
                    await page.keyboard.press(f"{_MOD_KEY}+a")
                    await page.keyboard.type(time_str, delay=50)
                    await page.keyboard.press("Enter")
                    await page.wait_for_timeout(500)
                    await _read_back(time_input, time_str, "时间")

                    # 点击"确认修改"，判定结果由 _wait_publish_result 给：接口 code 是权威信号
                    # （按钮消失本身不算成功，见那里的说明）；toast 分类失败原因
                    await confirm_btn.first.click(no_wait_after=True, timeout=_browser_timeout)
                    await _wait_publish_result(page, confirm_btn.first)

                    logger.info(f"  -> 已修改定时 {date_str} {time_str}")
                    ok = True
                    break

                except DailyLimitReached as e:
                    # 改期提交同样会被平台的**字数额度**拦下：额度按**目标月**的
                    # 字数算，这一章将来在哪个月发布、字数就记进那个月——挪进一个
                    # 排满的月就被拒。每月额度跟着作家等级走、各账号不同，所以这里
                    # 不判断额度的具体数字，只看平台回的那句上限提示。
                    # 那次 13 章被拒的目标时刻正好是 2026-11 的最后 13 个档位，
                    # 目标从 12-01 起的 4136 章全过；被拒前 11 月已累计到 599,816
                    # 字，下一章要到 599,890 字就被拒（那本账号的额度因此在 60 万
                    # 量级，换个等级就不是这个数）。
                    # 是平台对**本次提交**的拒绝，不是上一章的残留 toast——成功章在
                    # 同一个位置出现的是「修改成功」，2026-09-04 的改期也撞过
                    # 同一套额度（每日档，第3097章被拒、紧邻两章都成功）。
                    # 重试无意义，按失败记录并继续后续章节（不截图）。
                    logger.warning(f"  跳过本章（{e}）")
                    err = str(e)
                    break

                except Exception as e:
                    err = str(e)
                    if attempt <= max_retries:
                        # 关掉残留对话框再重开；关不掉也无妨——重开的仍是本章的
                        await _dismiss_resched_dialog(page)
                    await after_attempt_failed(
                        page, attempt, max_retries, e,
                        f"resched_{_safe_filename(title, 20)}")

            # 失败/跳过后对话框必须真的关了才能碰下一章：留着不关，下一章会把
            # 日期填进本章的对话框（改错章），翻页点击也会被 arco-modal-wrapper
            # 挡住超时（2026-09-04 第3079章撞上限 toast 后实证）。关不掉宁可停
            # 下：本章和后面的都留在 remaining，由调用方计入"未处理"。
            if not ok and not await _dismiss_resched_dialog(page):
                logger.error("  残留的修改定时对话框关不掉，停止扫描，剩余章节计入未处理")
                return success, failed, True

            if ok:
                success += 1
            else:
                failed += 1
                # 记在 failed += 1 的同一处：清单和「成功+失败」永远对得上，也
                # 不会跟上面"对话框关不掉"的提前 return 撞车（那条路本章留在
                # remaining，由调用方记未处理）。
                #
                # 时刻要写清是哪个时刻：date_str/time_str 是**这次计划要改到**
                # 的时刻，不是平台上"它现在停在哪"。2026-11-01 实测：清单写
                # 「原定 2026-11-29 12:01」，平台实况那批章仍停在 12-13~15
                # ——"原定"两个字把计划说成了现状，用户一看就以为平台数据错了。
                # 改成"计划改到"，并把平台现值一并带上，两个时刻不打架。
                cur = (current_times or {}).get(title)
                when = (f"（平台现为 {cur[0]} {cur[1]}，计划改到 {date_str} {time_str}）"
                        if cur else f"（计划改到 {date_str} {time_str}）")
                fail_list.append((title, f"{err or '未知错误'}{when}"))
            del remaining[title]

            if progress_cb:
                progress_cb(success_so_far + failed_so_far + success + failed, total)

            if delay > 0 and remaining:
                try:
                    await page.wait_for_timeout(int(delay * 1000))
                except Exception:
                    # 等待时页面已死（如用户关掉浏览器窗口）：立即结束本卷扫描，
                    # 保住已有计数；remaining 由调用方如实计入"未处理"
                    logger.warning("页面已失效，停止扫描，剩余章节计入未处理")
                    return success, failed, True

        # cancel_check 在内部 break 后也需要退出外层
        if cancel_check and cancel_check():
            break

        if not remaining:
            break

        # 翻页：新→旧点「下一页」，旧→新（已在最后一页起步）点「上一页」
        flip_btn = page.locator(
            "li.arco-pagination-item-prev:not(.arco-pagination-item-disabled)"
            if order == "asc" else
            "li.arco-pagination-item-next:not(.arco-pagination-item-disabled)")
        if await flip_btn.count() == 0:
            break
        if page_num >= 500:
            # 硬上限：防止异常情况下（按钮永不 disabled 等）无限翻页
            logger.warning("翻页超过 500 页，停止扫描本卷")
            break
        if not await _flip_page(page, flip_btn):
            # 9 秒内首格未变：翻页卡住（或跨页首格同名），再扫只会原地打转
            logger.warning("翻页未检测到内容变化，停止扫描本卷")
            break

    return success, failed, False


# ---------------------------------------------------------------------------
# 命令: edit (修改已有章节)
# ---------------------------------------------------------------------------
async def cmd_edit(directory: Path, book_id: str, args):
    """按章节号匹配并修改已有章节内容。"""
    if not require_login_cli():
        return

    got = load_local_chapters(directory, args)
    if got is None:
        return
    cfg, headless, delay, files, parsed = got
    directory_chapters = parsed
    # 与 upload 同一套筛选: --edit 挂在 upload 子命令下，两条路必须都筛，
    # 否则 `--edit --chapters 5-10` 会把平台上每一个匹配章的正文都覆盖掉。
    got = apply_cli_filters(files, parsed, args)
    if got is None:
        return
    files, parsed = got
    unique_titles = getattr(args, "unique_titles", False)
    use_ai = getattr(args, "use_ai", False)
    if unique_titles:
        parsed = deduplicate_titles(parsed)

    # 获取平台章节列表
    logger.info("正在获取平台章节列表...")
    chapter_manage_url = CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()

        await page.goto(chapter_manage_url)
        await settle_page(page)

        platform_chapters = await extract_chapters_from_page(page, book_id)

        if not platform_chapters:
            logger.warning("未在平台找到章节。请检查 Book ID 和登录状态。")
            await close_browser_safely(browser)
            return

        logger.info(f"平台共有 {len(platform_chapters)} 个章节。")

        # 匹配
        matched, unmatched = match_chapters(parsed, platform_chapters)

        if not matched:
            logger.warning("没有匹配到任何章节！请检查本地文件是否包含章节号。")
            await close_browser_safely(browser)
            return

        # 预览
        logger.info(f"匹配到 {len(matched)} 个章节:")
        logger.info("-" * 60)
        total_words = 0
        for local_idx, plat_ch, ch_num, title, content in matched:
            wc = len(strip_md_formatting(content))
            total_words += wc
            logger.info(f"  第{ch_num}章 {title} ({wc}字) -> {plat_ch['title']}")
        logger.info("-" * 60)
        logger.info(f"总计: {len(matched)} 章, {total_words} 字")

        if unmatched:
            logger.warning(f"未匹配 (跳过) {len(unmatched)} 个本地文件:")
            for local_idx, ch_num, title in unmatched:
                reason = "无章节号" if ch_num is None else "平台无此章"
                logger.info(f"  {title} ({reason})")

        logger.info("")
        warning = book_title_warning(platform_chapters, directory_chapters)
        if warning:
            logger.warning(warning)
            if input("若确实在批量改名，请输入目标作品 ID 继续，否则回车取消：").strip() != str(book_id):
                await close_browser_safely(browser)
                return
        confirm = input("确认修改? (y/N): ").strip().lower()
        if confirm != "y":
            logger.info("已取消。")
            await close_browser_safely(browser)
            return

        # 批次循环（含批末二次尝试）在共用执行器里——CLI/GUI 同一份实现。
        success, failed, skipped, fail_list = await run_edit_batch(
            page, matched, use_ai=use_ai,
            max_retries=cfg.get("max_retries", 2), delay=delay)

        await save_auth(context)
        await close_browser_safely(browser)

        logger.info("")
        logger.info("=" * 40)
        logger.info(batch_summary_line(success, failed, skipped))
        log_fail_list(fail_list)
        logger.info("=" * 40)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
async def _auto_continue_plan(book_id, parsed, files, per_day, pub_time,
                              headless, args=None):
    """按平台队列自动决定"发哪几章、从哪一刻起"。返回 (parsed, files, schedule)。

    schedule 由 keep_ahead.schedule_after 接着队尾的**时刻**排：先填满队尾那天
    剩下的槽位再往后，不再整天跳到次日（2026-09-03 中止在 02-16 07:01，
    老逻辑会让 02-16 永远只有 2/6 章）。

    只取平台最大章号之后的章——中段缺口靠"发上去"补不回原位（新建只能追加到
    书尾），那是 remap 的活，这里只提醒不碰。
    """
    mod = _load_tool_module("keep_ahead")
    num2path = {}
    for (num, _t, _c) in parsed:
        if num is None:
            continue
        try:
            num2path[int(num)] = True
        except (TypeError, ValueError):
            pass
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            items, _sig, _vols = await fetch_chapter_items(page, book_id)
        finally:
            await close_browser_safely(browser)
    days_ahead = getattr(args, "days_ahead", None)
    nums, start, _days, tail, gaps = mod.plan_refill(
        items, num2path, all_remaining=days_ahead is None,
        days_ahead=days_ahead or 0, per_day=max(1, per_day))
    mode = ("全部补齐" if days_ahead is None
            else f"只排到 {days_ahead} 天后")
    tail_dt = queue_tail_dt(items)
    if gaps:
        logger.warning(mid_gap_headline(gaps) + "，请用 remap 子命令处理")
    # 排期本身有错（位置在后面却排在更早的时刻 / 两章占同一时刻）时必须说：
    # 续排只能保证**新章**排在队尾之后，已经排错的那几章它救不了。
    _qs = queue_state(items)
    if _qs["inverted"] or _qs["clash"]:
        logger.warning(schedule_order_warning(
            len(_qs["inverted"]), len(_qs["clash"])))
    keep = set(nums)
    kept = [(p_, f_) for p_, f_ in zip(parsed, files)
            if p_[0] is not None and str(p_[0]).isdigit() and int(p_[0]) in keep]
    if not kept:
        return [], [], None
    schedule = mod.schedule_after(tail_dt, len(kept), pub_time, per_day)
    tail_s = tail_dt.strftime("%Y-%m-%d %H:%M") if tail_dt else "空"
    # 队尾时刻和末章**分开报**：两者重合时只报一次；不重合（排期错乱）时
    # 都报出来 —— 只报一个会让用户以为队列没问题（2026-10-31 用户反馈：
    # 标签写着第5191章，平台上实际有5196章）。
    last = _qs["last"]
    last_s = (f"（末章 {last['title'][:20]}）" if last else "")
    logger.info(f"自动接续（{mode}）: 平台队列排到 {tail_s}{last_s}，"
                f"从 {schedule[0][0]} {schedule[0][1]} 起接着排")
    logger.info(f"自动接续: 本次发 {len(kept)} 章，第{nums[0]}~{nums[-1]}章")
    return [k[0] for k in kept], [k[1] for k in kept], schedule


_TOOL_CACHE: dict = {}


def tool_module_path(name: str) -> Path:
    """定位 tools/<name>/<name>.py。

    便携包会把 tools/ 再拷一份到 exe 旁边：工具的 --daily 日志写在
    Path(__file__).parent / "logs"，若只从 _internal 加载，日志会掉进
    依赖目录，用户找不到。exe 旁边那份优先。
    """
    for root in (SCRIPT_DIR, RESOURCE_DIR):
        path = root / "tools" / name / f"{name}.py"
        if path.is_file():
            return path
    return SCRIPT_DIR / "tools" / name / f"{name}.py"


def frozen_cli_executable() -> Path:
    """窗口版 exe 旁边的控制台入口。"""
    suffix = ".exe" if sys.platform == "win32" else ""
    return SCRIPT_DIR / (FROZEN_CLI_STEM + suffix)


def runtime_executable() -> str:
    """拉起子进程时用的可执行文件。

    源码运行就是当前 Python。冻结后 GUI 是无窗口子系统，stdout 默认是
    None，必须改走 fanqie-cli.exe，管道才能收到重排进度。
    """
    if is_frozen():
        cli = frozen_cli_executable()
        if cli.is_file():
            return str(cli)
        return sys.executable
    return sys.executable


def tool_subprocess_argv(name: str) -> list:
    """GUI 拉起重排等长任务时用的命令前缀。

    源码：python -u tools/<name>/<name>.py（-u 关掉管道块缓冲，进度才能实时到）。
    冻结：没有独立解释器，改走同一套 CLI 子命令；无缓冲改靠环境变量
    PYTHONUNBUFFERED=1（argparse 不认 -u）。
    """
    if is_frozen():
        cmd = _TOOL_CLI_CMD.get(name, name)
        return [runtime_executable(), cmd]
    return [sys.executable, "-u", str(tool_module_path(name))]


def playwright_install_argv() -> list:
    """一键补装 Chromium 的命令。冻结后 python -m playwright 不存在。"""
    if is_frozen():
        return [runtime_executable(), INSTALL_BROWSER_FLAG]
    return [sys.executable, "-m", "playwright", "install", "chromium"]


def subprocess_kwargs() -> dict:
    """Windows 冻结运行时隐藏子进程的黑窗口。

    不设 CREATE_NO_WINDOW 的话，点「章节重排」会闪一个控制台，
    便携包用户会以为程序在报错。
    """
    if sys.platform == "win32" and is_frozen():
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW",
                                        0x08000000)}
    return {}


def install_playwright_chromium() -> int:
    """给冻结后的 --install-browser 用：走 Playwright 自己的安装入口。"""
    import runpy
    old = sys.argv
    try:
        sys.argv = ["playwright", "install", "chromium"]
        runpy.run_module("playwright", run_name="__main__")
        return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    finally:
        sys.argv = old


def _load_tool_module(name):
    """按路径加载 tools/<name>/<name>.py，同名只加载一次。

    这些能力最初是救火脚本，后来转正；主 CLI 通过子命令统一暴露它们，
    实现仍留在各自模块里（一份实现，两个入口）。

    必须缓存: 每次 exec_module 都会重新跑一遍模块顶层，其中包含
    sys.path.insert(0, ROOT) —— GUI 每次「自动接续」上传都会加载一次
    keep_ahead，一场长会话下来 sys.path 里堆几十条重复项，拖慢之后所有 import。
    """
    if name in _TOOL_CACHE:
        return _TOOL_CACHE[name]
    import importlib.util
    path = tool_module_path(name)
    spec = importlib.util.spec_from_file_location(f"_tool_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _TOOL_CACHE[name] = mod
    return mod


def _run_tool_cmd(name, args, *, force_readonly=False):
    """把子命令的参数原样转交给对应工具模块，外壳走共用的 run_unattended。

    force_readonly: 只读子命令（audit）用——不让 --daily 把 run 置成 True。
    """
    mod = _load_tool_module(name)
    # 工具模块内部会读取各项 args 字段；子命令若参数较少（如 audit 只有
    # --daily/--book-id 等），工具照读不误就会直接抛 AttributeError
    # ('Namespace' object has no attribute 'include_published' 等）。
    # 2026-10-31 实测导致 audit --daily 烟雾报警器每晚崩溃。这里补齐默认值，
    # 保证任何子命令转交时字段完备（见 tests/test_remap_cycles.py 守卫）。
    for field, default in (("run", False), ("only", None), ("range", None),
                           ("limit", None), ("safety_minutes", 60),
                           ("daily", False), ("headless", False),
                           ("show_browser", False), ("use_ai", False),
                           ("audit", False), ("force", False),
                           ("buffer_chapter", None), ("buffer_file", None),
                           ("no_buffer", False), ("include_published", False),
                           ("book_id", None), ("content_dir", None)):
        if not hasattr(args, field):
            setattr(args, field, default)
    run_unattended(mod.main_async, args, log_dir=mod.LOG_DIR, name=name,
                   readonly=force_readonly)


async def cmd_reschedule_cli(args):
    """批量改排期（CLI）。GUI 一直有这功能，CLI 之前是缺的。"""
    if not require_login_cli():
        return
    cfg = load_config()
    headless = args.headless or cfg.get("headless", False)
    fix = bool(getattr(args, "fix_schedule", False))
    validated = validate_times(args.time)
    if not validated:
        logger.error(f"发布时间格式错误: {args.time}")
        return
    if not fix:
        if not getattr(args, "schedule", None):
            logger.error("请用 --schedule 指定起始日期，或加 --fix-schedule 自动修复排期")
            return
        try:
            datetime.strptime(args.schedule, "%Y-%m-%d")
        except ValueError:
            logger.error(f"日期格式错误: {args.schedule}（应为 YYYY-MM-DD）")
            return
    per_day = max(1, args.per_day)
    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            url = CHAPTER_MANAGE_URL_TPL.format(book_id=args.book_id)
            if not await goto_with_login_retry(page, url):
                logger.error("被重定向到登录页，登录状态可能已失效（请重新运行 login）")
                return
            await settle_page(page)

            # 多卷: --all-volumes 逐卷合并，否则只排当前卷
            vol_texts = None
            if args.all_volumes:
                vol_info = await detect_volumes(page)
                if vol_info.get("hasVolumes"):
                    vol_texts = [v["text"] if isinstance(v, dict) else v
                                 for v in vol_info.get("volumes", [])] or None

            all_chapters = []
            if vol_texts:
                for vt in vol_texts:
                    await select_volume(page, vt)
                    chs = await extract_chapters_from_page(page, args.book_id)
                    all_chapters.extend(chs)
            else:
                all_chapters = await extract_chapters_from_page(
                    page, args.book_id)

            # 只有「待发布」能改排期；顺序与 GUI 一致（列表是倒序展示的）
            pending = [ch for ch in reversed(all_chapters)
                       if "待发布" in ch.get("status", "")]
            if not pending:
                if fix:
                    logger.info("没有未公开的章节，没有排期可改。")
                else:
                    logger.warning("这部作品里没有「待发布」状态的章节，"
                                   "已发布的章节不能再改排期。")
                return

            if fix:
                # 一键修复：把排在别人前面的那几章挪到队列末尾之后。
                # 挪的是「从第一个错排的位置到末尾」的一整段 —— 挪走一章，它
                # 后面的章就变成「排在它前面」了。
                _items = rows_to_items(all_chapters)
                plan, lines = schedule_repair_plan(
                    _items, pub_time=args.time, per_day=per_day)
                if not plan:
                    logger.info(SCHEDULE_ORDER_CLEAN_LINE)
                    return
                for _ln in lines:
                    logger.info(_ln)
                schedule_map = {title: (d, t) for _pos, title, d, t in plan}
                unchanged = 0
                order = "desc"      # 整体推后 → 新→旧处理（见 build_schedule_map）
            else:
                schedule = compute_schedule(
                    len(pending), args.schedule, args.time, per_day)
                schedule_map, dups, unchanged, order = build_schedule_map(pending, schedule)
                if dups:
                    # 排期按标题匹配行，同名会互相覆盖、排错章 —— 无人值守下直接中止
                    logger.error(
                        "存在同名章节: " + "、".join(dict.fromkeys(dups))
                        + " —— 排期按标题匹配，同名会错配，已中止。"
                          "请先在平台修改章节标题后再试。")
                    return

                if not schedule_map:
                    logger.info(f"待发布章节 {len(pending)} 个，排期与平台现有一致，无需修改。")
                    return

                # 改完之后「读者的阅读顺序 = 目录顺序」还成不成立？
                # 位置不动（位置=章号是对的），动的是时刻 —— 时刻一倒，读者就会
                # 先看到后面那章（2026-10-31 实测全书有 5 处这样的错位）。
                _items = rows_to_items(all_chapters)
                _changes = {}
                for _ch, (_d, _t) in zip(pending, schedule):
                    _pos = _ch.get("pos")
                    if isinstance(_pos, int) and not isinstance(_pos, bool):
                        _changes[_pos] = slot_timestamp(_d, _t)
                _conf = schedule_order_conflicts(_items, changes=_changes)
                if _conf:
                    logger.error("这样改会把发布顺序弄乱，已中止：")
                    for _ln in _conf[:6]:
                        logger.error("  " + _ln)
                    logger.error("把起始日期往后挪到队尾之后即可"
                                 "（队尾时刻见 audit 报告）。")
                    return

                logger.info(f"待发布章节 {len(pending)} 个，"
                            f"排期 {schedule[0][0]} ~ {schedule[-1][0]}"
                            + (f"，其中 {unchanged} 章排期未变、跳过" if unchanged else ""))
            ok, bad = await reschedule_on_manage_page(
                page, args.book_id, schedule_map,
                max_retries=cfg.get("max_retries", 2),
                delay=cfg.get("delay_between_chapters", 3),
                volume_texts=vol_texts, order=order,
                current_times=platform_current_times(all_chapters))
        finally:
            await save_auth(context)
            await close_browser_safely(browser)


# 子命令间重复出现的参数说明。写成常量而不是各处手打: 原来有 12 个参数干脆
# 没写 help（用户 -h 看到的是一片空白），写了的几处措辞还各不相同。
_H_BOOK_ID = "目标作品 ID（默认取上次 GUI 选的）"
_H_CONTENT_DIR = "本地章节目录（默认取 config.json 的 chapters_dir）"
_H_HEADLESS = "无头模式（不显示浏览器窗口）"
_H_SHOW_BROWSER = "强制显示浏览器窗口（覆盖 config.json 的 headless）"
# 下面这批是**主 CLI 与独立工具**共用的同一批选项。工具自己的 argparse 里
# 也写了一份同样的说明，两边漂过不止一次（--daily 一边说「写日志」、一边说
# 「输出写 tools/remap/logs/」；--book-id 一边说「目标作品 ID」、一边说
# 「覆盖 book_id」）。用户对照 `fanqie_upload.py remap -h` 和
# `tools/remap/remap.py -h` 会看到两套说法 —— 现在只留一份。
_H_RUN_WRITE = "真的写入（不加只预览）"
_H_RUN_DELETE = "真的删除（不加只预览）"
_H_LIMIT_RW = "本次最多改多少个"
_H_LIMIT_DEL = "本次最多删多少条"
_H_FORCE = "安全检查不通过也照删（会丢内容，慎用）"
_H_SAFETY_MINUTES = "跳过多少分钟内就要发布的章（默认 60）"
_H_NO_BUFFER = ("不自动解闭环：闭环整环跳过并报出来。"
                "默认会自动用本地未发布章节的真实正文解开闭环"
                "（换位期间那个位置的读者会短暂看到该章正文）")
_H_BUFFER_FILE = "闭环用指定真实文本文件做缓冲（正文按平台口径≥1000字）"
_H_DAILY = "无人值守日常跑：等于 --run --headless，写日志、需人工时弹窗"
_H_SELF_CHECK = "只跑自检，不联网"
_H_USE_AI = "改写内容时申报「使用 AI 创作」"
# remap 自己的选项：主 CLI 与工具都暴露，也都在两处各写了一遍（措辞已经漂过：
# --only 一边说「只改指定位置（全书位置）」一边说「…多卷已折算；灰度用」）。
_H_ONLY = "只改指定位置（全书位置，多卷已折算；灰度用）"
_H_RANGE = "只改位置区间（全书位置），如 709-800"
_H_INCLUDE_PUBLISHED = ("把已公开的章也纳入改写（用于修已发布段的顺序错位）。"
                        "平台允许改已发布章，但内容会重新过审、读者可能收到"
                        "更新 —— 务必先看 dry-run")
_H_BUFFER_CHAPTER = ("闭环用本地未发布章节的真实正文做缓冲；"
                     "auto=取平台末尾之后的未发布章号")


def add_common_tool_args(ap):
    """给工具的 argparse 加上三个工具都有的选项。

    为什么抽出来：remap 与 keep_ahead 的 argparse 里有 6 行一模一样的
    （选项名 + 共享文案常量）。逐字重复会撞上 test_no_duplicate_logic 的
    「复制粘贴不得超过 2 组」，而且多写一遍就多漂一遍 —— 三个工具的 -h
    说明要是对不上，用户对照着看就懵了。
    """
    ap.add_argument("--book-id", type=str, help=_H_BOOK_ID)
    ap.add_argument("--content-dir", type=str, help=_H_CONTENT_DIR)
    ap.add_argument("--headless", action="store_true", help=_H_HEADLESS)


def _add_auto_volume_option(parser):
    parser.add_argument(
        "--auto-volume", action=argparse.BooleanOptionalAction,
        help="按子文件夹自动建卷/切卷（默认关闭，未指定时沿用配置）",
    )


def _auto_volume_enabled(args, cfg):
    override = getattr(args, "auto_volume", None)
    if override is not None:
        return override
    return cfg.get("auto_volume", DEFAULT_CONFIG["auto_volume"]) is True


def main():
    parser = argparse.ArgumentParser(
        description="番茄作家 MD 批量上传工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  %(prog)s login                               登录番茄作家
  %(prog)s books                               列出你的作品
  %(prog)s upload ./chapters --book-id 12345   上传章节(存草稿)
  %(prog)s upload ./chapters --book-id 12345 --publish  上传并发布

定时发布:
  %(prog)s upload ./chapters --book-id 12345 --schedule 2026-09-01
      从 3/14 起每天 1 章, 默认 08:00 发布

  %(prog)s upload ./chapters --book-id 12345 --schedule 2026-09-01 --per-day 3
      从 3/14 起每天 3 章

修改已有章节:
  %(prog)s upload ./chapters --book-id 12345 --edit
      按章节号匹配并修改已有章节内容
        """,
    )
    sub = parser.add_subparsers(dest="command")

    # login
    sub.add_parser("login", help="登录番茄作家并保存会话")

    # books
    sub.add_parser("books", help="列出你的作品及 Book ID")

    # upload
    up = sub.add_parser("upload", help="批量上传 MD 文件到指定作品")
    up.add_argument("directory", help="MD 文件所在目录")
    up.add_argument("--book-id", required=True, help="目标作品 ID")
    up.add_argument("--publish", action="store_true", help="直接发布 (默认仅存草稿)")
    up.add_argument("--headless", action="store_true", help="无头模式 (不显示浏览器)")
    up.add_argument(
        "--delay", type=int, default=None, help="章节间等待秒数 (默认 3)"
    )
    up.add_argument(
        "--schedule", metavar="DATE",
        help="定时发布起始日期, 格式 YYYY-MM-DD；排到过去的日期平台可能拒绝",
    )
    up.add_argument(
        "--time", default="08:00",
        help="定时发布时间, 如 08:00 或 08:00,12:00,20:00 (多时间逗号分隔)",
    )
    up.add_argument(
        "--per-day", type=int, default=1,
        help="每天发布章数 (默认 1)",
    )
    up.add_argument(
        "--modified-after", metavar="TIME",
        help="只操作在此时间之后修改过的文件，"
             "格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM（与 GUI「按修改日期筛选」一致）",
    )
    up.add_argument(
        "--modified-before", metavar="TIME",
        help="只操作在此时间之前修改过的文件",
    )
    up.add_argument(
        "--chapters", metavar="SPEC",
        help="按章节号筛选。30=只第30章（GUI 那边数字总跟着 ≤/≥ 下拉框，"
             "要阈值请写 ≥30 / ≤30）；也支持 5-10 / 1,3,5-10 / <30 / >30。"
             "批量失败后清单给的章节号（如 79-114）可原样粘到这里补传",
    )
    up.add_argument(
        "--auto-continue", action="store_true",
        help="自动接续队列: 起始日期和章号范围都按平台队列自动算"
             "（只发平台最大章号之后的章，中段缺口交给 remap）",
    )
    up.add_argument(
        "--days-ahead", type=int, metavar="N",
        help="配合 --auto-continue: 只排到 N 天后（今天+N 天），"
             "而不是把本地剩下的全排上去。排得近，想改剧情时好改；也留着断更保护",
    )
    up.add_argument(
        "--unique-titles", action="store_true",
        help="自动给重复标题追加章节号后缀 (如 '选择' -> '选择（39）')",
    )
    _add_auto_volume_option(up)
    up.add_argument(
        "--use-ai", action="store_true",
        help="发布时选择使用AI (默认不使用)",
    )
    up.add_argument(
        "--edit", action="store_true",
        help="修改已有章节 (按章节号匹配, 不可与 --publish/--schedule 同时使用)",
    )

    # remap: 章节重排（按位置重装内容，消掉中段缺口；默认只动未公开段）
    rm = sub.add_parser("remap",
                        help="章节重排：按位置重装内容（位置 i 装第 i 章），消掉中段缺口"
                             "（--include-published 可连已发布段一起修）")
    rm.add_argument("--book-id", help=_H_BOOK_ID)
    rm.add_argument("--content-dir", help=_H_CONTENT_DIR)
    rm.add_argument("--run", action="store_true", help=_H_RUN_WRITE)
    rm.add_argument("--only", type=int, help=_H_ONLY)
    rm.add_argument("--range", help=_H_RANGE)
    rm.add_argument("--limit", type=int, help=_H_LIMIT_RW)
    rm.add_argument("--include-published", action="store_true",
                    help=_H_INCLUDE_PUBLISHED)
    rmg = rm.add_mutually_exclusive_group()
    rmg.add_argument("--buffer-chapter", metavar="N|auto",
                     help=_H_BUFFER_CHAPTER)
    rmg.add_argument("--buffer-file", metavar="PATH", help=_H_BUFFER_FILE)
    rm.add_argument("--no-buffer", action="store_true", help=_H_NO_BUFFER)
    rm.add_argument("--safety-minutes", type=int, default=60,
                    help=_H_SAFETY_MINUTES)
    rm.add_argument("--daily", action="store_true", help=_H_DAILY)
    rm.add_argument("--headless", action="store_true", help=_H_HEADLESS)
    rm.add_argument("--show-browser", action="store_true", help=_H_SHOW_BROWSER)
    rm.add_argument("--use-ai", action="store_true", help=_H_USE_AI)

    # audit: 缺口体检（remap 的只读模式，单独给个名字更好找）
    ad = sub.add_parser("audit", help="缺口体检：按「谁能修」分段报告，只读")
    ad.add_argument("--book-id", help=_H_BOOK_ID)
    ad.add_argument("--content-dir", help=_H_CONTENT_DIR)
    ad.add_argument("--headless", action="store_true", help=_H_HEADLESS)
    ad.add_argument("--show-browser", action="store_true", help=_H_SHOW_BROWSER)
    ad.add_argument("--daily", action="store_true",
                    help="无人值守日常体检：写日志，发现错位或余量告急时弹窗"
                         "（只读，不改任何东西——适合挂计划任务当烟雾报警器）")

    # clean-drafts: 清空草稿箱
    cd = sub.add_parser("clean-drafts", help="清空草稿箱（带本地源文件安全检查）")
    cd.add_argument("--book-id", help=_H_BOOK_ID)
    cd.add_argument("--content-dir", help=_H_CONTENT_DIR + "，用于安全检查")
    cd.add_argument("--run", action="store_true", help=_H_RUN_DELETE)
    cd.add_argument("--limit", type=int, help=_H_LIMIT_DEL)
    cd.add_argument("--force", action="store_true", help=_H_FORCE)
    cd.add_argument("--headless", action="store_true", help=_H_HEADLESS)
    cd.add_argument("--show-browser", action="store_true", help=_H_SHOW_BROWSER)

    # reschedule: 批量改排期（GUI 一直有，CLI 之前缺）
    rs = sub.add_parser("reschedule", help="批量修改待发布章节的排期")
    rs.add_argument("--book-id", required=True, help="目标作品 ID")
    rs.add_argument("--schedule", metavar="DATE",
                    help="起始日期 YYYY-MM-DD（--fix-schedule 时不用填）")
    rs.add_argument("--time", default="08:00",
                    help="发布时间，多个逗号分隔，如 08:00,12:00,20:00")
    rs.add_argument("--per-day", type=int, default=1, help="每天章数")
    rs.add_argument("--fix-schedule", action="store_true",
                    help="一键修复排期：把「排在别人前面」的那几章挪到队列末尾之后"
                         "（只改发布时间，位置/章号/正文都不动）")
    rs.add_argument("--headless", action="store_true", help=_H_HEADLESS)
    rs.add_argument("--all-volumes", action="store_true",
                    help="合并所有卷一起排（不加则只排当前卷）")

    # create-volumes: 预览所有缺卷，每次只建一个
    cv = sub.add_parser("create-volumes", help="预览缺失分卷，每次只新建第一个缺卷")
    cv.add_argument("--book-id", required=True, help="目标作品 ID")
    cv.add_argument("--dir", dest="content_dir", help="本地章节根目录（自动扫描子文件夹提取卷名）")
    cv.add_argument("--names", help="手动指定分卷名，多个用逗号分隔（如 争命,魔心,烛照）")
    cv.add_argument("--run", action="store_true", help="仅新建第一个缺卷（不加则仅预览）")
    cv.add_argument("--headless", action="store_true", help=_H_HEADLESS)

    # delete-chapters: 按章节号范围倒序批量删除章节
    dc = sub.add_parser("delete-chapters", help="按章节号范围倒序批量删除平台章节（默认仅预览）")
    dc.add_argument("--book-id", required=True, help="目标作品 ID")
    dc.add_argument("--chapters", required=True, metavar="SPEC",
                    help="要删除的章节号范围，如 96-188 或 180,185-188")
    dc.add_argument("--volume", help="仅删除指定分卷内的匹配章节（可选，如 第一卷：争命 或 争命）")
    dc.add_argument("--delay", type=float, default=1.2, help="每删一章后的等待秒数（默认 1.2）")
    dc.add_argument("--run", action="store_true", help="真正执行删除（不可恢复；不加则仅预览）")
    dc.add_argument("--headless", action="store_true", help=_H_HEADLESS)

    # local-schedule: 未签约作品本地循环定时发布（不依赖平台定时发布开关）
    ls = sub.add_parser(
        "local-schedule",
        help="未签约作品本地循环定时发布（按本机时间点每日自动接续立即发布）",
    )
    ls.add_argument("directory", help="章节文件夹路径")
    ls.add_argument("--book-id", required=True, help="目标作品 ID")
    ls.add_argument("--times", default="08:00,20:00",
                    help="每日触发时间点，多个逗号分隔，如 08:00 或 08:00,20:00")
    ls.add_argument("--per-run", default=DEFAULT_CONFIG["timer_batch_size"],
                    help=f"每次到点自动接续发布的章数（{PER_DAY_MIN}–{PER_DAY_MAX}）")
    ls.add_argument("--use-ai", action="store_true",
                    help="勾选「稿件使用了 AI 创作」")
    _add_auto_volume_option(ls)
    ls.add_argument("--delay", type=int, default=None,
                    help="章节间等待秒数（默认读取 config.json）")
    ls.add_argument("--once", action="store_true",
                    help="立即执行一轮自动接续发布后退出（不进入循环等待）")
    ls.add_argument("--dry-run", action="store_true",
                    help="仅预览平台当前末章与下一轮待发章节，不实际发布")
    ls.add_argument("--headless", action="store_true", help=_H_HEADLESS)

    args = parser.parse_args()
    try:
        if args.command in ("local-schedule", "upload"):
            args.directory = require_chapter_dir(args.directory)
        if args.command == "local-schedule":
            args.per_run = daily_batch_size(args.per_run)
    except ValueError as exc:
        parser.error(str(exc))
    setup_logging(LOG_FILE)

    if args.command == "login":
        asyncio.run(cmd_login())
    elif args.command == "books":
        asyncio.run(cmd_books())
    elif args.command == "upload":
        if getattr(args, "edit", False):
            if getattr(args, "publish", False) or getattr(args, "schedule", None):
                parser.error("--edit 不可与 --publish 或 --schedule 同时使用")
            asyncio.run(cmd_edit(args.directory, args.book_id, args))
        else:
            asyncio.run(
                cmd_upload(args.directory, args.book_id, args.publish, args)
            )
    elif args.command == "remap":
        _run_tool_cmd("remap", args)
    elif args.command == "audit":
        # audit 是只读的：--daily 只要日志+告警，绝不能像别的工具那样被置成
        # run=True（那会变成真改写）。所以这里显式钉死 run=False。
        args.audit = True
        args.run = False
        _run_tool_cmd("remap", args, force_readonly=True)
    elif args.command == "clean-drafts":
        _run_tool_cmd("clean_drafts", args)
    elif args.command == "reschedule":
        asyncio.run(cmd_reschedule_cli(args))
    elif args.command == "create-volumes":
        try:
            asyncio.run(cmd_create_volumes_cli(args))
        except (ValueError, RuntimeError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.command == "delete-chapters":
        asyncio.run(cmd_delete_chapters_cli(args))
    elif args.command == "local-schedule":
        try:
            asyncio.run(cmd_local_schedule_cli(args))
        except ValueError as exc:
            parser.error(str(exc))
        except RuntimeError as exc:
            parser.exit(1, f"{exc}\n")
    else:
        parser.print_help()


async def cmd_local_schedule_cli(args):
    """CLI 子命令: 未签约作品本地循环定时发布。"""
    from fanqie_ext import run_local_schedule_loop

    cfg = load_config()
    headless = args.headless or cfg.get("headless", False)
    delay = args.delay if args.delay is not None else cfg.get("delay_between_chapters", 3)
    await run_local_schedule_loop(
        args.directory,
        args.book_id,
        args.times,
        args.per_run,
        use_ai=args.use_ai or cfg.get("use_ai", False),
        auto_volume=_auto_volume_enabled(args, cfg),
        auto_unique=cfg.get("auto_unique", True),
        headless=headless,
        delay=delay,
        max_retries=cfg.get("max_retries", 2),
        once=args.once,
        dry_run=args.dry_run,
    )


async def cmd_create_volumes_cli(args):
    """CLI 子命令: 按输入顺序补第一个缺卷。"""
    from fanqie_ext import infer_volume_names_from_dir, run_create_volumes_session

    vol_names: list[str] = []
    if args.names:
        vol_names.extend([s.strip() for s in re.split(r"[,，;\n]+", args.names) if s.strip()])
    if args.content_dir:
        vol_names.extend(infer_volume_names_from_dir(Path(args.content_dir)))
    if not vol_names:
        raise ValueError("请通过 --dir 或 --names 提供至少一个分卷名")

    cfg = load_config()
    headless = args.headless or cfg.get("headless", False)
    res = await run_create_volumes_session(
        args.book_id, vol_names, dry_run=(not args.run), headless=headless)
    for line in volume_result_lines(res):
        logger.info(line)
    if not args.run and res["to_create"]:
        logger.info("当前为预览模式。加 --run 仅新建第一个缺卷。")


def volume_result_lines(res):
    lines = ["平台现有分卷：" + ("、".join(res["after"]) or "无")]
    if res["created"]:
        lines.append("已核实新建分卷：" + "、".join(res["created"]))
    missing = res["to_create"][len(res["created"]):]
    if missing:
        lines.append("待新建分卷：" + "、".join(missing))
        lines.append(f"每次只补一个缺卷，下一卷为「{missing[0]}」。")
    elif not res["created"]:
        lines.append("输入的分卷均已存在。")
    return lines


async def cmd_delete_chapters_cli(args):
    """CLI 子命令: 按章节号范围倒序批量删除平台章节。"""
    from fanqie_ext import run_delete_chapters_session

    cfg = load_config()
    headless = args.headless or cfg.get("headless", False)
    res = await run_delete_chapters_session(
        args.book_id, args.chapters,
        volume_name=args.volume, dry_run=(not args.run),
        delay=args.delay, headless=headless)
    matched = res["matched"]
    logger.info(f"匹配到 {len(matched)} 章（按倒序处理）:")
    for ch in matched[:15]:
        logger.info(f"  - {ch['title']}（卷: {ch['volume_name'] or '默认'}）")
    if len(matched) > 15:
        logger.info(f"  … 共 {len(matched)} 章（最小第{matched[-1]['chapter_num']}章 ~ 最大第{matched[0]['chapter_num']}章）")
    if res.get("preflight_error"):
        logger.error(res["preflight_error"])
        raise SystemExit(1)
    if not args.run:
        logger.info("当前为预览模式，未删除任何章节。加 --run 参数可真正执行删除（不可恢复）。")
    else:
        from fanqie_ext import deletion_summary
        logger.info(deletion_summary(res))
        for ch, err in res["failed"]:
            logger.error(f"  ✗ {ch['title']}: {err}")
        for ch in res["unconfirmed"]:
            logger.warning(f"  ? 未确认是否删除: {ch['title']} (item_id={ch.get('item_id')})")
        if res.get("stop_reason") or res["unconfirmed"] or res["failed"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
