"""常驻核心层（core tag）只读接口。

数据全部来自 `storage.list_by_tag("core")` —— 与 provider 每轮注入走的是
**同一个原语**，所以控制台看到的条数/字符数就是实际注入量。
"""

from __future__ import annotations

from typing import Any, Dict, List
from datetime import timedelta

from fastapi import APIRouter, Depends, Query

from .. import config
from ..agent_filter import filter_rows_by_agents, parse_agent_ids
from ...core.factory import load_config
from ..deps import get_storage, require_session
from ..schemas import CoreItem, CoreList, CoreStats, CoreStaleItem, CoreStaleList

router = APIRouter(tags=["core"])

#: 常驻层标签（与 `provider._CORE_TAG` 同名；provider 侧是模块私有常量，
#: 这里按任务书口径写死一个字面量，改标签时两边一起改）
CORE_TAG = "core"


def _preview(text: str) -> str:
    """列表态正文截断（详情走 `GET /api/v1/fragments/{key}` 取全文）。"""
    text = text or ""
    return text if len(text) <= config.CONTENT_PREVIEW_CHARS else (
        text[: config.CONTENT_PREVIEW_CHARS] + "…"
    )


def _core_rows(storage: Any) -> List[Dict[str, Any]]:
    """读全量 core 条目。**异常直接往上抛**（全局处理器转 500），
    绝不吞成空列表 —— 「常驻层空了」和「读库失败」必须能区分。"""
    return list(storage.list_by_tag(CORE_TAG))


def _matches(row: Dict[str, Any], needle: str) -> bool:
    """`needle`（已小写）是否出现在该行的正文或标签里。

    常驻层只有百来条，**内存子串过滤足够**（不上 BM25）：这里的诉求是
    「在这屏上按词找」，不是排序召回 —— 命中顺序保持存储层原序，与不分页时一致。
    """
    content = str(row.get("content", "") or "").lower()
    tags = str(row.get("tags", "") or "").lower()
    return needle in content or needle in tags


@router.get("/api/v1/core", response_model=CoreList, dependencies=[Depends(require_session)])
def list_core(
    q: str = Query("", description="搜索词：正文+标签大小写不敏感子串过滤；为空即全量"),
    agents: str = Query("", description="按归属代理过滤：逗号分隔 agent_id 列表（并集）；为空即全量"),
    page: int = Query(1, ge=1),
    page_size: int = Query(config.DEFAULT_PAGE_SIZE, ge=1, le=config.MAX_PAGE_SIZE),
    storage: Any = Depends(get_storage),
) -> CoreList:
    """常驻层列表：key / tags / 截断正文 / updated_at（服务端分页）。

    `q` 非空时先在**全量 core 行**上过滤再分页，`count` 是过滤后的条数
    （与不带 q 时的 count 同一口径：都是「本次结果的总数」，前端不另算）。

    `agents` 同理：按归属代理过滤，**在切页之前**过滤（`filter_rows_by_agents`）——
    常驻层这条列表是服务端分页的，只筛当前页就是「看着筛了、其实漏了」。
    """
    rows = _core_rows(storage)
    needle = q.strip().lower()
    if needle:
        rows = [r for r in rows if _matches(r, needle)]
    rows = filter_rows_by_agents(rows, parse_agent_ids(agents))
    start = (page - 1) * page_size
    page_rows = rows[start:start + page_size]
    return CoreList(
        items=[CoreItem(
            key=str(r.get("key", "")),
            tags=str(r.get("tags", "")),
            content=_preview(str(r.get("content", ""))),
            updated_at=str(r.get("updated_at", "")),
        ) for r in page_rows],
        count=len(rows),
        page=page,
        page_size=page_size,
    )


@router.get("/api/v1/core/stats", response_model=CoreStats, dependencies=[Depends(require_session)])
def core_stats(storage: Any = Depends(get_storage)) -> CoreStats:
    """常驻层统计：条数 / 字符数 / 注入预算占用。

    `count` 与 `GET /api/v1/core` 的 `count` 同源同口径（同一原语、同一筛选）；
    区别只有一处：列表的 `?q=` 是**搜索态**的 count，本端点恒为**全量**（预算占用
    本来就是全量口径，拿搜索结果当预算会把「以为没超预算」写进脑子）。
    """
    rows = _core_rows(storage)
    chars = sum(len(str(r.get("content", "") or "")) for r in rows)
    budget = config.core_char_budget()
    percent = round(chars * 100.0 / budget, 2) if budget > 0 else 0.0
    return CoreStats(count=len(rows), chars=chars, budget=budget, percent=percent)


@router.get("/api/v1/core/stale", response_model=CoreStaleList,
            dependencies=[Depends(require_session)])
def core_stale(storage: Any = Depends(get_storage)) -> CoreStaleList:
    """时效降级轨（S10-r2）只读视图：常驻层里窗口冷到的条目 + 提名进度。

    **只读端点**：不挂 `write_guard`、异常直接上抛（同 `_core_rows` 口径 ——
    「没有冷的」和「读库失败」必须能区分）。配置与班车同一份
    `resolve_tiering(load_config())`，条目一次全量返回、不分页、**不回正文**
    （正文走 `GET /api/v1/fragments/{key}`，本端点只管「谁冷了、提名多久了」）。
    """
    from keepsake.core import tiering as tiering_mod

    t = tiering_mod.resolve_tiering(load_config())
    ds = t["demote_stale"]
    now = tiering_mod._now_dt()
    rows = _core_rows(storage)
    keys = [str(r["key"]) for r in rows if r.get("key")]
    hits, _ = tiering_mod._hits_by_key(storage, keys, since=now - timedelta(days=int(ds["window_days"])))
    items: List[CoreStaleItem] = []
    threshold = int(ds["hit_threshold"])
    buffer_days = int(ds["nominated_buffer_days"])
    window = timedelta(days=int(ds["window_days"]))
    for r in rows:
        key = str(r.get("key") or "")
        tags = tiering_mod.tag_list(r.get("tags"))
        # 🔴 提名时刻只认**退层**自己的日戳（`tier:demote-nominated:`）。早先这里
        # 走 `nominated_on()`（读晋升戳 `tier:auto-hot:`），常驻条目几乎都带一条
        # 几个月前的晋升戳 ⇒ 面板把 22 条正常常驻显示成「已到期可降」，
        # 与实际班车行为（未退层提名）两套口径（2026-12-07 实锤）。
        nominated = tiering_mod.stale_nominated_on({"tags": ",".join(tags)})
        eligible = tiering_mod.stale_eligible(r, now=now, window=window,
                                              hits=int(hits.get(key) or 0),
                                              threshold=threshold,
                                              exempt_tag=str(ds["exempt_tag"] or ""))
        nominated_at = nominated.strftime("%Y-%m-%d") if nominated else ""
        if nominated is None:
            state = "none"
            days_left = None
        else:
            left = buffer_days - (now - nominated).days
            state = "demoted" if left <= 0 else "nominated"
            days_left = max(left, 0)
        items.append(CoreStaleItem(key=key, hits=int(hits.get(key) or 0),
                                   nominated_at=nominated_at,
                                   days_left=days_left, state=state,
                                   eligible=eligible))
    return CoreStaleList(window_days=int(ds["window_days"]),
                         hit_threshold=int(ds["hit_threshold"]),
                         nominated_buffer_days=int(ds["nominated_buffer_days"]),
                         auto_execute=bool(ds["auto_execute"]),
                         items=items)
