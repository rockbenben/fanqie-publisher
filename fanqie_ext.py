# -*- coding: utf-8 -*-
"""番茄作家后台扩展功能模块：自动新建/切换分卷、批量删除章节与未签约本地循环定时发布。

设计原则：
1. 与 fanqie_upload.py / fanqie_gui.py 共享同一套登录态、日志、章节号解析和浏览器封装。
2. 分卷筛选与切换严格基于精确匹配与唯一 volume_id，拒绝子串歧义，遇歧义或缺失即停止。
3. 每日续发在首章提交前核查平台缺口/错位与本地文件完整性、连续性（严格从末章+1逐章递增）。
4. 批量删章锁定用户确认过的 (volume_id, item_id) 清单，执行前复核漂移，单章校验接口业务结果，
   批末按 item_id 重新拉取平台章节列表对账；无法确认时单列为 unconfirmed，绝不误报已删除。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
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
_CHAPTER_RANGE_RE = re.compile(r"[（(]\s*第?\s*\d+\s*[-–—~～至]\s*\d+\s*章\s*[)）]\s*$")

# 仅匹配「纯卷序号」（不含具体卷名），如 "第一卷"、"卷一"、"第2卷"、"2"
_PURE_VOL_ORDINAL_RE = re.compile(
    r"^(?:第\s*([一二三四五六七八九十百千万零〇\d]+)\s*卷|卷\s*([一二三四五六七八九十百千万零〇\d]+)|(\d+))$"
)
# 从完整卷名前缀里提取卷序号，如 "第一卷：归途" -> 1
_PREFIX_VOL_ORDINAL_RE = re.compile(
    r"^(?:第\s*([一二三四五六七八九十百千万零〇\d]+)\s*卷|卷\s*([一二三四五六七八九十百千万零〇\d]+))"
    r"(?:$|[\s:：·•._\-—])"
)
# 从表格操作列编辑链接里提取 item_id，如 /main/writer/{book}/publish/{item_id}/
_PUBLISH_ITEM_ID_RE = re.compile(r"/publish/(\d+)")

# 删除章节接口 URL 匹配（实测番茄作者后台接口路径均包含 delete 与 chapter/article/item）
_DELETE_API_URL_RE = re.compile(
    r"(?:delete[_-]?(?:chapter|article|item)|(?:chapter|article|item)[/_-]?delete|/delete/)",
    re.I,
)


class DeleteTargetDriftError(RuntimeError):
    """用户预览确认后、真正执行前，平台待删章节清单发生变化时抛出。"""


class VolumeGuardError(RuntimeError):
    """分卷改名安全校验失败（原卷 ID/序号缺失或冲突、保存后 ID 不一致等），禁止重试继续发布。"""


def _parse_cn_or_int(token: str) -> int | None:
    """将阿拉伯数字或中文数字转为正整数。"""
    token = (token or "").strip()
    if not token:
        return None
    if token.isdigit():
        val = int(token)
        return val if val > 0 else None
    from fanqie_upload import _cn_to_int
    val = _cn_to_int(token)
    return val if val > 0 else None


def extract_volume_ordinal(raw_name: str) -> int | None:
    """仅当输入本身是纯卷序号（如 '第一卷'/'卷一'/'第2卷'/'2'）时返回正整数序号，否则返回 None。"""
    s = (raw_name or "").strip()
    if not s:
        return None
    m = _PURE_VOL_ORDINAL_RE.match(s)
    if not m:
        return None
    tok = m.group(1) or m.group(2) or m.group(3)
    return _parse_cn_or_int(tok)


def extract_prefix_volume_ordinal(full_name: str) -> int | None:
    """从完整分卷名前缀提取卷序号（如 '第二卷：归途续篇' -> 2），没有前缀则返回 None。"""
    s = (full_name or "").strip()
    if not s:
        return None
    m = _PREFIX_VOL_ORDINAL_RE.match(s)
    if not m:
        return None
    tok = m.group(1) or m.group(2)
    return _parse_cn_or_int(tok)


def normalize_full_volume_name(raw_name: str) -> str:
    """规范化完整分卷名用于精确对比：统一中英文冒号、移除空白并小写化。"""
    s = (raw_name or "").strip()
    if not s:
        return ""
    s = s.replace(":", "：")
    s = re.sub(r"\s+", "", s)
    return s.lower()


def extract_pure_volume_name(raw_name: str) -> str:
    """仅去掉目录排序号、卷号和明确的章节范围。保留副标题、年份及完整长度。"""
    name = _LEADING_NUM_RE.sub("", raw_name.strip()).strip()
    return _CHAPTER_RANGE_RE.sub("", _VOL_PREFIX_RE.sub("", name)).strip()


def normalize_volume_key(name: str) -> str:
    """平台标题没有本地目录注释，不能把真实卷名中的数字或括号删掉。"""
    return normalize_full_volume_name(_VOL_PREFIX_RE.sub("", name.strip()))


def is_default_volume_name(full_name: str) -> bool:
    """判断是否为新建作品自带的默认占位分卷（如 '第一卷：默认' / '默认'）。

    番茄新建作品默认自带一个无章节的「第一卷：默认」，且平台禁止同时存在多个无章节分卷
    （实测提示：暂不支持创建多个无章节的分卷）。首次遇到此类默认卷时应直接改名，
    而非点击「新建分卷」。
    """
    return normalize_volume_key(full_name) in ("默认", "默认卷")


def volume_names_match(existing_full_name: str, target_name: str) -> bool:
    """严格判断平台分卷名与目标卷名是否精确一致（禁止子串模糊匹配）。

    支持三类精确语义：
    1. 规范化完整卷名完全相等：'第一卷: 归途' == '第一卷：归途'；
    2. 目标本身是纯卷序号（'第一卷'/'卷一'/'1'）时，仅匹配前缀卷序号相等的卷；
    3. 非纯卷序号时，提取出的纯卷名完全相等：'第一卷：归途' <-> '归途' / '01_卷一_归途'，
       但 '第二卷：归途续篇' 与 '归途' 绝不匹配。
    """
    if not existing_full_name or not target_name:
        return False
    if normalize_full_volume_name(existing_full_name) == normalize_full_volume_name(target_name):
        return True
    target_name = _LEADING_NUM_RE.sub("", target_name.strip()).strip()
    target_ord = extract_volume_ordinal(target_name)
    if target_ord is not None:
        ex_ord = extract_prefix_volume_ordinal(existing_full_name)
        return ex_ord is not None and ex_ord == target_ord
    # 明确给出了卷号和卷名，就不能再退化成只比纯卷名。
    ordinal = extract_prefix_volume_ordinal(target_name)
    if ordinal is not None and extract_prefix_volume_ordinal(existing_full_name) != ordinal:
        return False
    ka = normalize_volume_key(existing_full_name)
    kb = normalize_volume_key(target_name)
    return bool(ka and kb and ka == kb)


def resolve_unique_volume(vols: list[dict], volume_spec: str) -> dict:
    """将用户输入的分卷标识精确解析为唯一的平台分卷记录（含唯一 volume_id）。

    优先级（严格精确，无子串包含）：
      1. volume_id 完全相等；
      2. 规范化完整卷名完全相等；
      3. 纯卷序号（如 '第一卷'/'卷一'/'1'）匹配卷名前缀序号（删除过分卷后序号可能跳号）；
      4. 纯卷名完全相等（如 '归途' 仅匹配 '第一卷：归途'，绝不匹配 '第二卷：归途续篇'）。

    零匹配、存在歧义（多于 1 卷匹配）或缺少 volume_id 时一律抛 ValueError 停止。
    """
    spec = (volume_spec or "").strip()
    if not spec:
        raise ValueError("限定分卷不能为空")
    if not vols:
        raise ValueError(f"平台未返回分卷列表，无法唯一确定目标分卷「{spec}」")

    def _finish(hits: list[dict], kind: str) -> dict:
        if len(hits) > 1:
            names = "、".join(
                f"{v.get('volume_name') or '未命名'}(id={v.get('volume_id') or '无'})"
                for v in hits
            )
            raise ValueError(
                f"分卷「{spec}」存在歧义（按{kind}同时匹配到 {len(hits)} 个分卷：{names}），"
                f"请改填完整分卷名或 volume_id"
            )
        chosen = hits[0]
        if not str(chosen.get("volume_id") or "").strip():
            raise ValueError(f"分卷「{chosen.get('volume_name') or spec}」缺少 volume_id，无法安全限定")
        return chosen

    # 1. 按 volume_id 精确匹配
    id_hits = [v for v in vols if str(v.get("volume_id") or "").strip() == spec]
    if id_hits:
        return _finish(id_hits, "volume_id")

    # 2. 按规范化完整卷名精确匹配
    spec_full = normalize_full_volume_name(spec)
    full_hits = [
        v for v in vols
        if normalize_full_volume_name(v.get("volume_name") or "") == spec_full
    ]
    if full_hits:
        return _finish(full_hits, "完整卷名")

    # 3. 纯卷序号匹配
    spec_ord = extract_volume_ordinal(spec)
    if spec_ord is not None:
        ord_hits = [
            v for v in vols
            if extract_prefix_volume_ordinal(v.get("volume_name") or "") == spec_ord
        ]
        if ord_hits:
            return _finish(ord_hits, "卷序号")
        avail = "、".join(v.get("volume_name") or str(v.get("volume_id")) for v in vols)
        raise ValueError(f"未找到第 {spec_ord} 卷（平台现有分卷：{avail}）")

    # 与编辑器共用匹配规则，避免「01_卷一_归途」绕过卷号校验。
    matches = [v for v in vols if volume_names_match(v.get("volume_name") or "", spec)]
    if matches:
        return _finish(matches, "卷号与卷名")
    spec_prefix_ord = extract_prefix_volume_ordinal(_LEADING_NUM_RE.sub("", spec))
    if spec_prefix_ord is not None:
        # 平台仅返回无前缀纯卷名（如「争命」）但带明确 index 时，仅当序号与纯卷名同时吻合才匹配。
        spec_key = normalize_volume_key(_LEADING_NUM_RE.sub("", spec))
        bare_hits = [
            v for v in vols
            if extract_prefix_volume_ordinal(v.get("volume_name") or "") is None
            and _parse_positive_int(v.get("index")) == spec_prefix_ord
            and normalize_volume_key(v.get("volume_name") or "") == spec_key
        ]
        if bare_hits:
            return _finish(bare_hits, "平台序号与卷名")
        raise ValueError(f"未找到完整分卷名「{spec}」，请核对卷号和卷名")

    avail = "、".join(v.get("volume_name") or str(v.get("volume_id")) for v in vols)
    raise ValueError(f"未找到唯一匹配的分卷「{spec}」（平台现有分卷：{avail}）")


def volume_target(raw: str) -> str:
    """排序编号可以去掉，明确写出的卷号必须保留到提交和对账。"""
    name = _LEADING_NUM_RE.sub("", raw.strip()).strip()
    ordinal = extract_prefix_volume_ordinal(name)
    pure = extract_pure_volume_name(raw)
    if ordinal is None:
        return pure
    return f"第{ordinal}卷" + (f"：{pure}" if pure and not extract_volume_ordinal(name) else "")


def is_confirmed_empty_book(items, volumes) -> bool:
    """仅当平台章节与分卷清单完整、章节数为 0 且各卷 item_count 均为 0 时返回 True。

    查询失败（items is None）或缺少分卷信息（not volumes）时一律返回 False，
    绝不把查询失败当作零章节。
    """
    if items is None or not volumes or len(items) != 0:
        return False
    _, covered = _chapter_coverage(items, volumes)
    return len(covered) == len(volumes)


def _parse_positive_int(val) -> int | None:
    """将正整数或纯数字字符串解析为正整数，排除 bool 和非正值。"""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    s = str(val).strip()
    if s.isdigit():
        num = int(s)
        return num if num > 0 else None
    return None


def _resolve_existing_volume_ordinal(
    existing_name: str,
    vol_meta: dict | None = None,
) -> tuple[int | None, str | None]:
    """综合界面分卷名与平台分卷元数据核对原卷序号，返回 (序号或None, 冲突原因或None)。"""
    ui_ord = extract_prefix_volume_ordinal(existing_name)
    ords = [ui_ord] if ui_ord is not None else []
    if vol_meta is not None:
        api_ord = _parse_positive_int(vol_meta.get("index"))
        api_name_ord = extract_prefix_volume_ordinal(vol_meta.get("volume_name") or "")
        for v in (api_ord, api_name_ord):
            if v is not None:
                ords.append(v)
    unique_ords = set(ords)
    if len(unique_ords) > 1:
        return None, "原默认分卷序号信息冲突，已停止自动改名，请刷新后台核对后再操作。"
    return (next(iter(unique_ords)) if unique_ords else None), None


def _require_default_rename_source(existing_name: str, pre_vols: list[dict] | None) -> str:
    """在执行默认卷原地改名前，强制核实唯一原卷 ID 与首卷序号，缺失或冲突时抛出 VolumeGuardError。"""
    if not pre_vols or len(pre_vols) != 1:
        raise VolumeGuardError("无法确认原默认分卷信息，已停止自动改名，请刷新后台核对后再操作。")
    vol0 = pre_vols[0]
    vid = str(vol0.get("volume_id") or "").strip()
    if not vid:
        raise VolumeGuardError("无法确认原默认分卷 ID，已停止自动改名，请刷新后台核对后再操作。")
    ord_val, conflict = _resolve_existing_volume_ordinal(existing_name, vol0)
    if conflict:
        raise VolumeGuardError(conflict)
    if ord_val is None:
        raise VolumeGuardError("平台未返回默认分卷序号，无法确认其为首卷，已停止自动改名，请刷新后台核对后再操作。")
    if ord_val != 1:
        raise VolumeGuardError(f"当前默认分卷为第 {ord_val} 卷而非首卷，已禁止自动改名，请核对后台分卷。")
    return vid


def _can_rename_default_volume(
    existing: list[str],
    target: str,
    *,
    allow_default_rename: bool,
    has_prior_actions: bool,
    reserved_indices: set[int],
    existing_volumes: list[dict] | None = None,
) -> bool:
    """严格判定是否允许把唯一默认占位首卷原地改名为 target。

    同时核对原卷序号：
      - 原卷明确为第 2 卷或更后时禁止改名；
      - 界面仅显示「默认」时必须通过平台返回的卷序号确认为第 1 卷，缺失或冲突时停止改名。
    """
    if not allow_default_rename or has_prior_actions:
        return False
    if len(existing) != 1 or 0 in reserved_indices:
        return False
    if not is_default_volume_name(existing[0]):
        return False
    if extract_volume_ordinal(target) is not None:
        return False
    target_ord = extract_prefix_volume_ordinal(target)
    if target_ord is not None and target_ord != 1:
        return False

    vol_meta: dict | None = None
    if existing_volumes is not None:
        if len(existing_volumes) != 1:
            raise VolumeGuardError("平台分卷数量与界面不一致，已停止自动改名，请刷新后台核对后再操作。")
        vol_meta = existing_volumes[0]

    ord_val, conflict = _resolve_existing_volume_ordinal(existing[0], vol_meta)
    if conflict:
        raise VolumeGuardError(conflict)
    if ord_val is None:
        if existing_volumes is not None:
            raise VolumeGuardError("平台未返回默认分卷序号，无法确认其为首卷，已停止自动改名，请刷新后台核对后再操作。")
        return False
    return ord_val == 1


def _needs_default_volume_check(existing: list[str], targets: list[str]) -> bool:
    """判断当前输入是否存在触发「唯一默认首卷原地改名」的候选，需可靠确认是否零章节及首卷信息。"""
    if len(existing) != 1 or not is_default_volume_name(existing[0]):
        return False
    ex_ord = extract_prefix_volume_ordinal(existing[0])
    if ex_ord is not None and ex_ord != 1:
        return False
    if any(volume_names_match(existing[0], t) for t in targets):
        return False
    for t in targets:
        if extract_volume_ordinal(t) is not None:
            continue
        t_ord = extract_prefix_volume_ordinal(t)
        return t_ord is None or t_ord == 1
    return False


def plan_volume_actions(
    existing: list[str],
    targets: list[str],
    *,
    allow_default_rename: bool = False,
    existing_volumes: list[dict] | None = None,
) -> dict:
    """统一规划分卷操作，明确区分保留（matched）、改名（to_rename）和新建（to_create）。

    规则：
      1. 先为所有明确匹配的目标保留原卷，防止后续目标误改已匹配分卷或来回改名；
      2. 仅当可靠确认零章节（allow_default_rename=True）、平台仅有一个默认占位首卷、
         目标是首卷且原卷未被其他目标使用时，才规划原地改名；
      3. 拒绝同名异卷、同卷异名、超长卷名和无法确认的卷号。
    """
    for target in targets:
        # 截断后可能命中另一卷，不能用输入框上限来决定卷名是否相同。
        if len(extract_pure_volume_name(target)) > MAX_VOLUME_NAME_LEN:
            raise ValueError(f"「{target}」的卷名超过 {MAX_VOLUME_NAME_LEN} 字，请缩短后再新建。")

    reserved_indices: set[int] = set()
    matched: list[str] = []
    unmatched_targets: list[str] = []
    for target in targets:
        hits = [idx for idx, n in enumerate(existing) if volume_names_match(n, target)]
        if len(hits) > 1:
            raise ValueError(f"分卷「{target}」存在歧义，请核对卷号和卷名。")
        if hits:
            reserved_indices.add(hits[0])
            matched.append(target)
        else:
            unmatched_targets.append(target)

    virtual_names = list(existing)
    to_rename: list[dict] = []
    to_create: list[str] = []

    for target in unmatched_targets:
        hits = [n for n in virtual_names if volume_names_match(n, target)]
        if len(hits) > 1:
            raise ValueError(f"分卷「{target}」存在歧义，请核对卷号和卷名。")
        if hits:
            continue
        if extract_volume_ordinal(target) is not None:
            raise ValueError(f"找不到指定分卷「{target}」，新建时请提供卷名。")

        if _can_rename_default_volume(
            existing,
            target,
            allow_default_rename=allow_default_rename,
            has_prior_actions=bool(matched or to_rename or to_create),
            reserved_indices=reserved_indices,
            existing_volumes=existing_volumes,
        ):
            old_name = existing[0]
            to_rename.append({"index": 0, "old": old_name, "new": target})
            if extract_prefix_volume_ordinal(target) is None:
                virtual_names[0] = f"第1卷：{extract_pure_volume_name(target)}"
            else:
                virtual_names[0] = target
            continue

        ordinal = extract_prefix_volume_ordinal(target)
        if ordinal is not None:
            numbers = [extract_prefix_volume_ordinal(n) for n in virtual_names]
            if (ordinal in numbers
                    or any(normalize_volume_key(n) == normalize_volume_key(target) for n in virtual_names)
                    or None in numbers
                    or ordinal != max(numbers, default=0) + 1):
                raise ValueError(f"「{target}」与已有分卷或下一卷的卷号冲突，请核对目录和平台分卷。")
        elif any(normalize_volume_key(n) == normalize_volume_key(target) for n in virtual_names):
            raise ValueError(f"「{target}」与已有分卷重名，请核对目录和平台分卷。")

        to_create.append(target)
        virtual_names.append(target)

    return {
        "matched": matched,
        "to_rename": to_rename,
        "to_create": to_create,
    }


def plan_volume_creation(
    existing: list[str],
    targets: list[str],
    *,
    allow_default_rename: bool = False,
) -> list[str]:
    """兼容旧接口：返回待改名 + 待新建的目标分卷名列表。"""
    plan = plan_volume_actions(existing, targets, allow_default_rename=allow_default_rename)
    return [item["new"] for item in plan["to_rename"]] + list(plan["to_create"])


def infer_volume_names_from_dir(directory: Path) -> list[str]:
    """扫描章节根目录下的直接子文件夹，按自然排序提取保留卷号的分卷列表。"""
    from fanqie_upload import natural_sort_key

    directory = Path(directory)
    if not directory.is_dir():
        return []
    subdirs = [p for p in directory.iterdir() if p.is_dir() and not p.name.startswith(".")]
    subdirs.sort(key=natural_sort_key)

    result: list[str] = []
    seen: set[str] = set()
    for sub in subdirs:
        pure = volume_target(sub.name)
        key = normalize_full_volume_name(pure)
        if pure and key not in seen:
            seen.add(key)
            result.append(pure)
    return result


ALL_VOLUMES_OPTION_LABEL = "全部分卷（不限）"


def build_delete_volume_options(raw_vols: list | None) -> list[tuple[str, str | None]]:
    """将平台分卷缓存或接口列表转为「批量删章」下拉框选项。

    返回 [(显示文本, 传给删除接口的精确标识或 None), ...]，第 0 项固定为「全部分卷（不限）」。
    优先绑定唯一 volume_id（若存在），其次保留平台原始完整分卷名，杜绝手打拼错或填串框。
    """
    options: list[tuple[str, str | None]] = [(ALL_VOLUMES_OPTION_LABEL, None)]
    seen_labels: set[str] = set()
    for v in raw_vols or []:
        if isinstance(v, dict):
            label = (v.get("volume_name") or v.get("text") or "").strip()
            vid = str(v.get("volume_id") or "").strip() or None
        else:
            label = str(v or "").strip()
            vid = None
        if not label or label in seen_labels:
            continue
        seen_labels.add(label)
        options.append((label, vid or label))
    return options


async def run_fetch_volumes_session(book_id: str, *, headless: bool = False) -> list[dict]:
    """拉取指定作品的真实分卷列表（含 volume_id 与 volume_name），供删章下拉框使用。"""
    from playwright.async_api import async_playwright
    from fanqie_upload import close_browser_safely, create_context, fetch_chapter_items

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            _items, _seed, vols = await fetch_chapter_items(page, book_id)
            return list(vols or [])
        finally:
            await close_browser_safely(browser)


def build_target_volumes_for_files(files: list[Path], base_dir: Path | None = None) -> list[str | None]:
    """子目录或直接选中的分卷目录决定目标卷。普通平铺目录不主动切卷。"""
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
                    vol_name = volume_target(rel.parts[0]) or None
                else:
                    bname = base_resolved.name
                    if re.search(r"(^\d+[_.\-\s]|卷|番外)", bname):
                        vol_name = volume_target(bname) or None
            except ValueError:
                pass
        else:
            pname = parent.name
            if re.search(r"(^\d+[_.\-\s]|卷|番外)", pname):
                vol_name = volume_target(pname) or None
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
            extra = "，请先为当前卷添加章节后再新建" if ("无章节" in toast or "空" in toast) else ""
            raise RuntimeError(f"无法新建分卷「{pure_name}」（平台提示: {toast}{extra}）")
        raise RuntimeError(
            f"无法新建分卷「{pure_name}」：未出现分卷名输入框"
            f"（番茄平台同一时间仅允许存在 1 个空白分卷，请先为当前卷添加章节后再新建）"
        )
    await inp.fill(pure_name)
    await page.wait_for_timeout(200)

    confirm_icon = modal.locator("i.tomato-confirm").first
    await confirm_icon.wait_for(state="visible", timeout=5000)
    await confirm_icon.click()
    await page.wait_for_timeout(500)


async def _rename_volume_in_modal(page, modal_sel: str, item_locator, pure_name: str) -> None:
    """在已打开的分卷弹窗内点击某分卷行的编辑图标，将其改名为 pure_name 并点对勾确认。

    番茄分卷行的编辑图标 i.tomato-edit 默认通过 CSS :hover 显隐，必须先 hover 该行再点击。
    """
    modal = page.locator(modal_sel).first
    try:
        await item_locator.hover()
        await page.wait_for_timeout(250)
    except Exception:
        pass
    edit_icon = item_locator.locator("i.tomato-edit").first
    try:
        await edit_icon.wait_for(state="visible", timeout=3000)
        await edit_icon.click()
    except Exception:
        await edit_icon.click(force=True)
    await page.wait_for_timeout(400)

    inp = modal.locator(
        'input[placeholder="请输入分卷名字"], .chapter-volume-list-item-edit input, .editor-volume-list-item-edit input'
    ).first
    await inp.wait_for(state="visible", timeout=5000)
    await inp.fill("")
    await inp.fill(pure_name[:MAX_VOLUME_NAME_LEN])
    await page.wait_for_timeout(200)

    confirm_icon = modal.locator("i.tomato-confirm").first
    await confirm_icon.wait_for(state="visible", timeout=5000)
    await confirm_icon.click()
    await page.wait_for_timeout(500)


async def _close_modal_quietly(modal, btn_sel: str = 'button:has-text("取消")') -> None:
    """尽量关闭分卷弹窗，避免残留遮罩影响后续跳转或重试。"""
    try:
        await modal.locator(btn_sel).first.click()
        await modal.wait_for(state="hidden", timeout=5000)
    except Exception:
        pass


async def _confirm_empty_book_status(page, book_id: str | None) -> tuple[bool, list[dict]]:
    """通过平台章节与分卷清单可靠确认作品是否零章节。查询失败或不完整时立即抛异常停止。"""
    if not book_id:
        raise RuntimeError("无法可靠确认作品章节数，已停止自动改名默认分卷，请刷新后台核对后再操作。")
    from fanqie_upload import fetch_chapter_items

    try:
        items, _, vols = await fetch_chapter_items(page, book_id)
    except Exception as exc:
        raise RuntimeError(
            "无法可靠确认作品章节数，已停止自动改名默认分卷，请刷新后台核对后再操作。"
        ) from exc
    if items is None or not vols:
        raise RuntimeError("无法可靠确认作品章节数，已停止自动改名默认分卷，请刷新后台核对后再操作。")
    _, covered = _chapter_coverage(items, vols)
    if len(covered) != len(vols):
        raise RuntimeError("平台分卷或章节清单不完整，已停止自动改名默认分卷，请刷新后台核对后再操作。")
    return is_confirmed_empty_book(items, vols), list(vols)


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


async def _verify_saved_volume_on_platform(
    page,
    book_id: str,
    target_name: str,
    *,
    did_rename: bool = False,
    expected_volume_id: str | None = None,
) -> tuple[list[str], dict]:
    """保存后重新读取平台分卷列表，核实目标分卷已落地（改名时强制核实卷数、首卷序号与原卷 ID）。"""
    from fanqie_upload import fetch_chapter_items

    _, _, volumes = await fetch_chapter_items(page, book_id)
    after = [v.get("volume_name") or "" for v in volumes or []]
    if did_rename:
        exp_id = str(expected_volume_id or "").strip()
        if not exp_id:
            raise VolumeGuardError("缺少原默认分卷 ID，无法核实改名结果")
        if len(volumes or []) != 1:
            raise VolumeGuardError(f"改名后平台分卷数为 {len(volumes or [])}，与预期唯一首卷不符")
        vol0 = volumes[0]
        actual_id = str(vol0.get("volume_id") or "").strip()
        if actual_id != exp_id:
            raise VolumeGuardError(f"改名后分卷 ID（{actual_id or '缺失'}）与原默认卷 ID（{exp_id}）不一致")
        vname = (vol0.get("volume_name") or "").strip()
        ord_val, conflict = _resolve_existing_volume_ordinal(vname, vol0)
        if conflict:
            raise VolumeGuardError(conflict)
        if ord_val != 1:
            raise VolumeGuardError(f"改名后分卷序号为 {ord_val or '缺失'}，与预期首卷不符")
        bare_first_match = (
            extract_prefix_volume_ordinal(vname) is None
            and normalize_volume_key(vname) == normalize_volume_key(target_name)
        )
        if not volume_names_match(vname, target_name) and not bare_first_match:
            raise VolumeGuardError(f"改名后平台分卷名为「{vname or '空'}」，与目标「{target_name}」不符")
        return after, vol0
    resolved = resolve_unique_volume(volumes or [], target_name)
    return after, resolved


async def ensure_editor_volume(
    page,
    target_vol_name: str,
    *,
    book_id: str | None = None,
    allow_default_rename: bool | None = None,
    pre_vols: list[dict] | None = None,
) -> tuple[bool, bool]:
    """在新建章节编辑器页确保当前所属分卷精确匹配 target_vol_name。

    与手动建卷共用 plan_volume_actions 判断：
      - 严格精确匹配（避免把「归途续篇」误当成「归途」）；若列表出现多个同名歧义项则中止；
      - 仅当可靠确认零章节、仅有一个默认占位首卷且目标是首卷并确认原卷 ID 时，才原地改名默认卷，
        保存后重新读取平台状态强制核实原卷 ID 与目标卷名；
      - 查询失败、原卷 ID 缺失、序号冲突或保存后 ID 不一致时立即抛出 VolumeGuardError 停止发布。
    返回 (是否成功, 是否新建/改名了分卷)。
    """
    pure_target = extract_pure_volume_name(target_vol_name)
    if not pure_target:
        return True, False

    vol_label = page.locator(".publish-header-volume-name").first
    modal_sel = ".editor-volume.byte-modal"
    modal = page.locator(modal_sel).first

    async def _open_editor_modal() -> None:
        await _dismiss_editor_tour(page)
        trigger = page.locator(".publish-header-volume-wrap-info-title").first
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

    async def _find_matching_items() -> list[tuple[int, str]]:
        items = modal.locator(".editor-volume-list-item-normal")
        cnt = await items.count()
        names.clear()
        hits: list[tuple[int, str]] = []
        for idx in range(cnt):
            txt = (await items.nth(idx).locator("span").first.inner_text()).strip()
            names.append(txt)
            if volume_names_match(txt, target_vol_name):
                hits.append((idx, txt))
        return hits

    # 2026-12-20 复审：当前卷和目标卷可能同名，仅读标题无法排除另外一卷。
    await _open_editor_modal()

    created = False
    did_rename = False
    rename_old_name = ""
    expected_vol_id = ""
    known_pre_vols: list[dict] | None = list(pre_vols) if pre_vols is not None else None
    names: list[str] = []

    async def _abort_if_ambiguous(cur_hits: list[tuple[int, str]]) -> None:
        if len(cur_hits) > 1:
            await _close_modal_quietly(modal)
            dup_names = "、".join(t for _, t in cur_hits)
            raise RuntimeError(
                f"编辑器分卷列表中「{pure_target}」存在歧义（同时匹配：{dup_names}），已中止以防发错卷"
            )

    hits = await _find_matching_items()
    await _abort_if_ambiguous(hits)

    if not hits:
        can_rename = allow_default_rename
        need_check = _needs_default_volume_check(names, [target_vol_name])
        if need_check and (can_rename is None or (can_rename is True and known_pre_vols is None)):
            editor_url = getattr(page, "url", "")
            await _close_modal_quietly(modal)
            can_rename, known_pre_vols = await _confirm_empty_book_status(page, book_id)
            if editor_url:
                from fanqie_upload import wait_for_editor_ready
                await page.goto(editor_url)
                await wait_for_editor_ready(page)
            await _open_editor_modal()
            hits = await _find_matching_items()
            await _abort_if_ambiguous(hits)

    if not hits:
        try:
            plan = plan_volume_actions(
                names,
                [target_vol_name],
                allow_default_rename=bool(can_rename),
                existing_volumes=known_pre_vols,
            )
        except VolumeGuardError:
            await _close_modal_quietly(modal)
            raise
        except ValueError as exc:
            await _close_modal_quietly(modal)
            raise RuntimeError(str(exc)) from exc

        if plan["to_rename"]:
            act = plan["to_rename"][0]
            if act["index"] >= len(names) or names[act["index"]] != act["old"]:
                await _close_modal_quietly(modal)
                raise VolumeGuardError(f"默认分卷状态已变化，无法安全改名「{act['old']} → {act['new']}」")
            try:
                expected_vol_id = _require_default_rename_source(act["old"], known_pre_vols)
            except VolumeGuardError:
                await _close_modal_quietly(modal)
                raise
            if not book_id:
                await _close_modal_quietly(modal)
                raise VolumeGuardError("缺少作品 ID，保存后无法复核原卷 ID，已禁止自动改名默认分卷。")
            rename_old_name = act["old"]
            logger.info(f"  检测到零章新书默认分卷，原地改名：{act['old']} → {act['new']}")
            items = modal.locator(".editor-volume-list-item-normal")
            await _rename_volume_in_modal(page, modal_sel, items.nth(act["index"]), pure_target)
            did_rename = True
        elif plan["to_create"]:
            logger.info(f"  编辑器中未找到分卷「{pure_target}」，自动新建分卷…")
            await _add_volume_in_modal(
                page,
                modal_sel,
                ".editor-volume-footer-add-volume",
                pure_target,
            )
        created = True
        hits = await _find_matching_items()
        if did_rename and not hits and len(names) == 1:
            # 平台若仅渲染无前缀纯卷名（如「默认 → 争命」），原卷已核实为唯一首卷，
            # 仅当无前缀且纯卷名完全一致时才放行，随后仍由平台重读复核 ID 与 index==1。
            if (extract_prefix_volume_ordinal(names[0]) is None
                    and normalize_volume_key(names[0]) == normalize_volume_key(target_vol_name)):
                hits = [(0, names[0])]
        if len(hits) != 1 or (did_rename and len(names) != 1):
            await _close_modal_quietly(modal)
            err_cls = VolumeGuardError if did_rename else RuntimeError
            raise err_cls(f"新建/改名分卷「{pure_target}」后未能唯一确认该分卷（命中 {len(hits)} 项）")

    idx = hits[0][0]
    item = modal.locator(".editor-volume-list-item-normal").nth(idx)
    await item.click()
    await page.wait_for_timeout(300)

    ok_btn = modal.locator(".editor-volume-footer-buttons button.byte-btn-primary").first
    await ok_btn.click()
    await modal.wait_for(state="hidden", timeout=8000)
    await page.wait_for_timeout(500)

    new_text = (await vol_label.inner_text()).strip()
    if normalize_full_volume_name(new_text) != normalize_full_volume_name(hits[0][1]):
        err_cls = VolumeGuardError if did_rename else RuntimeError
        raise err_cls(f"切换分卷未生效：期望「{hits[0][1]}」，实际「{new_text}」")

    if did_rename:
        from fanqie_upload import wait_for_editor_ready
        editor_url = getattr(page, "url", "")
        try:
            _, resolved = await _verify_saved_volume_on_platform(
                page, book_id, target_vol_name, did_rename=True, expected_volume_id=expected_vol_id
            )
            new_text = resolved.get("volume_name") or new_text
        except Exception as exc:
            raise VolumeGuardError(
                f"未确认分卷改名「{rename_old_name} → {target_vol_name}」已保存（{exc}），请刷新后台核对后再操作。"
            ) from exc
        if editor_url:
            await page.goto(editor_url)
            await wait_for_editor_ready(page)

    if did_rename:
        logger.info(f"  已核实默认分卷改名：{rename_old_name} → {new_text}")
    else:
        logger.info(f"  已切换当前章节分卷 -> 「{new_text}」" + ("（自动新建）" if created else ""))
    return True, created


async def create_volumes_on_manage_page(
    page,
    book_id: str,
    volume_names: list[str],
    *,
    dry_run: bool = False,
) -> dict:
    """平台仅允许一个空卷。预览显示所有待改名/待新建分卷，执行只处理第一个并重新拉取平台列表。"""
    from fanqie_upload import CHAPTER_MANAGE_URL_TPL, goto_with_login_retry

    clean_targets = [name for name in map(volume_target, volume_names) if name]
    url = CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)
    modal_sel = ".chapter-volume.byte-modal"
    modal = page.locator(modal_sel).first

    async def _open_manage_modal() -> list[str]:
        if not await goto_with_login_retry(page, url):
            raise RuntimeError("未登录或登录态已失效，请先重新登录")
        await page.wait_for_selector("button:has-text('编辑分卷')", timeout=15000)
        await page.wait_for_timeout(800)
        await page.locator("button:has-text('编辑分卷')").first.click()
        await modal.wait_for(state="visible", timeout=8000)
        await page.wait_for_timeout(500)
        spans = modal.locator(".chapter-volume-list-item-normal span")
        cnt = await spans.count()
        return [(await spans.nth(i).inner_text()).strip() for i in range(cnt)]

    existing = await _open_manage_modal()
    allow_default_rename = False
    pre_vols: list[dict] | None = None
    modal_open = True

    if _needs_default_volume_check(existing, clean_targets):
        await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
        modal_open = False
        allow_default_rename, pre_vols = await _confirm_empty_book_status(page, book_id)

    try:
        plan = plan_volume_actions(
            existing,
            clean_targets,
            allow_default_rename=allow_default_rename,
            existing_volumes=pre_vols,
        )
    except Exception:
        if modal_open:
            await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
        raise
    to_rename_pairs = [(item["old"], item["new"]) for item in plan["to_rename"]]
    to_create = list(plan["to_create"])

    if dry_run or (not plan["to_rename"] and not to_create):
        if modal_open:
            await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
        return {
            "existing": existing,
            "to_rename": to_rename_pairs,
            "renamed": [],
            "to_create": to_create,
            "created": [],
            "after": existing,
        }

    if not modal_open:
        existing = await _open_manage_modal()
        modal_open = True
        try:
            plan = plan_volume_actions(
                existing,
                clean_targets,
                allow_default_rename=allow_default_rename,
                existing_volumes=pre_vols,
            )
        except Exception:
            await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
            raise
        to_rename_pairs = [(item["old"], item["new"]) for item in plan["to_rename"]]
        to_create = list(plan["to_create"])
        if not plan["to_rename"] and not to_create:
            await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
            return {
                "existing": existing,
                "to_rename": to_rename_pairs,
                "renamed": [],
                "to_create": to_create,
                "created": [],
                "after": existing,
            }

    did_rename = bool(plan["to_rename"])
    expected_vol_id = ""
    if did_rename:
        act = plan["to_rename"][0]
        if act["index"] >= len(existing) or existing[act["index"]] != act["old"]:
            await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
            raise VolumeGuardError(f"默认分卷状态已变化，无法安全改名「{act['old']} → {act['new']}」")
        try:
            expected_vol_id = _require_default_rename_source(act["old"], pre_vols)
        except VolumeGuardError:
            await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
            raise
        action_target = act["new"]
        old_name = act["old"]
        pure_name = extract_pure_volume_name(action_target)
        logger.info(f"  默认分卷改名：{old_name} → {action_target}")
        row_items = modal.locator(".chapter-volume-list-item-normal")
        await _rename_volume_in_modal(page, modal_sel, row_items.nth(act["index"]), pure_name)
    else:
        action_target = to_create[0]
        old_name = ""
        pure_name = extract_pure_volume_name(action_target)
        logger.info(f"  新建分卷: {action_target}")
        await _add_volume_in_modal(
            page, modal_sel,
            ".chapter-volume-footer-add-volume", pure_name,
        )

    ok_btn = modal.locator(".chapter-volume-footer-buttons button.byte-btn-primary").first
    if await ok_btn.is_disabled():
        await _close_modal_quietly(modal, ".chapter-volume-footer-buttons button:has-text('取消')")
        raise RuntimeError(
            "「确定」按钮已禁用，请检查是否已有空白分卷，先为当前卷添加章节。"
        )
    await ok_btn.click()
    try:
        await modal.wait_for(state="hidden", timeout=10000)
        after, resolved = await _verify_saved_volume_on_platform(
            page, book_id, action_target, did_rename=did_rename, expected_volume_id=expected_vol_id
        )
    except Exception as exc:
        label = f"{old_name} → {action_target}" if did_rename else action_target
        raise RuntimeError(f"未确认分卷「{label}」已保存（{exc}），请刷新后台核对后再操作。") from exc

    resolved_name = resolved.get("volume_name") or action_target
    return {
        "existing": existing,
        "to_rename": to_rename_pairs,
        "renamed": [(old_name, resolved_name)] if did_rename else [],
        "to_create": to_create,
        "created": [] if did_rename else [action_target],
        "after": after,
    }


def verify_confirmed_delete_targets(
    current_matched: list[dict],
    confirmed_items: list[dict],
    *,
    confirmed_volume_id: str | None = None,
) -> list[dict]:
    """在真正删除前复核平台最新匹配清单与用户确认清单是否完全一致。

    锁定 (volume_id, item_id) 与标题，任何新增、消失、改名或跨卷漂移均抛 DeleteTargetDriftError，
    防止删除未经用户确认的章节。
    """
    if not confirmed_items:
        raise ValueError("已确认待删清单为空，无法执行删除")

    def _sig(ch: dict) -> tuple[str, str]:
        vid = str(ch.get("volume_id") or "").strip()
        iid = str(ch.get("item_id") or "").strip()
        return vid, iid

    confirmed_map: dict[tuple[str, str], dict] = {}
    for ch in confirmed_items:
        vid, iid = _sig(ch)
        if not iid:
            raise ValueError(f"待删章节「{ch.get('title') or ''}」缺少 item_id，无法锁定目标身份")
        if confirmed_volume_id and vid != str(confirmed_volume_id).strip():
            raise DeleteTargetDriftError(
                f"章节「{ch.get('title') or iid}」所属卷 ID({vid}) 与确认分卷({confirmed_volume_id})不一致"
            )
        confirmed_map[(vid, iid)] = ch

    current_map: dict[tuple[str, str], dict] = {}
    for ch in current_matched:
        vid, iid = _sig(ch)
        if not iid:
            raise DeleteTargetDriftError(f"平台章节「{ch.get('title') or ''}」缺少 item_id，请重新预览")
        current_map[(vid, iid)] = ch

    added = [current_map[k] for k in current_map if k not in confirmed_map]
    removed = [confirmed_map[k] for k in confirmed_map if k not in current_map]
    renamed = [
        (confirmed_map[k], current_map[k])
        for k in confirmed_map
        if k in current_map
        and (confirmed_map[k].get("title") or "").strip()
        != (current_map[k].get("title") or "").strip()
    ]

    if added or removed or renamed:
        parts: list[str] = []
        if added:
            sample = "、".join(c.get("title") or c.get("item_id", "") for c in added[:3])
            parts.append(f"新增 {len(added)} 章（如 {sample}）")
        if removed:
            sample = "、".join(c.get("title") or c.get("item_id", "") for c in removed[:3])
            parts.append(f"缺失 {len(removed)} 章（如 {sample}）")
        if renamed:
            old_c, new_c = renamed[0]
            parts.append(f"标题变化 {len(renamed)} 章（如 {old_c.get('title')} -> {new_c.get('title')}）")
        raise DeleteTargetDriftError(
            "平台章节清单自预览确认后已发生变化（" + "；".join(parts) + "），已中止删除，请重新预览并确认"
        )

    # 严格返回用户确认清单内的目标（按章号倒序）
    locked = list(confirmed_items)
    locked.sort(key=lambda x: x["chapter_num"], reverse=True)
    return locked


def match_table_row_identity(
    rows_info: list[dict],
    target_item_id: str,
    target_title: str,
) -> tuple[int, str]:
    """在当前页表格行快照中严格核验目标章节行身份（禁止仅凭章号模糊命中）。

    rows_info 每项形如: {"row_idx": int, "title": str, "item_id": str}
    返回值：
      (row_idx >= 0, "ok")             -> 唯一确认命中该行
      (-1, "not_on_page")              -> 当前页无此章，可继续翻页
      (-2, "具体冲突/无法确认原因")     -> 身份冲突或无法唯一确认，必须立即停止删除
    """
    tid = str(target_item_id or "").strip()
    ttitle = (target_title or "").strip()
    if not tid or not ttitle:
        return -2, "目标章节缺少 item_id 或标题，拒绝删除"

    # 1. 优先按行内提取到的 item_id 精确匹配
    id_hits = [r for r in rows_info if str(r.get("item_id") or "").strip() == tid]
    if len(id_hits) > 1:
        return -2, f"当前页出现 {len(id_hits)} 行相同 item_id({tid})，无法唯一确认"
    if len(id_hits) == 1:
        row = id_hits[0]
        rtitle = (row.get("title") or "").strip()
        if rtitle != ttitle:
            return (
                -2,
                f"item_id={tid} 对应行标题为「{rtitle}」，与确认标题「{ttitle}」不一致，已中止以防误删",
            )
        return int(row["row_idx"]), "ok"

    # 当前页唯一的同名行也可能属于另一章，不能用标题替代稳定 ID。
    if any(not str(r.get("item_id") or "").strip()
           and (r.get("title") or "").strip() == ttitle for r in rows_info):
        return -2, f"同名章节「{ttitle}」缺少章节 ID，无法核实身份，已停止删除"

    return -1, "not_on_page"


def interpret_delete_response(status: int, body_text: str) -> tuple[str, str]:
    """解析番茄删除章节 HTTP 接口的业务结果。

    返回 (state, detail)，state 为 'ok' / 'fail' / 'unknown'。
    即使前端弹窗已关闭，只要接口返回 HTTP>=400 或 JSON code!=0 一律判 'fail'。
    """
    if status >= 400:
        return "fail", f"删除接口 HTTP {status}"
    raw = (body_text or "").strip()
    if not raw:
        return "unknown", "删除接口返回空响应体"
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return "unknown", f"删除接口响应非 JSON: {raw[:80]}"
    if not isinstance(data, dict) or "code" not in data:
        return "unknown", f"删除接口响应缺少 code 字段: {raw[:80]}"

    code = data.get("code")
    msg = (
        data.get("message")
        or data.get("msg")
        or (data.get("data") if isinstance(data.get("data"), str) else "")
        or ""
    )
    if code == 0 or str(code) == "0":
        return "ok", "接口返回 code=0"
    return "fail", f"接口拒绝(code={code})" + (f": {msg}" if msg else "")


def _chapter_coverage(items, volumes):
    """返回实际可见的章节 ID 和经卷内总数核实的分卷 ID。"""
    # 分卷列表丢失时抓取可能退化成只查当前卷。只有目标卷被完整读取，
    # 且每行都有可核实的 ID，才能根据“不在列表中”判定删除成功。
    remaining_ids = set()
    counts: dict[str, int] = {}
    for it in items:
        iid = str(it.get("item_id") or "").strip()
        vid = str(it.get("volume_id") or "").strip()
        counts[vid] = counts.get(vid, 0) + 1
        if iid:
            remaining_ids.add(iid)
    # ID 缺失或重复时，章数相等也可能是漏了另一章。
    if len(remaining_ids) != len(items):
        return remaining_ids, set()
    covered = set()
    for vol in volumes or []:
        vid = str(vol.get("volume_id") or "").strip()
        if vid and str(vol.get("item_count")) == str(counts.get(vid, 0)):
            covered.add(vid)
    return remaining_ids, covered


def _require_full_inventory(items, volumes):
    # 续发要推算全书末章，比只查指定卷的删章对账更严格。
    _, covered = _chapter_coverage(items, volumes)
    if (not volumes or len(covered) != len(volumes)
            or any(str(it.get("volume_id") or "").strip() not in covered for it in items)):
        raise RuntimeError("平台分卷或章节列表不完整，无法确定末章，已停止续发。请刷新作品后重试。")


def reconcile_deleted_targets(
    attempted_ok: list[dict],
    attempted_unconfirmed: list[dict],
    existing_failed: list[tuple[dict, str]],
    after_items: list[dict] | None,
    *,
    after_volumes: list[dict] | None = None,
    reconcile_error: str | None = None,
) -> dict:
    """批末按 item_id 对账：核实本批宣称删除的章节是否真的从平台上消失。

    - 若批末重拉列表失败（after_items is None 或 reconcile_error 非空）：
      所有宣称成功或未确认的章节一律归入 unconfirmed，deleted 置空，绝不误报已删除。
    - 仍在平台的章节移入 failed，只有目标卷完整且章 ID 消失才计入 deleted。
    """
    failed = list(existing_failed)
    candidates = list(attempted_ok) + list(attempted_unconfirmed)

    if not candidates:
        return {"deleted": [], "failed": failed, "unconfirmed": [], "reconcile_error": None}
    if after_items is None or reconcile_error:
        err_msg = reconcile_error or "批末重新拉取章节列表失败，无法确认删除结果"
        return {
            "deleted": [],
            "failed": failed,
            "unconfirmed": candidates,
            "reconcile_error": err_msg,
        }

    remaining_ids, covered = _chapter_coverage(after_items, after_volumes)
    deleted: list[dict] = []
    unconfirmed: list[dict] = []

    for ch in candidates:
        iid = str(ch.get("item_id") or "").strip()
        if not iid:
            unconfirmed.append(ch)
        elif iid in remaining_ids:
            failed.append((ch, "批末对账发现该章仍在平台上（未真正删除）"))
        elif str(ch.get("volume_id") or "").strip() in covered:
            deleted.append(ch)
        else:
            unconfirmed.append(ch)

    return {
        "deleted": deleted,
        "failed": failed,
        "unconfirmed": unconfirmed,
        "reconcile_error": "目标分卷或章节列表不完整，请重新检查未确认的章节" if unconfirmed else None,
    }


async def _goto_manage_page_num(page, page_num: int) -> bool:
    """在章节管理页翻到指定页码（1 起）。"""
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

    item = page.locator(".arco-pagination-item, .byte-pagination-item").filter(
        has_text=re.compile(rf"^{page_num}$")
    ).first
    if await item.count() > 0 and await item.is_visible():
        await item.click()
        await page.wait_for_timeout(1200)
        return True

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


async def _await_delete_confirmation(page, confirm_modal, *, timeout_s: float = 10.0) -> tuple[str, str]:
    """点击删除确认按钮后等待平台业务接口响应，优先于弹窗关闭判定。

    返回 (state, detail)，state 为 'ok' / 'fail' / 'unconfirmed'。
    """
    verdict: dict[str, str] = {}
    grab_tasks: list = []

    def _on_response(resp):
        try:
            url = resp.url
            req_method = (resp.request.method or "").upper()
            if _DELETE_API_URL_RE.search(url) or (
                req_method in ("POST", "DELETE") and "delete" in url.lower()
            ):
                async def _grab(r=resp):
                    try:
                        txt = await r.text()
                    except Exception:
                        txt = ""
                    st, det = interpret_delete_response(r.status, txt)
                    if st in ("ok", "fail") and "state" not in verdict:
                        verdict["state"] = st
                        verdict["detail"] = det

                grab_tasks.append(asyncio.create_task(_grab()))
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        del_btn = confirm_modal.locator("button.arco-btn-primary").first
        await del_btn.click()

        deadline = time.monotonic() + timeout_s
        modal_closed_at: float | None = None

        while time.monotonic() < deadline:
            if verdict.get("state") == "fail":
                return "fail", verdict["detail"]

            try:
                modal_visible = await confirm_modal.is_visible()
            except Exception:
                modal_visible = False

            if not modal_visible and modal_closed_at is None:
                modal_closed_at = time.monotonic()

            if verdict.get("state") == "ok" and not modal_visible:
                return "ok", verdict["detail"]

            # 检查瞬态错误 toast（及时捕获拒绝文案）
            toast_err = await page.evaluate(r"""() => {
                const els = Array.from(document.querySelectorAll('.arco-message, .byte-message, .arco-notification'))
                    .filter(el => el.offsetWidth || el.offsetHeight);
                for (const el of els) {
                    const t = (el.innerText || '').trim();
                    if (/失败|不可|无法|禁止|错误|限制|异常|拒绝/.test(t)) return t;
                }
                return '';
            }""")
            if toast_err:
                return "fail", f"平台提示拒绝删除: {toast_err}"

            # 弹窗关闭后给接口响应留 2.5 秒宽限窗，避免盲等整个 timeout_s
            if modal_closed_at is not None and (time.monotonic() - modal_closed_at) >= 2.5:
                break

            await page.wait_for_timeout(200)

        # 再等待已在途的响应 body 抓取收尾
        if grab_tasks:
            await asyncio.wait(grab_tasks, timeout=max(0, deadline - time.monotonic()))

        if verdict.get("state") == "fail":
            return "fail", verdict["detail"]
        if verdict.get("state") == "ok":
            return "ok", verdict["detail"]

        if modal_closed_at is not None:
            return "unconfirmed", "弹窗已关闭但未收到明确的删除接口成功响应（待批末对账核实）"
        return "unconfirmed", "点击确认删除后超时未收到平台响应"
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass
        for t in grab_tasks:
            if not t.done():
                t.cancel()


async def _find_and_delete_row_in_current_volume(
    page,
    target_item_id: str,
    target_title: str,
    *, preview_only=False,
) -> tuple[str, str]:
    """按 ID 和完整标题定位目标行，预检只确认按钮可用，执行时才点击。"""
    await _goto_manage_page_num(page, 1)

    for _page_idx in range(1, 81):
        try:
            await page.wait_for_selector("tbody tr", timeout=10000)
        except Exception:
            return "fail", "当前分卷章节表格为空"

        rows_info = await page.evaluate(r"""() => {
            const trs = Array.from(document.querySelectorAll('tbody tr'));
            return trs.map((tr, idx) => {
                const td0 = tr.querySelector('td');
                const title = td0 ? (td0.innerText || '').trim() : '';
                const link = tr.querySelector('a[href*="/publish/"]');
                let itemId = '';
                if (link) {
                    const href = link.getAttribute('href') || '';
                    const m = href.match(/\/publish\/(\d+)/);
                    if (m) itemId = m[1];
                }
                return { row_idx: idx, title, item_id: itemId };
            });
        }""")

        match_idx, reason = match_table_row_identity(rows_info, target_item_id, target_title)
        if match_idx == -2:
            raise DeleteTargetDriftError(reason)

        if match_idx >= 0:
            # 分页异步刷新可能让 nth 指向另一行。核验后始终操作同一个 DOM 节点。
            row = await page.locator("tbody tr").nth(match_idx).element_handle()
            link = await row.query_selector('a[href*="/publish/"]')
            href = await link.get_attribute("href") if link else ""
            match = _PUBLISH_ITEM_ID_RE.search(href or "")
            cell = await row.query_selector("td")
            if (not match or match.group(1) != target_item_id or not cell
                    or (await cell.inner_text()).strip() != target_title):
                raise DeleteTargetDriftError(f"「{target_title}」所在行已变化，请重新预览")
            del_icon = await row.query_selector(".auto-editor-chapter-delete, .icon-delete, .tomato-delete")
            if (not del_icon or not await del_icon.is_visible() or not await del_icon.is_enabled()
                    or await del_icon.get_attribute("aria-disabled") == "true"
                    or "disabled" in (await del_icon.get_attribute("class") or "").lower()):
                return "blocked", f"「{target_title}」没有可用的删除按钮，请到作家后台核对权限和章节状态。"
            if preview_only:
                # 预检到这里为止，连删除确认弹窗也不打开。
                return "ready", ""

            await del_icon.click()
            confirm_modal = page.locator(".arco-modal.global-confirm-modal, .arco-modal").filter(
                has_text=re.compile(r"确定删除|删除该章节")
            ).first
            try:
                await confirm_modal.wait_for(state="visible", timeout=6000)
            except Exception:
                return "fail", "点击删除后未弹出确认框（可能受平台限制）"

            state, detail = await _await_delete_confirmation(page, confirm_modal)
            await page.wait_for_timeout(400)
            return state, detail

        next_btn = page.locator(".arco-pagination-item-next, .byte-pagination-item-next").first
        if await next_btn.count() == 0:
            break
        cls = (await next_btn.get_attribute("class")) or ""
        if "disabled" in cls:
            break
        await next_btn.click()
        await page.wait_for_timeout(1200)

    return "fail", f"翻页未找到目标章节（item_id={target_item_id}, {target_title}）"


async def delete_chapters_on_manage_page(
    page,
    book_id: str,
    chapter_spec: str,
    *,
    volume_name: str | None = None,
    confirmed_items: list[dict] | None = None,
    confirmed_volume_id: str | None = None,
    dry_run: bool = False,
    delay: float = 1.2,
    cancel_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict:
    """按章节号范围（如 '96-188'）批量删除番茄作家后台章节。

    安全机制：
    - 限定分卷时必须唯一解析为 volume_id，严格按 volume_id 筛选；无法确定或有歧义直接停止；
    - 传入 confirmed_items / confirmed_volume_id 时，执行前复核平台清单，漂移即抛 DeleteTargetDriftError；
    - 表格定位严格核验 (item_id, 完整标题)，绝不凭章号模糊命中；
    - 单章删除校验平台删除接口业务 code==0，批末重新拉取列表按 item_id 对账；
    - 删除失败或结果不明时立即停止，保留前面的章节。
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

    # 严格解析唯一目标分卷 ID（若用户指定了分卷或已锁定 confirmed_volume_id）
    target_vol: dict | None = None
    target_vol_id: str | None = None
    if confirmed_volume_id:
        target_vol = resolve_unique_volume(vols, str(confirmed_volume_id))
        target_vol_id = str(target_vol["volume_id"]).strip()
    elif volume_name:
        target_vol = resolve_unique_volume(vols, volume_name)
        target_vol_id = str(target_vol["volume_id"]).strip()

    matched: list[dict] = []
    seen_vols: list[str] = []
    for it in items:
        title = (it.get("title") or "").strip()
        cnum = chapter_title_num(title)
        vid = str(it.get("volume_id") or "").strip()
        vname = (it.get("volume_name") or "").strip()
        if vname and vname not in seen_vols:
            seen_vols.append(vname)
        if cnum is None or not _in_spec(cnum):
            continue
        if target_vol_id is not None:
            # 严格按 volume_id 筛选：缺失 volume_id 或不相等一律排除
            if vid != target_vol_id:
                continue
        matched.append({
            "chapter_num": cnum,
            "title": title,
            "volume_id": vid,
            "volume_name": vname,
            "status": it.get("status"),
            "item_id": str(it.get("item_id") or "").strip(),
        })

    # 按章号倒序排列（先删大章号，最安全；且与番茄后台默认倒序列表一致）
    matched.sort(key=lambda x: x["chapter_num"], reverse=True)

    if dry_run:
        error = None
        if matched:
            first = matched[0]
            try:
                if not first["item_id"] or not first["volume_id"]:
                    error = "首章缺少章节或分卷 ID，请刷新后重新预览。"
                elif len(vols or []) > 1 and not await select_volume(page, first["volume_name"]):
                    error = "无法切到目标分卷，请刷新后重新预览。"
                else:
                    state, detail = await _find_and_delete_row_in_current_volume(
                        page, first["item_id"], first["title"], preview_only=True)
                    if state != "ready":
                        error = detail
            except Exception as exc:
                error = f"未能核实首章删除按钮，请刷新后重试（{exc}）"
        return {
            "preflight_error": error,
            "total_fetched": len(items),
            "seen_volumes": seen_vols,
            "target_volume_id": target_vol_id,
            "target_volume_name": (target_vol.get("volume_name") if target_vol else None),
            "matched": matched,
            "deleted": [],
            "failed": [],
            "unconfirmed": [],
            "reconcile_error": None,
            "cancelled": False,
        }

    # 若调用方传入了用户确认过的清单，执行前严格复核漂移
    if confirmed_items is not None:
        targets = verify_confirmed_delete_targets(
            matched, confirmed_items, confirmed_volume_id=target_vol_id
        )
    else:
        if not matched:
            return {
                "total_fetched": len(items),
                "seen_volumes": seen_vols,
                "target_volume_id": target_vol_id,
                "target_volume_name": (target_vol.get("volume_name") if target_vol else None),
                "matched": [],
                "deleted": [],
                "failed": [],
                "unconfirmed": [],
                "reconcile_error": None,
                "cancelled": False,
            }
        for ch in matched:
            if not ch["item_id"]:
                raise ValueError(f"章节「{ch['title']}」缺少 item_id，无法安全删除")
        targets = matched

    for ch in targets:
        if not ch["volume_id"]:
            raise ValueError(f"「{ch['title']}」缺少分卷 ID，请刷新分卷后重新预览")

    url = CHAPTER_MANAGE_URL_TPL.format(book_id=book_id)
    if not await goto_with_login_retry(page, url):
        raise RuntimeError("未登录或登录态已失效，请先重新登录")
    await page.wait_for_selector("tr td", timeout=15000)
    await page.wait_for_timeout(800)

    attempted_ok: list[dict] = []
    attempted_unconfirmed: list[dict] = []
    failed: list[tuple[dict, str]] = []
    cancelled = False
    current_vol_selected: str | None = None
    total = len(targets)
    has_multi_vols = bool(vols and len(vols) > 1)

    stop_reason = None
    in_flight = None
    try:
        for idx, ch in enumerate(targets, 1):
            if cancel_check and cancel_check():
                logger.info("用户取消批量删除，已安全停止。")
                cancelled = True
                break

            title = ch["title"]
            vname = ch["volume_name"]
            iid = ch["item_id"]

            logger.info(f"[删章 {idx}/{total}] {title}（卷: {vname or '默认'}, id={iid}）")
            needs_switch = has_multi_vols and vname and vname != current_vol_selected
            if needs_switch and not await select_volume(page, vname):
                state, msg = "fail", f"切换到分卷「{vname}」失败"
            else:
                if needs_switch:
                    current_vol_selected = vname
                    await page.wait_for_timeout(1200)
                in_flight = ch
                state, msg = await _find_and_delete_row_in_current_volume(page, iid, title)
                in_flight = None

            if state == "ok":
                attempted_ok.append(ch)
                logger.info(f"  ✓ 接口确认已删除: {title}")
            elif state == "unconfirmed":
                attempted_unconfirmed.append(ch)
                # 断网时弹窗照样关闭。结果不明就停止派发，先核实已经提交的请求。
                stop_reason = f"「{title}」未收到明确的删除结果，已停止后续删除并转入对账。"
                logger.warning(f"{stop_reason}（{msg}）")
                break
            else:
                failed.append((ch, msg))
                # 尾章保留而前一章被删会产生无法按原位置补回的缺口。
                stop_reason = f"「{title}」删除失败，已停止后续删除。{msg}"
                logger.error(stop_reason)
                break

            if progress_cb:
                try:
                    progress_cb(idx, total)
                except Exception:
                    pass

            if delay > 0 and idx < total:
                if cancel_check and cancel_check():
                    logger.info("用户取消批量删除，已安全停止。")
                    cancelled = True
                    break
                await page.wait_for_timeout(int(delay * 1000))
    except DeleteTargetDriftError as exc:
        failed.append((ch, str(exc)))
        stop_reason = f"已停止删除：{exc}"
        logger.error(stop_reason)
    except Exception as exc:
        # 点击确认后也可能超时，不能把这章武断算成失败。切卷、等待期间
        # 的异常则不应把尚未点击的下一章纳入对账。
        if in_flight is not None:
            attempted_unconfirmed.append(in_flight)
        detail = (str(exc).strip() or "浏览器未响应").splitlines()[0]
        stop_reason = f"处理「{ch['title']}」时中断，已停止删除。请核对后台后再重试（{detail}）"
        logger.error(stop_reason)

    # 批末按 item_id 重新拉取平台章节列表对账
    after_items = after_volumes = None
    reconcile_err = None
    if attempted_ok or attempted_unconfirmed:
        try:
            after_items, _seed2, after_volumes = await fetch_chapter_items(page, book_id)
        except Exception as e:
            reconcile_err = f"批末重拉章节列表对账失败: {e}"
            logger.error(reconcile_err)

    rec = reconcile_deleted_targets(
        attempted_ok, attempted_unconfirmed, failed, after_items,
        after_volumes=after_volumes, reconcile_error=reconcile_err,
    )
    if rec["unconfirmed"]:
        logger.warning(f"批末对账未确认 {len(rec['unconfirmed'])} 章（未计入已删除）")
    else:
        logger.info(
            f"批末对账完成: 确认已删除 {len(rec['deleted'])} 章，失败 {len(rec['failed'])} 章"
        )

    return {
        "total_fetched": len(items),
        "seen_volumes": seen_vols,
        "target_volume_id": target_vol_id,
        "target_volume_name": (target_vol.get("volume_name") if target_vol else None),
        "matched": targets,
        "stop_reason": stop_reason,
        "unprocessed": total - len(attempted_ok) - len(attempted_unconfirmed) - len(failed),
        "deleted": rec["deleted"],
        "failed": rec["failed"],
        "unconfirmed": rec["unconfirmed"],
        "reconcile_error": rec["reconcile_error"],
        "cancelled": cancelled or bool(cancel_check and cancel_check()),
    }


