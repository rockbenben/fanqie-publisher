# -*- coding: utf-8 -*-
"""番茄作家后台扩展功能模块：自动新建/切换分卷 + 批量删除章节。

设计原则：
1. 与 fanqie_upload.py / fanqie_gui.py 共享同一套登录态、日志、章节号解析和浏览器封装。
2. 所有写操作（新建分卷、批量删章）均支持 dry_run 预览；批量删章默认按章号倒序执行、
   支持随时取消与连续失败熔断。
3. DOM 选择器基于番茄作家后台实测结构（byte-modal / arco-modal / auto-editor-chapter-delete）。
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

logger = logging.getLogger("fanqie")

# 番茄分卷纯名输入框 maxlength="16"
MAX_VOLUME_NAME_LEN = 16

# 匹配常见分卷目录或完整分卷名里的序号前缀，提取纯卷名
# 例：
#   "01_卷一_争命"    -> "争命"
#   "02_卷二_魔心"    -> "魔心"
#   "10_完结番外"     -> "完结番外"
#   "第一卷：争命"    -> "争命"
#   "卷三 · 烛照"     -> "烛照"
_LEADING_NUM_RE = re.compile(r"^\d+[\s._\-、]+")
_VOL_PREFIX_RE = re.compile(
    r"^(?:第\s*[一二三四五六七八九十百千万零〇\d]+\s*卷|卷\s*[一二三四五六七八九十百千万零〇\d]+)"
    r"[\s:：·•._\-—]+"
)
_FULL_VOL_COLON_RE = re.compile(r"^[^:：]{1,12}[:：]\s*(.+)$")


def extract_pure_volume_name(raw_name: str) -> str:
    """从目录名或完整卷名中提取适合填入番茄「请输入分卷名字」的纯卷名。

    番茄新建分卷时会自动添加「第X卷：」前缀，输入框只填纯卷名（最多 16 字）。
    """
    name = (raw_name or "").strip()
    if not name:
        return ""
    # 去掉类似 "（第 001–095 章）" 的尾注
    name = re.sub(r"[（(]\s*第?\s*\d+.*?[)）]\s*$", "", name).strip()
    # 去掉前导排序编号，如 "01_" / "02-" / "10 "
    name = _LEADING_NUM_RE.sub("", name).strip()
    # 去掉 "卷一_" / "第一卷：" / "卷三 · " 等卷序号前缀
    name = _VOL_PREFIX_RE.sub("", name).strip()
    # 若仍有 "xxx：yyy" 形式，取冒号后部分
    m = _FULL_VOL_COLON_RE.match(name)
    if m and m.group(1).strip():
        name = m.group(1).strip()
    return name[:MAX_VOLUME_NAME_LEN].strip()


def normalize_volume_key(name: str) -> str:
    """用于对比两个分卷名是否指向同一卷（提取纯卷名并去空白、小写化）。"""
    pure = extract_pure_volume_name(name)
    return re.sub(r"\s+", "", pure).lower()


def volume_names_match(existing_full_name: str, target_name: str) -> bool:
    """判断平台上已有分卷名（如 '第二卷：魔心'）是否匹配目标卷名。

    支持：
    - 完整匹配（忽略空格及中英文冒号差异）：'第一卷: 争命' == '第一卷：争命'
    - 纯卷名匹配：'第一卷：争命' <-> '争命' / '01_卷一_争命'
    - 前缀/子串匹配：'第一卷：争命' <-> '第一卷'
    """
    if not existing_full_name or not target_name:
        return False
    a = re.sub(r"[\s:：·•_\-]+", "", existing_full_name).lower()
    b = re.sub(r"[\s:：·•_\-]+", "", target_name).lower()
    if a == b or (len(b) >= 2 and b in a) or (len(a) >= 2 and a in b):
        return True
    ka = normalize_volume_key(existing_full_name)
    kb = normalize_volume_key(target_name)
    return bool(ka and kb and (ka == kb or (len(kb) >= 2 and kb in ka)))


def infer_volume_names_from_dir(directory: Path) -> list[str]:
    """扫描章节根目录下的直接子文件夹，按自然排序提取去重后的纯分卷名列表。"""
    from fanqie_upload import natural_sort_key

    directory = Path(directory)
    if not directory.is_dir():
        return []
    subdirs = [p for p in directory.iterdir() if p.is_dir() and not p.name.startswith(".")]
    subdirs.sort(key=natural_sort_key)

    result: list[str] = []
    seen: set[str] = set()
    for sub in subdirs:
        pure = extract_pure_volume_name(sub.name)
        key = normalize_volume_key(pure)
        if pure and key not in seen:
            seen.add(key)
            result.append(pure)
    return result


def build_target_volumes_for_files(files: list[Path], base_dir: Path | None = None) -> list[str | None]:
    """为每个本地章节文件推断其所属目标分卷纯名。

    规则：
    - 若文件位于 base_dir 的子文件夹中（例如 chapters/02_卷二_魔心/0096_整编诏书.txt），
      取该子文件夹名并提取纯卷名（'魔心'）。
    - 若用户直接选择了单个分卷子目录作为 base_dir（例如目录名形如 '02_卷二_魔心' 或含 '卷'/'番外'），
      则同样为其中文件提取该分卷纯名。
    - 否则返回 None（不主动切换分卷）。
    """
    base_resolved = Path(base_dir).resolve() if base_dir else None
    targets: list[str | None] = []

    for fp in files:
        fp_path = Path(fp)
        parent = fp_path.parent
        vol_name: str | None = None
        if base_resolved is not None:
            try:
                rel = fp_path.resolve().relative_to(base_resolved)
                if len(rel.parts) >= 2:
                    vol_name = extract_pure_volume_name(rel.parts[0]) or None
                else:
                    # 直接选中了单个卷目录：仅当目录名明显像分卷名时启用
                    bname = base_resolved.name
                    if re.search(r"(^\d+[_.\-\s]|卷|番外)", bname):
                        vol_name = extract_pure_volume_name(bname) or None
            except ValueError:
                pass
        else:
            pname = parent.name
            if re.search(r"(^\d+[_.\-\s]|卷|番外)", pname):
                vol_name = extract_pure_volume_name(pname) or None
        targets.append(vol_name)
    return targets


async def _add_volume_in_modal(page, modal_sel: str, add_btn_sel: str, pure_name: str) -> None:
    """在已打开的分卷弹窗内点击「新建分卷」、填入纯卷名并点绿色对勾确认单条。"""
    modal = page.locator(modal_sel).first
    await modal.locator(add_btn_sel).first.click()
    await page.wait_for_timeout(450)

    inp = modal.locator('input[placeholder="请输入分卷名字"]').first
    try:
        await inp.wait_for(state="visible", timeout=4000)
    except Exception:
        toast = await page.evaluate(r"""() => {
            const els = Array.from(document.querySelectorAll('.arco-message, .byte-message, .arco-notification'))
                .filter(el => el.offsetWidth || el.offsetHeight);
            return els.map(e => (e.innerText || '').trim()).filter(Boolean).join(' | ');
        }""")
        if toast:
            raise RuntimeError(f"无法新建分卷「{pure_name}」（平台提示: {toast}）")
        raise RuntimeError(
            f"无法新建分卷「{pure_name}」：未出现分卷名输入框（番茄平台同一时间仅允许存在 1 个空白分卷）"
        )
    await inp.fill(pure_name[:MAX_VOLUME_NAME_LEN])
    await page.wait_for_timeout(200)

    confirm_icon = modal.locator("i.tomato-confirm").first
    await confirm_icon.wait_for(state="visible", timeout=5000)
    await confirm_icon.click()
    await page.wait_for_timeout(500)


async def _dismiss_editor_tour(page) -> None:
    """关闭番茄编辑器首次进入时可能弹出的新手引导浮层（reactour）。

    注意：编辑器右上角提交发布按钮也叫「下一步」，绝对不能全局匹配
    button:has-text("下一步")，必须严格限定在 reactour 引导容器内操作！
    """
    tour_sel = '[class*="reactour"], [data-tour-elem], .shepherd-modal-overlay-container'
    for _ in range(5):
        tour = page.locator(tour_sel).first
        try:
            if await tour.count() == 0 or not await tour.is_visible():
                break
        except Exception:
            break
        # 优先按 Esc 直接跳过引导；如未消失再在引导容器内部点击按钮
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
        except Exception:
            pass
        try:
            if await tour.count() == 0 or not await tour.is_visible():
                break
        except Exception:
            break
        clicked = False
        for txt in ("跳过", "我知道了", "完成", "下一步"):
            btn = tour.locator(f'button:has-text("{txt}")').first
            try:
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click()
                    await page.wait_for_timeout(350)
                    clicked = True
                    break
            except Exception:
                pass
        if not clicked:
            break


async def ensure_editor_volume(page, target_vol_name: str) -> tuple[bool, bool]:
    """在新建章节编辑器页确保当前所属分卷为 target_vol_name。

    若该分卷尚不存在，会自动在编辑器分卷弹窗中新建并选中。
    返回 (是否成功, 是否新建了分卷)。
    """
    pure_target = extract_pure_volume_name(target_vol_name)
    if not pure_target:
        return True, False

    vol_label = page.locator(".publish-header-volume-name").first
    try:
        await vol_label.wait_for(state="visible", timeout=5000)
        current_text = (await vol_label.inner_text()).strip()
    except Exception:
        current_text = ""

    if volume_names_match(current_text, pure_target):
        return True, False

    # 打开编辑器顶部的分卷选择/新建弹窗（先清掉可能挡住点击的新手引导浮层）
    await _dismiss_editor_tour(page)
    trigger = page.locator(".publish-header-volume-wrap-info-title").first
    modal = page.locator(".editor-volume.byte-modal").first
    for attempt in range(2):
        await trigger.click(force=(attempt > 0))
        try:
            await modal.wait_for(state="visible", timeout=5000)
            break
        except Exception:
            if attempt == 0:
                await _dismiss_editor_tour(page)
            else:
                raise
    await page.wait_for_timeout(400)

    created = False

    async def _find_item_index() -> int:
        items = modal.locator(".editor-volume-list-item-normal")
        cnt = await items.count()
        for idx in range(cnt):
            txt = (await items.nth(idx).locator("span").first.inner_text()).strip()
            if volume_names_match(txt, pure_target):
                return idx
        return -1

    idx = await _find_item_index()
    if idx < 0:
        logger.info(f"  编辑器中未找到分卷「{pure_target}」，自动新建分卷…")
        await _add_volume_in_modal(
            page,
            ".editor-volume.byte-modal",
            ".editor-volume-footer-add-volume",
            pure_target,
        )
        created = True
        idx = await _find_item_index()
        if idx < 0:
            # 兜底尝试取消关闭弹窗，避免卡住后续操作
            try:
                await modal.locator('button:has-text("取消")').first.click()
            except Exception:
                pass
            raise RuntimeError(f"新建分卷「{pure_target}」后未在列表中找到该分卷")

    # 选中目标分卷
    item = modal.locator(".editor-volume-list-item-normal").nth(idx)
    await item.click()
    await page.wait_for_timeout(300)

    # 点击弹窗底部「确定」保存并切换
    ok_btn = modal.locator(".editor-volume-footer-buttons button.byte-btn-primary").first
    await ok_btn.click()
    await modal.wait_for(state="hidden", timeout=8000)
    await page.wait_for_timeout(500)

    new_text = (await vol_label.inner_text()).strip()
    if not volume_names_match(new_text, pure_target):
        raise RuntimeError(f"切换分卷未生效：期望「{pure_target}」，实际「{new_text}」")

    logger.info(f"  已切换当前章节分卷 -> 「{new_text}」" + ("（自动新建）" if created else ""))
    return True, created


async def create_volumes_on_manage_page(
    page,
    book_id: str,
    volume_names: list[str],
    *,
    dry_run: bool = False,
) -> dict:
    """在章节管理页的「编辑分卷」弹窗中批量补齐缺失的分卷。

    返回 dict:
      {
        "existing": [平台上已有的完整卷名],
        "to_create": [待新建的纯卷名],
        "created": [实际已新建的纯卷名],
        "after": [操作后平台上的完整卷名],
      }
    """
    from fanqie_upload import CHAPTER_MANAGE_URL_TPL, goto_with_login_retry

    clean_targets: list[str] = []
    seen: set[str] = set()
    for raw in volume_names:
        pure = extract_pure_volume_name(raw)
        key = normalize_volume_key(pure)
        if pure and key not in seen:
            seen.add(key)
            clean_targets.append(pure)

    url = CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)
    if not await goto_with_login_retry(page, url):
        raise RuntimeError("未登录或登录态已失效，请先重新登录")
    await page.wait_for_selector("button:has-text('编辑分卷')", timeout=15000)
    await page.wait_for_timeout(800)

    await page.locator("button:has-text('编辑分卷')").first.click()
    modal = page.locator(".chapter-volume.byte-modal").first
    await modal.wait_for(state="visible", timeout=8000)
    await page.wait_for_timeout(500)

    async def _read_modal_volumes() -> list[str]:
        spans = modal.locator(".chapter-volume-list-item-normal span")
        cnt = await spans.count()
        return [(await spans.nth(i).inner_text()).strip() for i in range(cnt)]

    existing = await _read_modal_volumes()
    to_create = [
        name for name in clean_targets
        if not any(volume_names_match(ex, name) for ex in existing)
    ]

    if dry_run or not to_create:
        try:
            await modal.locator(".chapter-volume-footer-buttons button:has-text('取消')").first.click()
            await modal.wait_for(state="hidden", timeout=5000)
        except Exception:
            pass
        return {
            "existing": existing,
            "to_create": to_create,
            "created": [],
            "after": existing,
        }

    created: list[str] = []
    for name in to_create:
        logger.info(f"  新建分卷: {name}")
        await _add_volume_in_modal(
            page,
            ".chapter-volume.byte-modal",
            ".chapter-volume-footer-add-volume",
            name,
        )
        created.append(name)

    after = await _read_modal_volumes()
    ok_btn = modal.locator(".chapter-volume-footer-buttons button.byte-btn-primary").first
    if await ok_btn.is_disabled():
        try:
            await modal.locator(".chapter-volume-footer-buttons button:has-text('取消')").first.click()
        except Exception:
            pass
        raise RuntimeError(
            "「确定」按钮已禁用，无法一次保存多个空白分卷。"
            "番茄同一时间仅允许 1 个空白分卷，请勾选「自动建卷/切卷」在上传到新卷首章时按需自动新建。"
        )
    await ok_btn.click()
    await modal.wait_for(state="hidden", timeout=10000)
    await page.wait_for_timeout(800)

    return {
        "existing": existing,
        "to_create": to_create,
        "created": created,
        "after": after,
    }


async def _goto_manage_page_num(page, page_num: int) -> bool:
    """在章节管理页翻到指定页码（1 起）。"""
    # 尝试点击页码或输入跳转页码
    if page_num <= 1:
        item = page.locator(".arco-pagination-item, .byte-pagination-item").filter(
            has_text=re.compile(r"^1$")
        ).first
        if await item.count() > 0:
            cls = (await item.get_attribute("class")) or ""
            if "active" not in cls:
                await item.click()
                await page.wait_for_timeout(1200)
        return True

    # 优先用页码列表直接点
    item = page.locator(".arco-pagination-item, .byte-pagination-item").filter(
        has_text=re.compile(rf"^{page_num}$")
    ).first
    if await item.count() > 0 and await item.is_visible():
        await item.click()
        await page.wait_for_timeout(1200)
        return True

    # 否则用「下一页」按钮翻页
    next_btn = page.locator(
        ".arco-pagination-item-next, .byte-pagination-item-next, button[aria-label='下一页']"
    ).first
    if await next_btn.count() > 0 and await next_btn.is_visible():
        cls = (await next_btn.get_attribute("class")) or ""
        if "disabled" not in cls:
            await next_btn.click()
            await page.wait_for_timeout(1200)
            return True
    return False


async def _find_and_delete_row_in_current_volume(
    page,
    target_cnum: int,
    target_title: str,
) -> tuple[bool, str]:
    """在当前分卷的章节管理表格中查找目标章节并执行删除。

    最多翻阅 80 页（覆盖 1000+ 章）。返回 (是否删除成功, 错误或状态说明)。
    """
    from fanqie_upload import chapter_title_num

    # 先回到第 1 页开始找
    await _goto_manage_page_num(page, 1)

    for page_idx in range(1, 81):
        try:
            await page.wait_for_selector("tbody tr", timeout=10000)
        except Exception:
            return False, "当前分卷章节表格为空"

        rows = page.locator("tbody tr")
        row_cnt = await rows.count()
        match_idx = -1
        for r in range(row_cnt):
            row = rows.nth(r)
            first_td = row.locator("td").first
            txt = (await first_td.inner_text()).strip()
            cnum = chapter_title_num(txt)
            if (target_title and txt == target_title) or (cnum is not None and cnum == target_cnum):
                match_idx = r
                break

        if match_idx >= 0:
            row = rows.nth(match_idx)
            del_icon = row.locator(".auto-editor-chapter-delete, .icon-delete, .tomato-delete").first
            if await del_icon.count() == 0:
                return False, "该章节行未找到删除按钮（平台可能禁止删除）"

            await del_icon.click()
            confirm_modal = page.locator(".arco-modal.global-confirm-modal, .arco-modal").filter(
                has_text=re.compile(r"确定删除|删除该章节")
            ).first
            try:
                await confirm_modal.wait_for(state="visible", timeout=6000)
            except Exception:
                return False, "点击删除后未弹出确认框（可能受平台限制）"

            del_btn = confirm_modal.locator("button.arco-btn-primary").first
            await del_btn.click()

            # 等待弹窗关闭与列表刷新
            try:
                await confirm_modal.wait_for(state="hidden", timeout=10000)
            except Exception:
                return False, "点击确认删除后弹窗未关闭"

            await page.wait_for_timeout(900)
            # 确认页面无明显拒绝删除的错误 toast
            toast_err = await page.evaluate(r"""() => {
                const els = Array.from(document.querySelectorAll('.arco-message, .byte-message, .arco-notification'))
                    .filter(el => el.offsetWidth || el.offsetHeight);
                for (const el of els) {
                    const t = (el.innerText || '').trim();
                    if (/失败|不可|无法|禁止|错误|限制|异常/.test(t)) return t;
                }
                return '';
            }""")
            if toast_err:
                return False, f"平台拒绝删除: {toast_err}"
            return True, "已删除"

        # 当前页未找到，尝试翻下一页
        next_btn = page.locator(
            ".arco-pagination-item-next, .byte-pagination-item-next"
        ).first
        if await next_btn.count() == 0:
            break
        cls = (await next_btn.get_attribute("class")) or ""
        if "disabled" in cls:
            break
        await next_btn.click()
        await page.wait_for_timeout(1200)

    return False, f"翻页未找到第 {target_cnum} 章（{target_title}）"


async def delete_chapters_on_manage_page(
    page,
    book_id: str,
    chapter_spec: str,
    *,
    volume_name: str | None = None,
    dry_run: bool = False,
    delay: float = 1.2,
    cancel_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict:
    """按章节号范围（如 '96-188'）批量删除番茄作家后台章节。

    安全机制：
    - 默认按章号倒序（从大到小）删除，避免删除前章引起顺序错位；
    - 支持按分卷过滤；
    - dry_run=True 时仅拉取并预览将删清单，不改动平台任何数据；
    - 连续失败 3 次自动熔断，支持 cancel_check 随时停止。
    """
    from fanqie_upload import (
        CHAPTER_MANAGE_URL_TPL,
        chapter_title_num,
        fetch_chapter_items,
        goto_with_login_retry,
        parse_chapter_spec,
        select_volume,
    )

    intervals = parse_chapter_spec(chapter_spec)
    if not intervals:
        raise ValueError(f"章节号范围格式无效: {chapter_spec!r}（示例: 96-188 或 100,102,105-110）")

    def _in_spec(n: int) -> bool:
        return any(lo <= n <= hi for lo, hi in intervals)

    items, _seed, vols = await fetch_chapter_items(page, book_id)
    # 兜底：若接口没返回多卷列表导致条目未带 volume_name，尝试从页面当前选中卷补齐
    fallback_vol = ""
    if vols and len(vols) == 1:
        fallback_vol = vols[0].get("volume_name") or ""
    matched: list[dict] = []
    seen_vols: list[str] = []
    for it in items:
        title = it.get("title") or ""
        cnum = chapter_title_num(title)
        vname = it.get("volume_name") or fallback_vol
        if vname and vname not in seen_vols:
            seen_vols.append(vname)
        if cnum is None or not _in_spec(cnum):
            continue
        if volume_name and vname and not volume_names_match(vname, volume_name):
            continue
        matched.append({
            "chapter_num": cnum,
            "title": title,
            "volume_name": vname,
            "status": it.get("status"),
            "item_id": it.get("item_id") or "",
        })

    # 按章号倒序排列（先删大章号，最安全；且与番茄后台默认倒序列表一致，命中极快）
    matched.sort(key=lambda x: x["chapter_num"], reverse=True)

    if dry_run or not matched:
        return {
            "total_fetched": len(items),
            "seen_volumes": seen_vols,
            "matched": matched,
            "deleted": [],
            "failed": [],
            "cancelled": False,
        }

    url = CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)
    if not await goto_with_login_retry(page, url):
        raise RuntimeError("未登录或登录态已失效，请先重新登录")
    await page.wait_for_selector("tr td", timeout=15000)
    await page.wait_for_timeout(800)

    deleted: list[dict] = []
    failed: list[tuple[dict, str]] = []
    cancelled = False
    consec_fail = 0
    current_vol_selected: str | None = None
    total = len(matched)
    has_multi_vols = bool(vols and len(vols) > 1)

    for idx, ch in enumerate(matched, 1):
        if cancel_check and cancel_check():
            logger.info("用户取消批量删除，已安全停止。")
            cancelled = True
            break

        cnum = ch["chapter_num"]
        title = ch["title"]
        vname = ch["volume_name"]

        # 多卷作品先切到该章所属分卷
        if has_multi_vols and vname and vname != current_vol_selected:
            ok_sel = await select_volume(page, vname)
            if not ok_sel:
                err = f"切换到分卷「{vname}」失败"
                logger.error(f"[{idx}/{total}] {title}: {err}")
                failed.append((ch, err))
                consec_fail += 1
                if consec_fail >= 3:
                    logger.error("连续失败 3 次，自动熔断停止。")
                    break
                continue
            current_vol_selected = vname
            await page.wait_for_timeout(1200)

        logger.info(f"[删章 {idx}/{total}] {title}（卷: {vname or '默认'}）")
        ok, msg = await _find_and_delete_row_in_current_volume(page, cnum, title)
        if ok:
            deleted.append(ch)
            consec_fail = 0
            logger.info(f"  ✓ 已删除: {title}")
        else:
            failed.append((ch, msg))
            consec_fail += 1
            logger.error(f"  ✗ 删除失败: {title} -> {msg}")
            if consec_fail >= 3:
                logger.error("连续失败 3 次，自动熔断停止。")
                break

        if progress_cb:
            try:
                progress_cb(idx, total)
            except Exception:
                pass

        if delay > 0 and idx < total:
            await page.wait_for_timeout(int(delay * 1000))

    return {
        "matched": matched,
        "deleted": deleted,
        "failed": failed,
        "cancelled": cancelled,
    }


async def run_create_volumes_session(
    book_id: str,
    volume_names: list[str],
    *,
    dry_run: bool = False,
    headless: bool = False,
) -> dict:
    """CLI 与 GUI 共用的新建分卷会话封装（自动管理浏览器与登录态保存）。"""
    from playwright.async_api import async_playwright
    from fanqie_upload import close_browser_safely, create_context, save_auth

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            res = await create_volumes_on_manage_page(
                page, book_id, volume_names, dry_run=dry_run
            )
            if not dry_run:
                await save_auth(context)
            return res
        finally:
            await close_browser_safely(browser)


async def run_delete_chapters_session(
    book_id: str,
    chapter_spec: str,
    *,
    volume_name: str | None = None,
    dry_run: bool = False,
    delay: float = 1.2,
    headless: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict:
    """CLI 与 GUI 共用的批量删章会话封装（自动管理浏览器与登录态保存）。"""
    from playwright.async_api import async_playwright
    from fanqie_upload import close_browser_safely, create_context, save_auth

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            res = await delete_chapters_on_manage_page(
                page,
                book_id,
                chapter_spec,
                volume_name=volume_name,
                dry_run=dry_run,
                delay=delay,
                cancel_check=cancel_check,
                progress_cb=progress_cb,
            )
            if not dry_run:
                await save_auth(context)
            return res
        finally:
            await close_browser_safely(browser)


def compute_next_daily_run(times_str: str, now: datetime | None = None) -> datetime:
    """根据逗号分隔的每日时间点（如 '08:00,20:00'）计算严格大于 now 的下一次触发时刻。

    用于未签约作品的本地循环定时发布：今天还有未到的时间点则取今天最近的，
    否则取明天最早的时间点。
    """
    from fanqie_upload import validate_times

    times = validate_times(times_str)
    if not times:
        raise ValueError(f"无效的发布时间格式: {times_str!r}（示例: 08:00 或 08:00,20:00）")

    cur = now or datetime.now()
    parsed_hm: list[tuple[int, int]] = []
    for t in times:
        hh, mm = t.split(":")
        parsed_hm.append((int(hh), int(mm)))
    parsed_hm.sort()

    for hh, mm in parsed_hm:
        cand = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > cur:
            return cand

    tomorrow = cur + timedelta(days=1)
    hh, mm = parsed_hm[0]
    return tomorrow.replace(hour=hh, minute=mm, second=0, microsecond=0)


def compute_platform_max_chapter_num(items: list[dict]) -> int:
    """从平台全卷章节列表提取当前最大章节号（空书或无数字章号时返回 0）。"""
    from fanqie_upload import chapter_title_num

    max_num = 0
    for it in items:
        cnum = chapter_title_num(it.get("title") or "")
        if cnum is not None and cnum > max_num:
            max_num = cnum
    return max_num


def select_next_local_chapters(
    files: list[Path],
    parsed: list[tuple],
    platform_max_num: int,
    batch_size: int,
) -> tuple[list[Path], list[tuple], int]:
    """按平台当前最大章号，从本地章节中选出紧接着的 batch_size 章。

    返回 (选中的文件列表, 选中的解析结果列表, 选完后本地仍剩余的未发章数)。
    严格按章号 > platform_max_num 顺序选取，避免重复发布或跳章。
    """
    if batch_size <= 0:
        raise ValueError(f"每次发布章数必须为正整数，当前: {batch_size}")

    pending_indices: list[int] = []
    for idx, item in enumerate(parsed):
        cnum_raw = item[0]
        if cnum_raw is None:
            continue
        try:
            cnum = int(cnum_raw)
        except (TypeError, ValueError):
            continue
        if cnum > platform_max_num:
            pending_indices.append(idx)

    chosen = pending_indices[:batch_size]
    remaining = max(0, len(pending_indices) - len(chosen))
    return (
        [files[i] for i in chosen],
        [parsed[i] for i in chosen],
        remaining,
    )


async def run_local_schedule_once(
    directory: Path,
    book_id: str,
    batch_size: int,
    *,
    use_ai: bool = False,
    auto_volume: bool = True,
    auto_unique: bool = True,
    headless: bool = False,
    delay: int = 3,
    max_retries: int = 2,
    dry_run: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    err_tag_prefix: str = "local_sched",
) -> dict:
    """执行一轮「未签约作品本地定时发布」：自动查平台末章并立即发布后续 batch_size 章。

    不依赖番茄后台的「定时发布」开关（走立即发布路径），并复用 run_creation_batch 的
    防漏章逐章确认、自动建卷/切卷与批末对账。
    """
    from playwright.async_api import async_playwright
    from fanqie_upload import (
        NEW_CHAPTER_URL_TPL,
        close_browser_safely,
        create_context,
        deduplicate_titles,
        fetch_chapter_items,
        get_md_files,
        parse_md_files,
        run_creation_batch,
        save_auth,
        wait_for_editor_ready,
    )

    directory = Path(directory)
    raw_files = get_md_files(directory)
    files, parsed = parse_md_files(raw_files)
    if auto_unique:
        parsed = deduplicate_titles(parsed)

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            items, _seed, _vols = await fetch_chapter_items(page, book_id)
            max_num = compute_platform_max_chapter_num(items)
            sub_files, sub_parsed, remaining = select_next_local_chapters(
                files, parsed, max_num, batch_size
            )
            if dry_run or not sub_parsed:
                return {
                    "platform_max": max_num,
                    "selected": [(c[0], c[1]) for c in sub_parsed],
                    "remaining": remaining,
                    "success": 0,
                    "failed": 0,
                    "fail_list": [],
                }

            new_chapter_url = NEW_CHAPTER_URL_TPL.format(book_id=book_id)
            await page.goto(new_chapter_url)
            await wait_for_editor_ready(page)

            target_volumes = (
                build_target_volumes_for_files(sub_files, directory)
                if auto_volume else None
            )
            success, failed, fail_list = await run_creation_batch(
                page,
                sub_parsed,
                new_chapter_url,
                book_id=book_id,
                schedule=None,
                is_draft=False,
                use_ai=use_ai,
                max_retries=max_retries,
                delay=delay,
                cancel_check=cancel_check,
                progress_cb=progress_cb,
                err_tag_fn=lambda i: f"{err_tag_prefix}_{i}",
                target_volumes=target_volumes,
            )
            await save_auth(context)
            return {
                "platform_max": max_num,
                "selected": [(c[0], c[1]) for c in sub_parsed],
                "remaining": remaining,
                "success": success,
                "failed": failed,
                "fail_list": fail_list,
            }
        finally:
            await close_browser_safely(browser)


async def run_local_schedule_loop(
    directory: Path,
    book_id: str,
    times_str: str,
    batch_size: int,
    *,
    use_ai: bool = False,
    auto_volume: bool = True,
    auto_unique: bool = True,
    headless: bool = False,
    delay: int = 3,
    max_retries: int = 2,
    once: bool = False,
    dry_run: bool = False,
) -> None:
    """CLI 本地循环定时发布守护进程：按 times_str 每日自动接续立即发布 batch_size 章。"""
    from fanqie_upload import log_fail_list

    if dry_run or once:
        next_dt = compute_next_daily_run(times_str)
        logger.info(f"[本地定时] 下一次计划触发时间: {next_dt:%Y-%m-%d %H:%M}")
        res = await run_local_schedule_once(
            directory, book_id, batch_size,
            use_ai=use_ai, auto_volume=auto_volume, auto_unique=auto_unique,
            headless=headless, delay=delay, max_retries=max_retries,
            dry_run=dry_run,
        )
        sel = res["selected"]
        logger.info(
            f"[本地定时] 平台当前末章: 第{res['platform_max']}章，"
            f"本轮待发 {len(sel)} 章，发完后本地剩余 {res['remaining']} 章"
        )
        for cnum, title in sel:
            logger.info(f"  - 第{cnum}章 {title}")
        if dry_run:
            logger.info("[本地定时] 当前为预览模式（--dry-run），未实际发布。")
            return
        logger.info(f"[本地定时] 单轮完成: 成功 {res['success']} 章，失败 {res['failed']} 章")
        log_fail_list(res["fail_list"])
        return

    logger.info(
        f"[本地定时] 已启动循环守护：时间点={times_str}，每次发 {batch_size} 章，"
        f"按 Ctrl+C 可随时停止。"
    )
    while True:
        next_dt = compute_next_daily_run(times_str)
        wait_s = max(1.0, (next_dt - datetime.now()).total_seconds())
        logger.info(
            f"[本地定时] 下一次触发: {next_dt:%Y-%m-%d %H:%M}（约 {int(wait_s // 60)} 分钟后）"
        )
        while True:
            left = (next_dt - datetime.now()).total_seconds()
            if left <= 0:
                break
            await asyncio.sleep(min(30.0, left))

        logger.info(f"[本地定时] 到达 {next_dt:%Y-%m-%d %H:%M}，开始本轮自动续发…")
        res = await run_local_schedule_once(
            directory, book_id, batch_size,
            use_ai=use_ai, auto_volume=auto_volume, auto_unique=auto_unique,
            headless=headless, delay=delay, max_retries=max_retries,
            dry_run=False,
        )
        if not res["selected"]:
            logger.info("[本地定时] 本地章节已全部发布完毕，自动退出循环。")
            return
        logger.info(
            f"[本地定时] 本轮完成: 成功 {res['success']} 章，失败 {res['failed']} 章，"
            f"本地剩余 {res['remaining']} 章"
        )
        log_fail_list(res["fail_list"])
        if res["failed"] > 0:
            logger.warning("[本地定时] 本轮出现失败章节，已自动停止循环以防错位。")
            return
        if res["remaining"] <= 0:
            logger.info("[本地定时] 全书已全部发布完毕，自动退出循环。")
            return