def deletion_summary(result):
    counts = (("确认已删除", len(result["deleted"])), ("失败", len(result["failed"])),
              ("未确认", len(result["unconfirmed"])), ("未处理", result.get("unprocessed", 0)))
    lines = ["，".join(f"{label} {n} 章" for label, n in counts if n) or "未匹配到章节"]
    for key in ("stop_reason", "reconcile_error"):
        if result.get(key):
            lines.append("⚠ " + result[key])
    return "\n".join(lines)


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
    confirmed_items: list[dict] | None = None,
    confirmed_volume_id: str | None = None,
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
                confirmed_items=confirmed_items,
                confirmed_volume_id=confirmed_volume_id,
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
    """根据逗号分隔的每日时间点（如 '08:00,20:00'）计算严格大于 now 的下一次触发时刻。"""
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


def schedule_snapshot(items, volumes):
    """比较两次实际清单，不依赖接口返回顺序或只看末章号。"""
    _require_full_inventory(items, volumes)
    fields = ("item_id", "volume_id", "index", "pos", "title", "display_status", "timer_time")
    return (tuple(sorted(tuple(str(row.get(k)) for k in fields) for row in items)),
            tuple((str(v["volume_id"]), v.get("volume_name")) for v in volumes))


def check_platform_continuity(items: list[dict]) -> tuple[int, list[str]]:
    """发布前核查平台当前章节是否存在错位、中段缺号或重复章号。

    复用 fanqie_upload.audit_chapter_positions，避免重复实现体检逻辑。
    返回 (platform_max_num, issues)。issues 非空时调用方必须在首章提交前中止。
    """
    from fanqie_upload import DISPLAY_PENDING, audit_chapter_positions, chapter_title_num, compress_chapter_nums

    if not items:
        return 0, []

    issues: list[str] = []
    # 每日循环执行立即发布，即使排期顺序正确也不能抢在待发布章之前公开。
    pending = next((it for it in items if it.get("display_status") == DISPLAY_PENDING), None)
    if pending is not None:
        issues.append(f"「{pending.get('title')}」仍待发布，请等已有排期发布后再启动每日循环。")
    rep = audit_chapter_positions(items)
    if rep.get("pending_bad"):
        issues.append(f"平台未公开段有 {len(rep['pending_bad'])} 章位置与章号错位")
    # 体检会把可改写的驳回章也列入 misplaced_pub。续发按实际状态提示，
    # 避免把未公开的驳回章说成已发布，或重复报告同一章。
    published = [row for row in rep["misplaced_pub"] if not row.get("review_failed")]
    if published:
        nums = [row["num"] for row in published]
        issues.append(
            f"平台已发布段有 {len(published)} 章位置错位（章号 {compress_chapter_nums(nums)}）"
        )
    for key, label in (("reviewing", "审核中"), ("rejected", "审核未通过")):
        wrong = [row for row in rep[key] if row["wrong"]]
        if wrong:
            first = wrong[0]
            issues.append(f"{label}的章节有 {len(wrong)} 章错位，位置 {first['index']} 是「{first['title']}」")
    if rep.get("order_break"):
        ob = rep["order_break"]
        issues.append(f"平台读者顺序在位置 {ob['at']} 断裂（影响 {ob['affected']} 章）")
    if rep.get("sched_inverted"):
        issues.append(f"平台未公开段存在 {len(rep['sched_inverted'])} 章排期倒挂")
    if rep.get("sched_clash"):
        issues.append(f"平台未公开段存在 {len(rep['sched_clash'])} 个发布时刻冲突")

    # 额外检查已发布/待发布数字章号的中段缺号与重复章号
    seen: dict[int, int] = {}
    for it in items:
        cnum = chapter_title_num(it.get("title") or "")
        if cnum is not None:
            seen[cnum] = seen.get(cnum, 0) + 1

    max_num = max(seen.keys()) if seen else 0
    dups = sorted(n for n, cnt in seen.items() if cnt > 1)
    if dups:
        issues.append(f"平台存在重复章号：{compress_chapter_nums(dups)}")
    if max_num > 0:
        missing = sorted(set(range(1, max_num + 1)) - set(seen.keys()))
        if missing:
            issues.append(f"平台 1–{max_num} 章中段缺失章号：{compress_chapter_nums(missing)}")

    return max_num, issues


def select_next_local_chapters(
    files: list[Path],
    parsed: list[tuple],
    platform_max_num: int,
    batch_size: int,
    *,
    skipped_files: list[Path] | None = None,
) -> tuple[list[Path], list[tuple], int]:
    """按平台当前最大章号选出严格连续的下一批 batch_size 章。

    强制校验（任何一项不通过即抛 ValueError 在首章提交前中止）：
    1. 不允许存在 parse_md_files 跳过的不可读文件（否则可能静默跨过中间章节）；
    2. 不允许存在章号重复或顺序倒置（如 [12, 11]）；
    3. 必须严格从 platform_max_num + 1 开始逐章递增（如平台到 10 时，[12, 13] 缺 11、[11, 13] 缺 12 均中止）。
    """
    from fanqie_upload import compress_chapter_nums

    if batch_size <= 0:
        raise ValueError(f"每次发布章数必须为正整数，当前: {batch_size}")

    if skipped_files:
        names = "、".join(Path(f).name for f in skipped_files[:5])
        more = f" 等共 {len(skipped_files)} 个文件" if len(skipped_files) > 5 else ""
        raise ValueError(
            f"本地存在无法读取的章节文件（{names}{more}），为防静默跳章已中止，请修复文件权限/编码后重试"
        )

    pending: list[tuple[int, int]] = []  # (原索引, 章号)
    unnumbered: list[str] = []
    for idx, item in enumerate(parsed):
        cnum_raw = item[0]
        if cnum_raw is None:
            unnumbered.append(Path(files[idx]).name)
            continue
        try:
            cnum = int(cnum_raw)
        except (TypeError, ValueError):
            unnumbered.append(Path(files[idx]).name)
            continue
        if cnum > platform_max_num:
            pending.append((idx, cnum))

    if unnumbered:
        names = "、".join(unnumbered[:5])
        raise ValueError(f"本地目录存在无法解析章号的文件（{names}），请在文件名或首行标题中补全章号后重试")

    if not pending:
        return [], [], 0

    # 检查待发队列中的重复章号与倒序（必须在切片前全量检测，避免 [12, 11] 等错序混入）
    seen_nums: set[int] = set()
    dup_nums: list[int] = []
    out_of_order: list[str] = []
    prev_num: int | None = None
    for _, cnum in pending:
        if cnum in seen_nums:
            dup_nums.append(cnum)
        seen_nums.add(cnum)
        if prev_num is not None and cnum < prev_num:
            out_of_order.append(f"第{prev_num}章 -> 第{cnum}章")
        prev_num = cnum

    if dup_nums:
        raise ValueError(
            f"本地待发章节存在重复章号（{compress_chapter_nums(sorted(set(dup_nums)))}），已中止以防重发/错位"
        )
    if out_of_order:
        raise ValueError(
            f"本地待发章节存在倒序（{'；'.join(out_of_order[:3])}），已中止以防永久错位"
        )

    # 校验本批目标严格从 platform_max_num + 1 起逐章连续
    chosen = pending[:batch_size]
    expected = platform_max_num + 1
    missing_nums: list[int] = []
    for _, cnum in chosen:
        if cnum > expected:
            missing_nums.extend(range(expected, cnum))
        expected = max(expected, cnum) + 1

    if missing_nums:
        raise ValueError(
            f"本地待发章节不连续（平台末章为第{platform_max_num}章，缺失第 {compress_chapter_nums(missing_nums)} 章），"
            f"为避免在平台留下永久缺口，已在首章提交前中止"
        )

    remaining = max(0, len(pending) - len(chosen))
    return (
        [files[i] for i, _ in chosen],
        [parsed[i] for i, _ in chosen],
        remaining,
    )


async def run_local_schedule_once(
    directory: Path,
    book_id: str,
    batch_size: int,
    *,
    use_ai: bool = False,
    auto_volume: bool = False,
    auto_unique: bool = True,
    headless: bool = False,
    delay: int = 3,
    max_retries: int = 2,
    dry_run: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    err_tag_prefix: str = "local_sched",
) -> dict:
    """执行一轮「未签约作品本地定时发布」：先查平台缺口与本地连续性，再发布后续 batch_size 章。"""
    from playwright.async_api import async_playwright
    from fanqie_upload import (
        NEW_CHAPTER_URL_TPL, book_title_warning, daily_batch_size, require_chapter_dir,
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

    directory = require_chapter_dir(directory)
    batch_size = daily_batch_size(batch_size)
    raw_files = get_md_files(directory)
    if not raw_files:
        raise ValueError("章节文件夹中没有可读取的章节，请重新选择目录。")
    files, parsed = parse_md_files(raw_files)
    directory_chapters = parsed
    kept_set = set(files)
    skipped_files = [f for f in raw_files if f not in kept_set]
    if auto_unique:
        parsed = deduplicate_titles(parsed)

    async with async_playwright() as p:
        browser, context = await create_context(p, headless=headless)
        page = await context.new_page()
        try:
            items, _seed, _vols = await fetch_chapter_items(page, book_id)
            expected = schedule_snapshot(items, _vols)
            warning = book_title_warning(items, directory_chapters)
            if warning:
                raise ValueError(warning)
            max_num, plat_issues = check_platform_continuity(items)
            if plat_issues:
                raise RuntimeError(
                    "平台当前不适合立即续发，已停止：\n  · "
                    + "\n  · ".join(plat_issues)
                )

            sub_files, sub_parsed, remaining = select_next_local_chapters(
                files, parsed, max_num, batch_size, skipped_files=skipped_files
            )
            # 体检允许无章号的番外，但它仍占一个位置。若继续追加，下一轮才会报错位。
            if sub_parsed and len(items) != max_num:
                raise RuntimeError(
                    f"第{max_num + 1}章将排在全书第{len(items) + 1}个位置，已停止续发。"
                    "请核对平台上的番外、无章号章节和正文顺序。"
                )
            if dry_run or not sub_parsed:
                return {
                    "platform_max": max_num,
                    "selected": [(c[0], c[1]) for c in sub_parsed],
                    "remaining": remaining,
                    "success": 0,
                    "failed": 0,
                    "fail_list": [],
                    "cancelled": bool(cancel_check and cancel_check()),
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
                target_volumes=target_volumes, expected_schedule=expected,
            )
            await save_auth(context)
            return {
                "platform_max": max_num,
                "selected": [(c[0], c[1]) for c in sub_parsed],
                "remaining": remaining,
                "success": success,
                "failed": failed,
                "fail_list": fail_list,
                "cancelled": bool(cancel_check and cancel_check()),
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
    auto_volume: bool = False,
    auto_unique: bool = True,
    headless: bool = False,
    delay: int = 3,
    max_retries: int = 2,
    once: bool = False,
    dry_run: bool = False,
) -> None:
    """CLI 本地循环定时发布守护进程：按 times_str 每日自动接续立即发布 batch_size 章。"""
    from fanqie_upload import log_fail_list, daily_batch_size, require_chapter_dir

    batch_size = daily_batch_size(batch_size)
    directory = require_chapter_dir(directory)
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
        if res["failed"] or res.get("cancelled"):
            raise RuntimeError("本轮续发失败或取消，请核对后台和失败清单。")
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
        if res["failed"] > 0 or res.get("cancelled"):
            raise RuntimeError("本轮续发失败或取消，已停止循环，请核对后台和失败清单。")
        if res["remaining"] <= 0:
            logger.info("[本地定时] 全书已全部发布完毕，自动退出循环。")
            return
