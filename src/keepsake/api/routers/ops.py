"""**写**操作端点：新增 / 改 / 删 / 归档 / 导入 + 打标 / 合并 / 遗忘
（dry-run 一等公民）。

1. **写必须走 keepsake 自己的 API** —— `storage.update_fragment_fields` /
   `update_fragment_content`（打标 / 改正文 / 归档）、`storage.store`
   （新增 / 导入）、`storage.delete_fragments_batch`（真删）与
   `Consolidator` / `Forgetter`（合并 / 遗忘，它们内部自己走
   `storage.write_fragments_batch` / `delete_fragments_batch`）。
   **不自拼 UPDATE/DELETE SQL**：那样会绕开存储层的去重 / supersede /
   失效语义（索引不重算 = 检索静默召回旧内容，而不是召不回）。
   走 `update_fragment_fields` 而**不是** `write_fragments_batch`：后者在
   Sqlite 后端是**迁移专用**的 upsert，未传的列会被写成空串（等于抹字段）。
    **改正文另走 `update_fragment_content`**：前者契约上不动检索索引，
   PG 后端用它改正文会让 BM25 索引失真（见 `_apply` 的说明段）。
2. **dry-run 是一等公民**：merge/forget/**import** 默认 `dry_run=true`；
   实跑（`dry_run=false`）必须带 `confirm`（merge/forget：`confirm=true` 即过 ——
   键入计数环节已废除；import：仍要 `confirm="<will_add 数>"`）——
   缺 ⇒ 400 `confirm_required`，老口径手输的串不匹配 ⇒ 400 `confirm_mismatch`。
   **除 `dry_run=false` 外没有第二条实跑入口。**
3. **写前自动备份**（`audit.backup_fragment`）：备份写不成功 ⇒ 整个写操作
   中止，数据一秒都没动。审计落盘位置在进路由时就自检过（`write_guard`）——
   记不上账 ⇒ 这次写根本不做。
   （批量导入例外：逐条备份没意义，改记一行**批次摘要** count+来源。）
4. **每次写（含被拒绝的）审计一行 JSON**（`audit.record`）。"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NoReturn, Optional, Tuple, Union

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from keepsake.core import llm_http
from keepsake.core.http import get_client
from keepsake.core.shared import fragment_key_for, sanitize_reserved_tags

from .. import audit, config
from ..deps import get_storage, require_session
from ..schemas import CorePinBody
from .core import CORE_TAG

#: 时效降级轨豁免标（与 tiering.CORE_PERMANENT_TAG 同名字面量；按 core.py
#: `CORE_TAG` 同款「写死 + 注释互指」的仓内先例，不在 api 层引 tiering 模块）。
#: 改值只改 config `core_demote.exempt_tag` 的缺省口径，判据在 tiering.py。
PERMANENT_TAG = "core:permanent"

router = APIRouter(tags=["ops"])

#: 归档确认串长度（手输 key 末 8 位，防手滑）
CONFIRM_SUFFIX_LEN = 8

#: 导出的字段并集（各后端缺哪根就给空串 —— 导出契约不许随后端变）
EXPORT_FIELDS = ("key", "content", "tags", "entities", "created", "updated_at")

#: 导出护栏：默认一万条、封顶五万条，超了 400（提示分页口径，绝不默默截断）
EXPORT_LIMIT_DEFAULT = 10000
EXPORT_LIMIT_MAX = 50000

#: 单次导入条数上限（同上：超了 400，绝不默默截断成「前 N 条」）
IMPORT_MAX_ITEMS = 5000


# --------------------------------------------------------------------------
# 入参
# --------------------------------------------------------------------------

class ConfirmFlag(BaseModel):
    """`{"confirm": true}` —— 打标/改正文用。缺 confirm 即 false ⇒ 400。"""

    confirm: bool = False


class ConfirmText(BaseModel):
    """`{"confirm": "<期望串>"}` —— 归档/真删用手输的 key 末 8 位。"""

    confirm: str = ""


class UpdateBody(BaseModel):
    """`{"confirm": true, "content": ..., "tags": ...}`。"""

    confirm: bool = False
    content: Optional[str] = None
    tags: Optional[str] = None


class CreateBody(BaseModel):
    """`{"confirm": true, "content": "...", "tags": "a,b"}` —— 控制台新增记忆。"""

    confirm: bool = False
    content: str = ""
    tags: str = ""


class ImportItem(BaseModel):
    """导入的单条：`{"content": "...", "tags": "a,b"}`。"""

    content: str = ""
    tags: str = ""


class ImportBody(BaseModel):
    """`{"items": [...], "dry_run": true}` /
    `{"items": [...], "dry_run": false, "confirm": "<will_add 数>"}`。

    `promote=true` 时每条落库后紧接着打 core 标签（导入即升常驻）—— 这是
    **批量版的 promote 端点**，与 `/api/v1/core/{key}/promote` 同一存储路径
    （`_with_core` + `_apply`）；条自带的 `core` 标签仍然拒收（治理口径不变：
    常驻只能由「人在点」这一个入口决定，或由导入时显式勾 promote）。
    """

    items: List[ImportItem] = []
    dry_run: bool = True
    confirm: Optional[str] = None
    promote: bool = False


class CoreBudgetBody(BaseModel):
    """`{"budget": 60000, "confirm": "<当前生效值>"}` —— 设置常驻层注入预算。"""

    budget: int = 0
    confirm: str = ""


class BulkOpsBody(BaseModel):
    """`{"dry_run": true}` / `{"dry_run": false, "confirm": true}`。

    「键入当前计数」这一步**废除**（页面上就是点一下确认框）。
    老客户端手输的计数串**仍然认**（``confirm: "<计数>"``：对得上就放行），
    不为了改交互把老脚本一起打死。"""

    dry_run: bool = True
    confirm: Optional[Union[bool, str]] = None


class BulkActionBody(BaseModel):
    """`{"action": "promote", "keys": [...], "confirm": "<勾选数>"}`。

    `confirm` 是**去重后的选中条数**（防手滑口径与 merge/forget 同款），
    不是布尔 —— 批量删 37 条时「按回车就删」是不可接受的。
    """

    action: str = ""
    keys: List[str] = []
    confirm: str = ""


class BulkExportBody(BaseModel):
    """`{"keys": [...], "format": "jsonl|csv"}` —— 勾选导出（走 POST 是因为
    500 个 key 拼进 query 会撞 8K 请求行上限，见 `bulk_export`）。"""

    keys: List[str] = []
    format: str = Field("jsonl", pattern="^(jsonl|csv)$")


class TieringBody(BaseModel):
    """`{"tiering": {...}, "confirm": "<当前 enabled>"}` —— 设置分级班车阈值。

    body 装的是 `tiering` **整节**（与 config.json 里的形状逐字相同），而不是
    摊平成一串顶层键：页面上的表单与配置文件里的节必须长得一样，改一个键不用
    回来猜它原来在哪一层。
    """

    tiering: Dict[str, Any] = Field(default_factory=dict)
    confirm: str = ""


class QualityGateBody(BaseModel):
    """`{"quality_gate": {...}, "confirm": true}` —— 设置写闸质量地板 / 相似度闸。

    body 装的是 `quality_gate` **整节**（与 config.json 里的形状逐字相同，
    与 TieringBody 同一纪律）。校验单点在
    `keepsake.core.junk_filter.validate_quality_gate`（与班车读配置用的是同一份
    schema，与 set_tiering → validate_tiering 同款分工）。"""

    quality_gate: Dict[str, Any] = Field(default_factory=dict)
    confirm: bool = False


# --------------------------------------------------------------------------
# 拒绝 / 确认的公共闸门
# --------------------------------------------------------------------------

def write_guard() -> None:
    """写端点的统一前置闸门：审计落盘位置必须可写，否则**这次写就不做**。

    挂在 6 条 POST 上（认证之后 —— 401 优先于 500）。理由见
    `audit.precheck`：先改完数据再发现记不上账，比拒绝写更糟。
    """
    audit.precheck()


def _reject(status: int, error: str, message: str,
            action: str, target: str) -> NoReturn:
    """先审计一行 `ok=false`，再抛 —— **被拒绝的写操作也必须留痕**。"""
    audit.record(action, target, ok=False, reason=error)
    raise HTTPException(status_code=status,
                        detail={"error": error, "message": message})


def _need_flag(confirm: bool, action: str, target: str, message: str) -> None:
    if confirm is not True:
        _reject(400, "confirm_required", message, action, target)


def _need_text(got: str, expect: str, action: str, target: str,
               what: str) -> None:
    """确认串闸门：**先判缺失、再判不匹配**，两者都是 400（硬约束 2）。"""
    if not got:
        _reject(400, "confirm_required", f"实跑必须手输{what}：{expect}",
                action, target)
    if got != expect:
        _reject(400, "confirm_mismatch", f"确认串不匹配，应为 {expect}",
                action, target)


def _need_count_confirm(body: BulkOpsBody, count_fn: Callable[[], int],
                        action: str, target: str, what: str, hint: str) -> str:
    """批量操作（merge/forget）的确认闸门，**返回当前计数**（回包要用）。

    「键入当前计数」这一步废除（页面上就是点一下确认框；防手滑交给那个
    明确写着后果的确认弹框，不再让用户抄一个数字）。
    老客户端手输的计数串仍然认：对得上放行，对不上仍是 400 confirm_mismatch。

     **「有没有带 confirm」这一步不许碰存储层**（`count_fn` 是惰性的）：
    忘带确认是最常见的拒绝路径，先连一次库的话，存储不可达时该报的是
    400（请求没写意图）而不是 500（数据源故障）—— 那会把「手滑」误报成「故障」。
    （过了这道闸之后就不一样了：``confirm=true`` 分支照样取真实计数回包 ——
    那一路本来就要连库执行，报 500 是对的。）"""
    if not body.dry_run:
        c = body.confirm
        if c is True:                       # 新口径：点确认即过
            return str(count_fn()) # 回包要 truthful 的计数（不是空串）
        if isinstance(c, str) and c.strip():   # 老口径：手输计数（对得上才算）
            expect = str(count_fn())
            if c.strip() != expect:
                _reject(400, "confirm_mismatch", f"确认串不匹配，应为 {expect}",
                        action, target)
            return expect
        _reject(400, "confirm_required",
                f"实跑必须带 confirm=true（{what}，见 {hint}）", action, target)
    return str(count_fn())


# --------------------------------------------------------------------------
# 存储层读写（**一律走 keepsake 原语**）
# --------------------------------------------------------------------------

def _tag_list(tags: Any) -> List[str]:
    return [t.strip() for t in str(tags or "").split(",") if t.strip()]


def _with_core(tags: Any, on: bool) -> str:
    """逗号串标签的增删 `core`。

    升常驻时 `core` **放最前** —— 与既有常驻行的 `core,shared` 顺序一致，
    控制台列表与 provider 注入看到的口径相同。
    """
    ts = _tag_list(tags)
    if on:
        if CORE_TAG not in ts:
            ts = [CORE_TAG] + ts
    else:
        ts = [t for t in ts if t != CORE_TAG]
    return ",".join(ts)


def _load(storage: Any, key: str, action: str) -> Dict[str, Any]:
    """取改前原文；不存在 ⇒ 404（并留痕）。"""
    row = storage.get_fragment(key)
    if not row:
        _reject(404, "not_found", f"记忆条目不存在：{key}", action, key)
    return row


def _apply(storage: Any, key: str, fields: Dict[str, Any], action: str) -> None:
    """把改动落到存储层 —— 一律走存储层原语（局部字段更新）。

     **改正文走 `update_fragment_content`，其余字段走 `update_fragment_fields`**：
    后者的契约是「不动 content_tsv / embedding」（维护面更新用它），所以在
    PG 后端用它改正文会让 BM25 索引留着旧词 —— 检索**不报错、不空召回**，只是
    **召回旧内容**，控制台看着「改成功了」而记忆库在骗人。
    `update_fragment_content` 由基类声明、PG 覆写（单事务内重算 `content_tsv`，
    与 `store()` 同一套分词/拼接函数）；SQLite 就地重算 FTS、Redis 的 RediSearch
    索引随 HSET 自动维护，两者用基类的默认实现即语义正确。

    写后**回读校验**：后端可能只认自己白名单里的列（返回 False 或静默丢弃），
    那样控制台会报「成功」而数据没动。回读一次对不上就 500（数据已被后端改动
    前的备份兜着，见 `audit.backup_fragment`）。

     **只改 tags 时仍走 `update_fragment_fields`**：那是维护面原语，改标签不
    改正文。PG 上它不重算 `content_tsv` ⇒ 标签的 B 权重部分会滞后到下次改正文
    才跟上（改标签本身仍会落库、列表/过滤照常，只是「按标签全文召回」这一点在
    PG 上略有滞后）。收口办法是给基类再开一条 `update_fragment_tags`，把同款
    重算逻辑复用过去 —— 现在不开：一条没人调的原语就是没人测的语义。"""
    if "content" in fields:
        ok = storage.update_fragment_content(
            key, str(fields["content"]), tags=fields.get("tags"))
    else:
        ok = storage.update_fragment_fields(key, fields)
    if not ok:
        _reject(500, "update_failed",
                f"存储层拒绝了这次写入，未改动任何数据：{key}", action, key)
    now = storage.get_fragment(key) or {}
    missed = [f for f, v in fields.items() if str(now.get(f, "")) != str(v)]
    if missed:
        _reject(500, "update_not_persisted",
                f"写入后回读对不上（后端可能未实现该字段），字段={sorted(missed)}：{key}",
                action, key)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# core 打标
# --------------------------------------------------------------------------

@router.post("/api/v1/core/{key}/promote", dependencies=[Depends(require_session), Depends(write_guard)])
def promote_core(key: str, body: ConfirmFlag,
                 storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """给记忆条目打上 `core` 标签（升常驻）。已是常驻 ⇒ 409。"""
    action = "core.promote"
    _need_flag(body.confirm, action, key, '升常驻必须显式传 {"confirm": true}')
    row = _load(storage, key, action)
    if CORE_TAG in _tag_list(row.get("tags")):
        _reject(409, "already_core", f"已在常驻层：{key}", action, key)
    backup = audit.backup_fragment(key, row)
    tags = _with_core(row.get("tags"), True)
    _apply(storage, key, {"tags": tags}, action)
    audit.record(action, key, ok=True, reason=f"backup={backup}")
    return {"ok": True, "action": action, "key": key, "tags": tags, "backup": backup}


@router.post("/api/v1/core/{key}/demote", dependencies=[Depends(require_session), Depends(write_guard)])
def demote_core(key: str, body: ConfirmFlag,
                storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """去掉记忆条目上的 `core` 标签（降常驻）。不在常驻 ⇒ 409。"""
    action = "core.demote"
    _need_flag(body.confirm, action, key, '降常驻必须显式传 {"confirm": true}')
    row = _load(storage, key, action)
    if CORE_TAG not in _tag_list(row.get("tags")):
        _reject(409, "not_core", f"不在常驻层：{key}", action, key)
    backup = audit.backup_fragment(key, row)
    tags = _with_core(row.get("tags"), False)
    _apply(storage, key, {"tags": tags}, action)
    audit.record(action, key, ok=True, reason=f"backup={backup}")
    return {"ok": True, "action": action, "key": key, "tags": tags, "backup": backup}


def _with_permanent(tags: Any, on: bool) -> str:
    """逗号串标签的增删 `core:permanent`（时效降级轨豁免标，tiering.CORE_PERMANENT_TAG）。

    与 `_with_core` 同款口径，但**不重排**：豁免标追加到尾部（`core,shared,core:permanent`），
    摘除按逗号边界整词过滤。幂等：已钉再钉 / 未钉再摘都返回原串，不重复追加。
    """
    ts = _tag_list(tags)
    if on:
        if PERMANENT_TAG not in ts:
            ts.append(PERMANENT_TAG)
    else:
        ts = [t for t in ts if t != PERMANENT_TAG]
    return ",".join(ts)


@router.post("/api/v1/core/{key}/pin", dependencies=[Depends(require_session), Depends(write_guard)])
def pin_core(key: str, body: CorePinBody,
             storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """给记忆条目的链头行**钉住 / 取消钉住**（`core:permanent` 豁免标）。

    钉住 ⇒ 时效降级轨（`demote_stale`，exempt_tag 缺省 `core:permanent`）
    **永不提名、永不自动退层**——用户明说「这条钉死在常驻层」。

     只动 `tags` 一个字段（`_apply` → `update_fragment_fields` 维护面原语，
    不碰 content / rev / created）；幂等（已钉再钉 / 未钉再摘都 ok，tags 不重复追加）。
    存在性错误与 promote 同款先存在性后判标（bba0564 口径：不给 ghost key 误报归属）。"""
    action = "core.pin" if body.pin else "core.unpin"
    verb = "钉住" if body.pin else "取消钉住"
    _need_flag(body.confirm, action, key, f'{verb}必须显式传 {{"confirm": true}}')
    row = _load(storage, key, action)
    tags = _with_permanent(row.get("tags"), body.pin)
    if tags == str(row.get("tags") or ""):          # 幂等：已钉再钉 / 未钉再摘
        audit.record(action, key, ok=True, reason="no_change")
        return {"ok": True, "key": key, "tags": tags}
    backup = audit.backup_fragment(key, row)
    _apply(storage, key, {"tags": tags}, action)
    audit.record(action, key, ok=True, reason=f"backup={backup}")
    return {"ok": True, "key": key, "tags": tags}

@router.post("/api/v1/fragments/{key}/update", dependencies=[Depends(require_session), Depends(write_guard)])
def update_fragment(key: str, body: UpdateBody,
                    storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """改正文 / 标签。`content` 与 `tags` 同时为空 ⇒ 400。

     空白串按「没填」处理：传空正文**不会**把记忆清空（那是不可逆的数据丢失，
    且没法从语义上区分「想清空」与「忘了填」）。真要清空走归档。"""
    action = "fragment.update"
    _need_flag(body.confirm, action, key, '改记忆条目必须显式传 {"confirm": true}')
    row = _load(storage, key, action)
    fields: Dict[str, Any] = {}
    if (body.content or "").strip():
        fields["content"] = (body.content or "").strip()
    if (body.tags or "").strip():
        fields["tags"] = (body.tags or "").strip()
    if not fields:
        _reject(400, "nothing_to_update",
                "content 与 tags 不能同时为空（真要下线这条请走归档）",
                action, key)
    backup = audit.backup_fragment(key, row)
    _apply(storage, key, fields, action)
    audit.record(action, key, ok=True,
                 reason=f"fields={sorted(fields)}; backup={backup}")
    return {"ok": True, "action": action, "key": key,
            "updated": sorted(fields), "backup": backup}


@router.post("/api/v1/fragments/{key}/archive", dependencies=[Depends(require_session), Depends(write_guard)])
def archive_fragment(key: str, body: ConfirmText,
                     storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """归档：置 `is_archived=1` + `valid_until=now`（**与既有 store() 版本化
    失效语义同款，不物理删除**）。确认串 = key 末 8 位。

    重复归档是幂等的（不会 409）—— 归档本身就是「确保这条已下线」。
    """
    action = "fragment.archive"
    expect = key[-CONFIRM_SUFFIX_LEN:]
    _need_text(body.confirm, expect, action, key, "key 末 8 位")
    row = _load(storage, key, action)
    backup = audit.backup_fragment(key, row)
    _apply(storage, key,
           {"is_archived": "1", "valid_until": _now_iso()}, action)
    audit.record(action, key, ok=True, reason=f"backup={backup}")
    return {"ok": True, "action": action, "key": key,
            "is_archived": "1", "physical_delete": False, "backup": backup}


# --------------------------------------------------------------------------
# 增 / 删 / 导入 / 导出（控制台记忆 CRUD）
# --------------------------------------------------------------------------

def _clean_tags(raw: Any, action: str, target: str) -> str:
    """剥除治理保留标签；`core` **直接 400**（不许新增直打常驻）。

    判据与自动提炼（`cron/memory_distill.py`）**共用** `sanitize_reserved_tags`
    —— 谁能声明 `core`/`core_candidate`/`shared`/`agent:*`/`tier:*`/`core:*` 就是
    谁能决定常驻层、候选审核队列、班车时间线与代理归属，两处各写一份黑名单 =
    差异只在 `core` 的处置：提炼无权声明（剥掉继续写），控制台是**人在点**，
    静默吃掉他打的标签 = 静默丢用户意图 ⇒ 报 400 让他自己选（走既有条目的
    promote，或走候选审核）。"""
    clean, touched = sanitize_reserved_tags(raw, forbid=(CORE_TAG,))
    for tag, reason in touched:
        if reason == "forbidden":
            _reject(400, "reserved_tag",
                    f"不许直接打 {tag!r} 标签：进常驻请对既有条目走 promote 或候选审核",
                    action, target)
    return clean


def _store_one(storage: Any, content: str, tags: str,
               action: str, target: str) -> str:
    """落一条记忆，返回**真正落库那一行**的 key（新增与导入**同一入库函数**）。

    走 `storage.store()`（与提炼/合并同一条写路径 ⇒ 去重、版本化、分词建索引
    全部同一套），写后**回读校验**正文确实在库里 —— 后端静默丢弃不该被报成成功。

     **为什么要多这一步找 key**：`store()` 的去重语义是「同内容不覆盖、另起
    `:<epoch>` 新键并把旧版标失效」（三后端一致）。所以同内容第二次提交时，
    新行落在 `base:epoch`，而**内容 hash 算出来的仍是 base** —— 直接把 base
    返回给前端，它指向的是那条刚被标失效的旧行：列表里看不见、导出里不出现、
    删它删的是历史版本。⇒ 先点查 base 是否已存在，存在才去同前缀里取最大 key
    （keyset 升序 ⇒ 版本后缀排在基础 key 之后，末位即最新一版）。"""
    base = fragment_key_for(content)
    # 三态：True=已存在（会版本化）；False/None 一律按「全新」算，store() 自己把关
    versioned = storage.fragment_exists(base) is True
    if not storage.store(text=content, tags=tags, category="manual",
                         source="console", fragment_type="memory"):
        _reject(500, "store_failed", f"存储层拒绝了这次写入：{target}", action, target)
    key = base
    if versioned:
        _, same = storage.scan_fragment_keys("", 20, prefix=base)
        live = [k for k in same if k != base]
        if live:
            key = live[-1]
    row = storage.get_fragment(key) or {}
    if str(row.get("content", "")) != content:
        _reject(500, "store_not_persisted",
                f"写入后回读对不上（后端可能未落库），key={key}", action, target)
    return key


@router.post("/api/v1/fragments", dependencies=[Depends(require_session), Depends(write_guard)])
def create_fragment(body: CreateBody,
                    storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """新增一条记忆条目（控制台手打，非提炼）。

    正文空 / 纯空白 ⇒ 400（空条目进库就是纯噪音，还会占掉去重 key）。
    标签里的治理保留字：`core` 拒绝（进常驻走 promote 或候选审核），其余剥除。
    """
    action = "fragment.create"
    _need_flag(body.confirm, action, "-", '新增记忆条目必须显式传 {"confirm": true}')
    content = (body.content or "").strip()
    if not content:
        _reject(400, "empty_content", "content 不能为空", action, "-")
    tags = _clean_tags(body.tags, action, "-")
    key = _store_one(storage, content, tags, action, "-")
    audit.record(action, key, ok=True, reason=f"tags={tags!r}")
    return {"ok": True, "action": action, "key": key, "tags": tags, "score": None}


@router.post("/api/v1/fragments/{key}/delete",
             dependencies=[Depends(require_session), Depends(write_guard)])
def delete_fragment(key: str, body: ConfirmText,
                    storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """**真删**一条记忆条目（物理删除，不是归档的软失效）。

    与归档同款二次确认（手输 key 末 8 位）。执行序固定：
    取行 → **备份（失败则不删）** → `delete_fragments_batch` → 审计。
    常驻层条目也可直接删 —— 删完 `list_by_tag` 自然少一条，与 promote/demote 无耦合。

    与归档的分工：归档 = 版本化失效（可回溯、检索层仍能查到历史）；真删 = 这条
    记忆不该存在（如误打、含敏感信息）。备份文件是唯一的回退路径，所以它写不成
    就绝不删。
    """
    action = "fragment.delete"
    expect = key[-CONFIRM_SUFFIX_LEN:]
    _need_text(body.confirm, expect, action, key, "key 末 8 位")
    row = _load(storage, key, action)
    backup = audit.backup_fragment(key, row)
    deleted = storage.delete_fragments_batch([key])
    if deleted != 1:
        _reject(500, "delete_failed",
                f"存储层删除了 {deleted} 条（应为 1），条目可能已被并发删掉：{key}",
                action, key)
    audit.record(action, key, ok=True, reason=f"deleted=1; backup={backup}")
    return {"ok": True, "action": action, "key": key, "deleted": True, "backup": backup}


def _export_rows(storage: Any, q: str, tag: str, limit: int,
                 action: str) -> List[Dict[str, Any]]:
    """按 (q, tag) 取要导出的条目，**多取一条**用来判「超限 ⇒ 400」。

    绝不默默截断：用户拿到的文件必须是他以为的那一份。
    """
    if q:
        keys = [str(r.get("key") or r.get("_key") or "") for r in storage.search(q, tag_filter=tag)]
    elif tag:
        keys = [str(r.get("key") or "") for r in storage.list_by_tag(tag)]
    else:
        _, keys = storage.scan_fragment_keys("", limit + 1)
    keys = [k for k in keys if k]
    if len(keys) > limit:
        _reject(400, "export_too_large",
                f"命中 {len(keys)}+ 条，超过本次导出上限 {limit}："
                "请用 ?q= 检索词 或 ?tag= 标签分批导出", action, "export")
    fetched = storage.get_fragments_batch(keys)
    return [dict(fetched.get(k) or {}, key=k) for k in keys]


def _export_line(row: Dict[str, Any], fmt: str) -> bytes:
    """一行导出记录（JSONL 行 或 CSV 行），UTF-8 字节。"""
    rec = {f: str(row.get(f, "") or "") for f in EXPORT_FIELDS}
    # `updated_at` 各后端字段名不同（sqlite=updated、PG 早期没有 updated_at，
    # 回落到 created）—— 与 `routers/fragments._UPDATED_KEYS` 同一套回退顺序，
    # 否则导出的时间列在 sqlite 库上整列空（同一份数据、两种口径）。
    if not rec["updated_at"]:
        for k in ("updated", "created"):
            if row.get(k):
                rec["updated_at"] = str(row[k])
                break
    if fmt == "csv":
        buf = io.StringIO()
        csv.writer(buf).writerow([rec[f] for f in EXPORT_FIELDS])
        return buf.getvalue().encode("utf-8")
    return (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")


def _stream(rows: List[Dict[str, Any]], fmt: str) -> Iterator[bytes]:
    """流式吐行（不把整个导出塞进内存缓冲；header 行在首个数据行之前）。"""
    if fmt == "csv":
        # BOM 的动机是 Excel 直开 CSV（不认 UTF-8 会按本地编码解，中文全乱码）。
        # JSONL 的消费方是程序：`utf-8-sig` 之外的严格解析器会被 BOM 噎住，
        # 而它并不存在「用 Excel 打开 JSONL」这种用法 ⇒ BOM 只给 CSV。
        yield b"\xef\xbb\xbf"
        buf = io.StringIO()
        csv.writer(buf).writerow(EXPORT_FIELDS)
        yield buf.getvalue().encode("utf-8")
    for row in rows:
        yield _export_line(row, fmt)


@router.get("/api/v1/export", dependencies=[Depends(require_session)])
def export_fragments(
    q: str = Query("", description="BM25 过滤（走 storage.search）；为空则全库/按标签"),
    tag: str = Query("", description="标签精确过滤（走 storage.list_by_tag）"),
    format: str = Query("jsonl", pattern="^(jsonl|csv)$", description="导出格式"),
    limit: int = Query(EXPORT_LIMIT_DEFAULT, ge=1, le=EXPORT_LIMIT_MAX,
                       description="单次导出条数上限；超了报 400（分批导出，不截断）"),
    storage: Any = Depends(get_storage),
) -> StreamingResponse:
    """导出记忆条目（JSONL / CSV）。**只读端点**：不挂 `write_guard`。

    `?limit=` 默认 10000、封顶 50000；命中条数超了报 400 而不是截断
    （被截断的文件是「看起来完整」的假数据，比报错危险得多）。

     **`?q=` 是 top-k 口径，不是全量导出**：它走 `storage.search`（检索侧同一条
    路径），而检索的 `final_limit` 默认 5 ⇒ 带 `?q=` 最多导出 5 条（`?limit=`
    管不着它，它限制的是输出条数上限、不是召回条数）。要导出**全部**命中项请用
    `?tag=`（走 `list_by_tag`，全量）或不带过滤（走 keyset 扫描）。
    这里不去私调后端的召回上限 —— 那等于在 API 层另开一套检索参数口径，
    与控制台列表页看到的名次对不上。"""
    rows = _export_rows(storage, q.strip(), tag.strip(), limit, "memory.export")
    ext = "csv" if format == "csv" else "jsonl"
    media = "text/csv; charset=utf-8" if ext == "csv" else "application/x-ndjson; charset=utf-8"
    fname = f"keepsake-export-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M')}.{ext}"
    return StreamingResponse(_stream(rows, ext), media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{fname}"',
        # 导出的是记忆全文，不许被任何中间层缓存
        "Cache-Control": "no-store",
    })


@router.post("/api/v1/import", dependencies=[Depends(require_session), Depends(write_guard)])
def import_fragments(body: ImportBody,
                     storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """批量导入（JSON body）。**默认 dry-run，零写入**。

    实跑必须带 `confirm="<will_add 数>"`（先跑一次 dry-run 拿到数再手输，防手滑，
    与 merge/forget 同款）。去重是**内容级**：按 `store()` 的内容 hash key
    （`shared.fragment_key_for`，与三后端 store 同一函数）查，存在即 skip。

    治理保留字：条级拒 —— 带 `core` 的那条**不导入**并计入 `rejected_reserved`
    （批量场景不能为一条打回整批，那会让「导入了 4999/5000 条」说不清）。

    `promote=true` = 导入即升常驻：每条落库后紧接着打 core 标签（`_promote_batch`，
    与 promote 端点同一条存储路径）。dry_run 时只回 `would_promote` 计数，零写入。
    """
    action, target = "memory.import", "batch"
    if len(body.items) > IMPORT_MAX_ITEMS:
        _reject(400, "import_too_large",
                f"一次最多导入 {IMPORT_MAX_ITEMS} 条，本次 {len(body.items)} 条："
                "请分批导入（超限不截断）", action, target)

    counts = {"total": len(body.items), "would_add": 0, "skipped_duplicate": 0,
              "rejected_reserved": 0, "rejected_empty": 0}
    plan: List[tuple] = []          # (content, tags) —— 待写入的那些
    for item in body.items:
        content = (item.content or "").strip()
        if not content:
            counts["rejected_empty"] += 1
            continue
        clean, touched = sanitize_reserved_tags(item.tags, forbid=(CORE_TAG,))
        if any(reason == "forbidden" for _, reason in touched):
            counts["rejected_reserved"] += 1
            continue
        # `fragment_exists` 三态：None = 后端不可达，本条判据作废、按新条目算，
        # 真写不进去时 store() 自己会失败（不静默当重复跳掉）。
        # 判据打在**未版本化的基础 key** 上 ⇒ 同内容即便已被归档也算「已存在」，
        # 不重复灌库（store() 的版本化会让同内容再存一次变成新 key:epoch）。
        if storage.fragment_exists(fragment_key_for(content)):
            counts["skipped_duplicate"] += 1
            continue
        plan.append((content, clean))

    counts["would_add"] = len(plan)
    if body.dry_run:
        audit.record(action, target, ok=True, reason="dry_run; " + _counts_reason(counts)
                     + f"; promote={body.promote}")
        return {"ok": True, "dry_run": True, "action": action,
                "confirm_required": str(len(plan)),
                "would_promote": len(plan) if body.promote else 0, **counts}

    # 确认串对不上时**一条都不许写**（计数这一步已经惰性做完，与 merge 同口径）
    _need_text(body.confirm or "", str(len(plan)), action, target,
               f"本次将新增 {len(plan)} 条（先跑 dry-run 拿 confirm_required）")
    # 批量写：逐条备份没意义（5000 个备份文件比库还大），记一行批次摘要即可。
    # 记不上账 ⇒ 整批不写（fail-closed，与单条写同一纪律）。
    audit.record(action, target, ok=True, reason="running; " + _counts_reason(counts)
                 + f"; promote={body.promote}")
    keys = [_store_one(storage, c, t, action, target) for c, t in plan]
    promoted = 0
    if body.promote:
        promoted = _promote_batch(storage, keys, action)
    counts["promoted"] = promoted
    audit.record(action, target, ok=True, reason="done; " + _counts_reason(counts)
                 + f"; keys={len(keys)}; promote={body.promote}")
    return {"ok": True, "dry_run": False, "action": action,
            "keys": keys, "promoted": promoted, **counts}


def _promote_batch(storage: Any, keys: List[str], action: str) -> int:
    """给刚导入的这批 key 打 core 标签，返回**实际升上去**的条数。

     **与 `promote_core` 端点同一条存储路径**（`_with_core` + `_apply`），
    不是另写一份 `tags = tags + ",core"`：打标签必须走 `update_fragment_fields`
    并回读校验，否则「升常驻成功」可能只是标签没落库。
    差异只在备份：批量导入逐条备份没意义（与本模块既有的批次摘要同一纪律），
    真要回退走 manifest 里的原始 JSONL 文本。"""
    n = 0
    for key in keys:
        row = storage.get_fragment(key) or {}
        if CORE_TAG in _tag_list(row.get("tags")):
            continue
        tags = _with_core(row.get("tags"), True)
        _apply(storage, key, {"tags": tags}, action)
        n += 1
    return n


def _counts_reason(counts: Dict[str, int]) -> str:
    """批次计数摘要（审计行里的短理由；**只写 count，不写内容**）。"""
    return (f"total={counts['total']}; would_add={counts['would_add']}; "
            f"skipped_duplicate={counts['skipped_duplicate']}; "
            f"rejected_reserved={counts['rejected_reserved']}; "
            f"rejected_empty={counts['rejected_empty']}")


# --------------------------------------------------------------------------
# 批量：合并 / 遗忘
# --------------------------------------------------------------------------

def _candidate_keys(engine: Any, method: str, storage: Any) -> List[str]:
    """合并 / 遗忘的「受影响 keys」= 引擎自己扫描出的候选集。

    **同一个库里不另写一套筛选判据**（两边判据漂移才是真危险：备份导出的
    集合和真跑的集合对不上，等于没备份）。取不到（私有原语改名/删除）就退回
    全库扫描：备份更大，但绝不漏。升级路径：给引擎加一个公开的 `plan()`。"""
    fn = getattr(engine, method, None)
    items: Any = []
    if callable(fn):
        # 两个私有原语签名不同：Forgetter._find_forgettable(stats) 会顺带往
        # stats 里填计数（给它个字典），Consolidator._scan_unconsolidated()
        # 不收参数。TypeError 就退回无参调用。
        try:
            items = fn({"scanned": 0, "skipped_protected": 0}) or []
        except TypeError:
            items = fn() or []
    else:
        _, items = storage.scan_fragment_keys("", config.RETRIEVAL_SCAN_CAP)
    out: List[str] = []
    for it in items:
        # Consolidator._scan_unconsolidated 返回整行（key 落在 _key 上），
        # Forgetter._find_forgettable 直接返回 key 字符串 —— 两种都收。
        if isinstance(it, dict):
            k = it.get("key") or it.get("_key")
        else:
            k = it
        if k:
            out.append(str(k))
    return out


def _core_count(storage: Any) -> int:
    """当前常驻条数（`GET /api/v1/core/stats` 的 count 同一原语、同一口径）。"""
    return len(list(storage.list_by_tag(CORE_TAG)))


def _total_count(storage: Any) -> int:
    """当前记忆条目总数（`GET /api/v1/stats` 的 retrieval.count 同一口径）。"""
    _, keys = storage.scan_fragment_keys("", config.RETRIEVAL_SCAN_CAP)
    return len(keys)


def _export_before(storage: Any, keys: List[str], ts: str) -> str:
    """把受影响 keys 全量导出 `affected.<ts>.before.jsonl`。"""
    rows = storage.get_fragments_batch(keys) if keys else {}
    return audit.backup_jsonl(f"affected.{ts}.before.jsonl",
                              [{"key": k, "row": rows.get(k, {})} for k in keys])


@router.post("/api/v1/ops/merge", dependencies=[Depends(require_session), Depends(write_guard)])
def ops_merge(body: BulkOpsBody, storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """合并（Consolidator）。**默认 dry-run，零写入**。

    实跑必须带 `confirm="<当前常驻条数>"`（取 `GET /api/v1/core/stats` 的
    count，防手滑）。实跑前先跑一次 dry-run 落 `merge.<ts>.dryrun.json`，
    再把受影响 keys 全量导出 `affected.<ts>.before.jsonl`，**然后才真跑**。
    """
    from keepsake.core.ops.consolidator import Consolidator

    action, target = "ops.merge", "all"
    expect = _need_count_confirm(body, lambda: _core_count(storage), action, target,
                                 "当前常驻条数", "GET /api/v1/core/stats")
    engine = Consolidator(storage)

    if body.dry_run:
        stats = engine.consolidate(dry_run=True)
        audit.record(action, target, ok=True, reason="dry_run")
        return {"ok": True, "dry_run": True, "action": action,
                "confirm_required": expect, "stats": stats}

    ts = audit.stamp()
    dry = engine.consolidate(dry_run=True)
    dry_path = audit.backup_json(f"merge.{ts}.dryrun.json", dry)
    keys = _candidate_keys(engine, "_scan_unconsolidated", storage)
    aff_path = _export_before(storage, keys, ts)
    stats = engine.consolidate(dry_run=False)
    audit.record(action, target, ok=True,
                 reason=f"dry_run_report={dry_path}; affected={aff_path}")
    return {"ok": True, "dry_run": False, "action": action, "stats": stats,
            "confirm_required": expect, "dry_run_report": dry_path,
            "affected_backup": aff_path, "affected_keys": len(keys)}


@router.post("/api/v1/ops/forget", dependencies=[Depends(require_session), Depends(write_guard)])
def ops_forget(body: BulkOpsBody, storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """选择性遗忘（Forgetter）。**默认 dry-run，零写入**。

    实跑必须带 `confirm="<当前记忆条目总数>"`（取 `GET /api/v1/stats` 的
    `retrieval.count`）。实跑前同样先落 dry-run 报告 + 受影响 keys 全量导出。
    物理删除由 Forgetter 经 `storage.delete_fragments_batch` 完成。
    """
    from keepsake.core.ops.forgetter import Forgetter

    action, target = "ops.forget", "all"
    expect = _need_count_confirm(body, lambda: _total_count(storage), action, target,
                                 "当前记忆条目总数", "GET /api/v1/stats 的 retrieval.count")

    # Forgetter 构造默认 dry_run=True ⇒ forget() 不删；force=True 才真删
    engine = Forgetter(storage)
    if body.dry_run:
        stats = engine.forget()
        audit.record(action, target, ok=True, reason="dry_run")
        return {"ok": True, "dry_run": True, "action": action,
                "confirm_required": expect, "stats": stats}

    ts = audit.stamp()
    dry = engine.forget()
    dry_path = audit.backup_json(f"forget.{ts}.dryrun.json", dry)
    keys = _candidate_keys(engine, "_find_forgettable", storage)
    aff_path = _export_before(storage, keys, ts)
    stats = engine.forget(force=True)
    audit.record(action, target, ok=True,
                 reason=f"dry_run_report={dry_path}; affected={aff_path}")
    return {"ok": True, "dry_run": False, "action": action, "stats": stats,
            "confirm_required": expect, "dry_run_report": dry_path,
            "affected_backup": aff_path, "affected_keys": len(keys)}

# --------------------------------------------------------------------------
# 常驻层注入预算（设置）
# --------------------------------------------------------------------------

#: 预算取值区间。下限 1000：低于这个量连一两条正常记忆都放不下，等于把常驻层
#: 关掉却还开着口；上限 500000：再大就是「不设预算」，注入路径会退化成全量注入。
CORE_BUDGET_MIN = 1000
CORE_BUDGET_MAX = 500000


def _read_config_or_reject(action: str, target: str) -> Dict[str, Any]:
    """读 config.json 原始 JSON；读不出 / 不是对象 ⇒ 500（绝不覆盖一份坏配置）。

    **写配置的两个端点共用这一份**（`settings/core-budget` 与 `settings/tiering`）：
    各写一份判据迟早漂一份，而漂移的表现是「把存储后端 / LLM 通道的配置连同坏值
    一起回写下去」。
    """
    path = config.keepsake_config_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        _reject(500, "config_unreadable",
                f"config.json 读不出来，拒绝覆盖（{path}: {e}）", action, target)
    if not isinstance(raw, dict):
        _reject(500, "config_not_object",
                f"config.json 顶层不是 JSON 对象，拒绝覆盖：{path}", action, target)
    return raw


def _write_config_or_reject(new: Dict[str, Any], action: str, target: str) -> None:
    """把整份配置写回去；写失败 ⇒ 500（备份已经落盘，可人工回退）。"""
    path = config.keepsake_config_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    except OSError as e:
        _reject(500, "config_write_failed", f"config.json 写失败：{e}", action, target)


@router.put("/api/v1/settings/core-budget",
            dependencies=[Depends(require_session), Depends(write_guard)])
def set_core_budget(body: CoreBudgetBody) -> Dict[str, Any]:
    """设置常驻层注入字符预算（写 config.json 的 `retrieval.core_char_budget`）。

     **只动这一个键**：读原 JSON → 改 `retrieval` 节的这一个键 → 原样回写，
    其余键与键序都不变（`json.loads` 进 dict 保序，赋值已存在的键不换位）。
    config.json 里还有存储后端、LLM 通道等配置，一个手滑重排/丢键就能让
    provider 读不到 DSN —— 「改预算」绝不能有这种副作用。

    确认串 = **当前生效值**的字符串（不是 key 末 8 位那种记认的）：改的是一个
    全局阈值，回退它影响每一轮注入，所以要人先看一眼界面上现在是多少。
    写前把原 config 整份备份进审计备份目录（`audit.backup_json`），备份写不成
    ⇒ 不写（与本模块其它写端点同一纪律）。

     **必须打 write_guard**：它第一次改的是**进程外的文件**，审计落不下账的
    机器上这次配置改动将无法追溯。"""
    action, target = "settings.core_budget", "retrieval.core_char_budget"
    if not (CORE_BUDGET_MIN <= body.budget <= CORE_BUDGET_MAX):
        _reject(400, "budget_out_of_range",
                f"预算必须在 {CORE_BUDGET_MIN}~{CORE_BUDGET_MAX} 字符之间，本次 {body.budget}",
                action, target)
    current = config.core_char_budget()
    _need_text(body.confirm, str(current), action, target,
               f"当前生效预算 {current}")

    raw = _read_config_or_reject(action, target)
    backup = audit.backup_json(f"config.core-budget.{audit.stamp()}.json", raw)

    new = dict(raw)                                  # 顶层保序
    retrieval = dict(new.get("retrieval") or {})     # 节内也保序
    retrieval["core_char_budget"] = int(body.budget)
    new["retrieval"] = retrieval
    _write_config_or_reject(new, action, target)
    config.forget_core_budget_cache()   # 同尺寸改值时指纹可能不变 ⇒ 主动失效

    audit.record(action, target, ok=True,
                 reason=f"{current} -> {body.budget}; backup={backup}; "
                        f"path={config.keepsake_config_file()}")
    return {"ok": True, "action": action, "budget": int(body.budget),
            "path": str(config.keepsake_config_file()), "backup": backup}


# --------------------------------------------------------------------------
# 分级班车（core tiering）：只读状态 + 设置开关/阈值
# --------------------------------------------------------------------------

#: 状态端点带回的固定文案。**默认关死**这件事不许只写在代码注释里 ——
#: 看板与设置页都要能看到「机制已上线但默认没开」这件事本身。
TIERING_DISABLED_NOTE = (
    "分级班车默认关闭（config 缺 tiering 节 / enabled=false 即缺省关）："
    "上线≠机制启动，先用 scripts/tiering_cron.py --dry 观察几天，"
    "看清 stats 再在这里打开总开关。"
)


def _tiering_settings() -> Dict[str, Any]:
    """当前生效的 `tiering` 节（读 config.json；读不出 ⇒ 缺省，即全关）。

    路径走 `config.keepsake_config_file()`（与 PUT 写的是同一个文件），
    只读端点绝不能因为配置坏了就 500 —— 看板要照常显示「默认关」。
    """
    from keepsake.core import tiering as tiering_mod

    return tiering_mod.resolve_tiering(_read_config_quiet())


def _read_config_quiet() -> Dict[str, Any]:
    """config.json 原始 JSON；读不出 / 不是对象 ⇒ `{}`（**不抛**，只读面用）。"""
    try:
        raw = json.loads(config.keepsake_config_file().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


#: 候选进度一次最多问多少把：审核页每页最多 50，给 4 倍余量。
#:  不复用 `BULK_MAX_KEYS`（那是批量读正文的上限，且定义在本文件更靠后）——
#: 两个数字各自演进，绑在一起反而会在下次改批量接口时静默改掉这里的语义。
PROGRESS_MAX_KEYS = 200


@router.get("/api/v1/tiering/candidates-progress",
            dependencies=[Depends(require_session)])
def candidates_progress(
    keys: str = Query("", description=f"逗号分隔的候选 key，一次最多 {PROGRESS_MAX_KEYS} 把"),
    storage: Any = Depends(get_storage),
) -> Dict[str, Any]:
    """晋升候选「离批准还差什么」（**只读遥测**，一个字段都不写）。

    判据与窗口**全在** `core.tiering.candidates_progress()` —— 与分级班车复核是
    同一份实现，所以页面与自动审核永远不会各说一套（这里只搬数字，不解释语义）。

    * 自动提名（带 `tier:auto-hot:<日>` 戳）⇒ 命中数**锚在提名日**、含提名时补的
      基数，另给 `review_at / due / pct / verdict`（班车到点会批还是会驳）；
    * 人工或子代理提名（无该戳）⇒ `verdict=manual`，只给滚动窗命中，**不给进度**；
    * 已经不是候选的 key（批过 / 驳过 / 被摘标）⇒ 从 items 里消失，前端不画条。

    超过上限**报错而不是静默截断**：截断会让"这条没进度"看起来像数据坏了。
    """
    from keepsake.core import tiering as tiering_mod

    wanted = [k.strip() for k in keys.split(",") if k.strip()]
    if len(wanted) > PROGRESS_MAX_KEYS:
        raise HTTPException(status_code=400, detail={
            "error": "too_many_keys",
            "message": f"一次最多 {PROGRESS_MAX_KEYS} 把，本次 {len(wanted)} 把",
        })
    return tiering_mod.candidates_progress(storage, wanted, t=_tiering_settings())


@router.get("/api/v1/tiering/status", dependencies=[Depends(require_session)])
def tiering_status(storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """分级班车状态（**只读端点**：不挂 `write_guard`）。

    `{enabled, last_run, last_stats, budget:{used,total,ratio}}`。
    * `budget` 与 `GET /api/v1/core/stats` 同源同口径（同一原语 `list_by_tag("core")`
      + 同一个预算函数），页面上的占用率与注入截断永远同口径；
    * `last_run` / `last_stats` 来自班车状态文件（`scripts/tiering_cron.py` 写的）。
      **从没跑过 ⇒ 两个都是 null / 空**，不是「上次成功」—— 一次没跑过的班车
      不能显示成绿灯。
    """
    from keepsake.core import tiering as tiering_mod

    t = _tiering_settings()
    rows = list(storage.list_by_tag(CORE_TAG))
    used = sum(len(str(r.get("content", "") or "")) for r in rows)
    total = config.core_char_budget()
    state = tiering_mod.read_state()
    return {
        "enabled": bool(t["enabled"]),
        "note": "" if t["enabled"] else TIERING_DISABLED_NOTE,
        "last_run": state.get("last_run") or None,
        "last_dry_run": bool(state.get("dry_run", True)),
        "last_stats": _stats_body(state),
        "settings": t,
        "budget": {
            "used": used,
            "total": total,
            "ratio": round(used * 100.0 / total, 2) if total > 0 else 0.0,
        },
    }


def _stats_body(state: Dict[str, Any]) -> Dict[str, Any]:
    """状态文件里给看板看的那部分（去掉 last_run / 路径等自述字段）。"""
    return {k: v for k, v in state.items()
            if k not in ("last_run", "state_file", "enabled", "dry_run")}


@router.put("/api/v1/settings/tiering",
            dependencies=[Depends(require_session), Depends(write_guard)])
def set_tiering(body: TieringBody) -> Dict[str, Any]:
    """设置分级班车的开关与阈值（写 config.json 的 `tiering` 一节）。

    与 `set_core_budget` **同一套纪律**：只动这一节、其余键与键序不变
    （`dict(raw)` 浅拷贝后赋值，已存在的键不换位）；写前把原 config 整份备份进
    审计备份目录，写不成功 ⇒ 一条都不写；必须打 `write_guard`（第一次改的是
    进程外的文件）。

     **confirm = 当前生效 enabled 的字符串 `"true"` / `"false"`**：这个开关决定
    班车每天会不会动常驻层，回退它的影响面是整个常驻层，所以确认串是「现在是不是
    开着」而不是「条数」（条数在另一张卡上，不防这种手滑）。

    非法值 **400**（不回落）：手改 config.json 才是「回落缺省 + warning」那层
    容错；控制台提交是机器输入，半截阈值绝不许落盘（判据与缺省表在
    `keepsake.core.tiering.validate_tiering`，与班车读配置用的是同一份 schema）。"""
    from keepsake.core import tiering as tiering_mod

    action, target = "settings.tiering", "tiering"
    try:
        clean = tiering_mod.validate_tiering(body.tiering)
    except ValueError as e:
        _reject(400, "invalid_tiering", f"tiering 配置不合法：{e}", action, target)
    current = bool(_tiering_settings()["enabled"])
    _need_text(body.confirm, str(current).lower(), action, target,
               f"当前生效的 enabled（{str(current).lower()}）")

    raw = _read_config_or_reject(action, target)
    backup = audit.backup_json(f"config.tiering.{audit.stamp()}.json", raw)
    new = dict(raw)                          # 顶层保序
    new["tiering"] = clean                   # 节内由 validate_tiering 补齐成完整一份
    _write_config_or_reject(new, action, target)
    config.forget_tiering_cache()   # 同尺寸改值时指纹可能不变 ⇒ 主动失效

    audit.record(action, target, ok=True,
                 reason=f"enabled={current} -> {clean['enabled']}; backup={backup}")
    return {"ok": True, "action": action, "enabled": clean["enabled"],
            "tiering": clean, "backup": backup}


# --------------------------------------------------------------------------
# 写闸质量地板（quality_gate 节）：只读快照 + 设置开关/阈值
# --------------------------------------------------------------------------

@router.get("/api/v1/settings/quality_gate", dependencies=[Depends(require_session)])
def get_quality_gate() -> Dict[str, Any]:
    """当前生效的 `quality_gate` 节（**只读端点**：不挂 write_guard，零写）。

    走 `keepsake.core.junk_filter.resolve_quality_gate` —— 与写面两个闸
    （pipeline / buses.distill 的 floor 闸 + sim 闸）**同一个解析函数**：
    页面显示的开关与阈值必须和真正在跑的同源，两处各解析一遍迟早漂。
    只读端点绝不因为配置坏了就 500（按缺省回，页面照常显示）。"""
    from keepsake.core.junk_filter import resolve_quality_gate

    cfg = resolve_quality_gate(_read_config_quiet())
    return {"ok": True, "quality_gate": cfg,
            "path": str(config.keepsake_config_file())}


@router.put("/api/v1/settings/quality_gate",
            dependencies=[Depends(require_session), Depends(write_guard)])
def set_quality_gate(body: QualityGateBody) -> Dict[str, Any]:
    """设置写闸质量地板（写 config.json 的 `quality_gate` 一节）。

    与 `set_tiering` **同一套纪律**：只动这一节、其余键与键序不变；写前整份
    备份进审计备份目录，写不成功 ⇒ 一条都不写；必须打 `write_guard`。
    **confirm 必须为 `true`**（这个开关决定坏句进不进库、换皮重复拦不拦，
    回退影响每一轮写面 —— 防手滑闸不许省）。

    非法值 **400**（不回落）：控制台提交是机器输入，半截值绝不许落盘（判据
    与缺省表在 `keepsake.core.junk_filter.validate_quality_gate`）。写完
    **主动失效**读取侧缓存（`invalidate_quality_gate_cache`）—— 同尺寸改值
    时 (mtime_ns, size) 指纹可能一字不变，靠它兜底（与 forget_core_budget_cache
    同一条纪律）。"""
    from keepsake.core.junk_filter import (
        invalidate_quality_gate_cache,
        load_quality_gate,
        validate_quality_gate,
    )

    action, target = "settings.quality_gate", "quality_gate"
    if body.confirm is not True:
        _reject(400, "confirm_required", "实改必须带 confirm=true", action, target)
    try:
        clean = validate_quality_gate(body.quality_gate)
    except ValueError as e:
        _reject(400, "invalid_quality_gate", f"quality_gate 配置不合法：{e}", action, target)

    raw = _read_config_or_reject(action, target)
    backup = audit.backup_json(f"config.quality-gate.{audit.stamp()}.json", raw)
    new = dict(raw)                          # 顶层保序
    new["quality_gate"] = clean              # 节内由 validate 补齐成完整一份
    _write_config_or_reject(new, action, target)
    invalidate_quality_gate_cache()          # 同尺寸改值时指纹可能不变 ⇒ 主动失效

    audit.record(action, target, ok=True,
                 reason=f"floor={clean['floor_enabled']} sim={clean['sim_gate_enabled']} "
                        f"threshold={clean['similarity_threshold']}; backup={backup}")
    return {"ok": True, "action": action, "quality_gate": clean,
            "path": str(config.keepsake_config_file()), "backup": backup}


# --------------------------------------------------------------------------
# 检索结果 LLM 筛选（screening 节）：**共用取值层**
#
# screening 的读写现由 `/api/v1/settings/ai/screening` 承担（AI 配置页那一节）。
# 下面这几个 helper **仍被 ai-settings 面调用**
# （`_ai_screening_section` → `_screening_payload`），故保留函数本体。
# --------------------------------------------------------------------------

#: 控制台可写的值域（**比 `core.screening.BOUNDS` 窄一档**）。
#:
#: 为什么要两套：那一套是「手改 config.json 时的兜底」——手写错了回落缺省 +
#: warning 就够了；这一套是「控制台提交」——机器输入，半截值**绝不许落盘**
#: （落在磁盘上的是下一轮检索真的在用的值）。
SCREENING_BOUNDS: Dict[str, Tuple[int, int]] = {
    "max_pick": (1, 30),
    "timeout_s": (10, 300),
    "max_tokens": (512, 16384),
}


def _screening_key_present(api_key_file: str) -> bool:
    """key 文件在不在（**只看文件在不在，绝不读内容**）。

    路径填错时，筛选会一路 fail-open 到 `skipped:no_key`（检索照常返回，
    只是没筛）—— 那是一种「静默失效」：配置看着对，筛选其实从没跑过。
    所以控制台要把这个状态**显式摆出来**（绿=在、黄=没找到）。
    """
    try:
        return Path(str(api_key_file or "")).expanduser().is_file()
    except OSError:
        return False


def _screening_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    """config.json 的 `screening` 节 → 控制台要的扁平视图。

    走 `core.screening.resolve_screening`（**与 MCP 侧读配置同一个函数**）：
    控制台显示的 model / 超时 / token 上限必须与真正发请求时用的**同源**，
    两处各解析一遍，早晚漂成「页面写着 90s、实际发的是 600s」。
    """
    from keepsake.core import screening as screening_mod

    section = raw.get("screening")
    resolved = screening_mod.resolve_screening(raw)
    return {
        "configured": isinstance(section, dict),
        "enabled": bool(resolved["enabled"]),
        "default_on": bool(resolved["default_on"]),
        "model": resolved["model"],
        "base_url": resolved["base_url"],
        # 协议（openai / anthropic）：缺省 openai；非法值保留原样，
        # 由适配层回落 openai 并把告警带进检测回包。
        "protocol": resolved.get("protocol") or "openai",
        "api_key_file": resolved["api_key_file"],
        "max_pick": int(resolved["max_pick"]),
        "timeout_s": int(resolved["timeout_s"]),
        "max_tokens": int(resolved["max_tokens"]),
        "key_present": _screening_key_present(resolved["api_key_file"]),
        "path": str(config.keepsake_config_file()),
        "backup_dir": str(audit.backup_dir()),
        # 值域也由后端给（前端数字输入框的 min/max 照抄它，**前端零写死**）
        "bounds": {k: [int(v[0]), int(v[1])] for k, v in SCREENING_BOUNDS.items()},
    }


# --------------------------------------------------------------------------
# AI 配置页（settings/ai）：五节快照 + 保存 + 连通检测
#
# 唯一配置源仍是 config.json（本端点写它），改完靠既有 mtime 机制热生效 ——
# **不许引入环境变量兜底 / 默认付费模型**（2026-09 退役的老坑，别复活）。
#
# **凭据真值永不下发**：GET 只回「有没有 + 路径」；新凭据由 PUT 写进
# 0600 的密钥文件（config.json 里只留路径）。内联旧值**不自动删** ——
# 迁移是人的决定：页面给一行提示，人填了新值再保存，那次保存才把旧明文摘掉。
# --------------------------------------------------------------------------

#: 四节（顺序 = 页面上的卡片顺序）。
#: PG/SQLite 从未接线 —— 页面上留着只会是一个骗人的开关）。
AI_SECTIONS: Tuple[str, ...] = ("llm", "embedder", "screening", "tiering_review")

#: **可写**的三节（各有自己的 AI 配置）。
AI_EDITABLE_SECTIONS: Tuple[str, ...] = ("llm", "embedder", "screening")

#: 复用 llm 节、**没有自己的 AI 配置**的一节 —— 对它写 ⇒ 400，指引到 llm 节。
AI_REUSE_SECTIONS: Dict[str, str] = {
    "tiering_review": "分级班车复核",
}

#: 同族说明文案（**只在后端写一次**，前端零硬编码）：
#: llm / screening 两节走的是同一条 chat 通道（协议各自可选）。
AI_CHAT_FAMILY_NOTE = "chat 接口（协议可选：OpenAI 兼容 / Anthropic）。"

#: embedder 卡里 provider 这个**只读展示项**的文案（协议说明；provider 本身可配置）。
AI_EMBEDDER_PROVIDER_DISPLAY = "OpenAI 兼容协议"

#: embedder 的**协议行**固定文案（只读）：向量接口只有一种协议。
AI_EMBEDDER_PROTOCOL_DISPLAY = "OpenAI 兼容（Embeddings）"

#: 下拉的选项与文案**由后端给**，前端零硬编码。
AI_PROTOCOL_OPTIONS: Tuple[Dict[str, str], ...] = (
    {"value": "openai", "label": "OpenAI 兼容（chat/completions）"},
    {"value": "anthropic", "label": "Anthropic（messages）"},
)

#: 协议合法值（保存时校验；运行时的非法值由适配层回落 openai）。
AI_PROTOCOL_VALUES: Tuple[str, ...] = tuple(o["value"] for o in AI_PROTOCOL_OPTIONS)

#: 密钥文件目录（env 可改：测试指临时目录；默认 ~/.config/keepsake/ai_keys）。
AI_KEYS_DIR_ENV = "KEEPSAKE_AI_KEYS_DIR"
DEFAULT_AI_KEYS_DIR = "~/.config/keepsake/ai_keys"

#: 密钥文件 0600（只有属主可读写）；目录 0700。
AI_KEY_FILE_MODE = 0o600
AI_KEY_DIR_MODE = 0o700

#: probe 的超时硬顶（秒）：各节用自己的 timeout，但**不许超过**这个值。
PROBE_TIMEOUT_CAP_S = 60

#: llm 探测的最小请求体（max_tokens 给足 512：思考型模型给小 token 会腰斩）。
PROBE_MAX_TOKENS = 512

#: screening 真函数返回的 `skipped:<原因>` → 人话（探测失败时直接回这句）。
_SCREENING_SKIP_REASON: Dict[str, str] = {
    "skipped:disabled": "筛选总开关关着（探测的是通道，不看这个开关）",
    "skipped:no_key": "没有可用凭据（key 文件找不到或为空）",
    "skipped:unconfigured": "筛选节没配全（接口地址 / 模型缺一不可）",
    "skipped:timeout": "请求超时",
    "skipped:rate_limited": "被限流（429）",
    "skipped:http_error": "连接失败（网络 / 接口不可达）",
    "skipped:bad_json": "模型回的不是合法 JSON",
    "skipped:bad_answer": "模型回的编号越界 / 重复 / 空（整份作废）",
    "skipped:error": "请求异常",
}


# --------------------------------------------------------------------------
# 凭据：读 / 写（**真值只进密钥文件，不进 config.json、不进响应**）
# --------------------------------------------------------------------------

def _ai_keys_dir() -> Path:
    """密钥文件目录（env 可改；默认 ~/.config/keepsake/ai_keys）。"""
    raw = (os.environ.get(AI_KEYS_DIR_ENV) or "").strip()
    return Path(raw or DEFAULT_AI_KEYS_DIR).expanduser()


def _write_ai_key(section_id: str, secret: str) -> Path:
    """把凭据写进 0600 的密钥文件（**绝不写进 config.json**）。

    先写临时文件再改名 ⇒ 半截文件不会留下；目录 0700、文件 0600。
    """
    d = _ai_keys_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, AI_KEY_DIR_MODE)
    except OSError:
        pass            # 目录是别人建的、改不动权限 —— 不该让这次写失败
    path = d / f"{section_id}.key"
    tmp = d / f".{section_id}.key.tmp"
    tmp.write_text(secret.strip() + "\n", encoding="utf-8")
    os.chmod(tmp, AI_KEY_FILE_MODE)
    tmp.replace(path)
    os.chmod(path, AI_KEY_FILE_MODE)
    return path


def _read_key_file(path: Any) -> str:
    """读密钥文件内容（读不到 ⇒ 空串）。**只给探测用，绝不进响应体。**"""
    try:
        return Path(str(path or "")).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _llm_secret(llm_cfg: Dict[str, Any]) -> str:
    """llm 节的凭据：内联 `api_key` 优先，其次 `key_file` 指向的文件。

    优先级与运行时 `resolve_llm_channel` **同款**，但**没有环境变量兜底** ——
    探测要如实反映 config.json 里写了什么，不能靠 env 里恰好有的 key 蒙对。
    """
    key = str(llm_cfg.get("api_key") or "").strip()
    return key or _read_key_file(llm_cfg.get("key_file"))


def _embedder_secret(emb_cfg: Dict[str, Any]) -> str:
    """embedder 节的凭据：内联 `api_key` 优先，其次 `api_key_file` 指向的文件。

    与运行时 `core.embedder.resolve_embedder_api_key` **同一份口径**。
    """
    key = str(emb_cfg.get("api_key") or "").strip()
    return key or _read_key_file(emb_cfg.get("api_key_file"))


def _scrub(text: Any, *secrets: str) -> str:
    """把凭据真值从要外发的文本里抹掉（错误摘要 / 审计理由都过这一道）。"""
    out = str(text or "")
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, "***")
    return out


def _ai_bool(value: Any) -> bool:
    """布尔解析：只认真布尔与 `true/false` 字符串（数字不认 —— 1 到底开还是关不猜）。

    与 `core.screening._parse_bool` 同款口径。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return False


def _ai_field(key: str, ftype: str, value: Any, placeholder: str = "",
              secret: bool = False, **extra: Any) -> Dict[str, Any]:
    """一个字段的描述（前端照它渲染；**数字零写死**：min/max 也由后端给）。"""
    out: Dict[str, Any] = {"key": key, "type": ftype, "value": value,
                           "secret": bool(secret), "placeholder": placeholder}
    out.update(extra)
    return out


def _ai_protocol_field(raw_value: Any) -> Dict[str, Any]:
    """协议字段（下拉）：**选项与取值域由后端给**，前端零硬编码。

    缺省 / 空 ⇒ openai（**与引入前逐字一致**：没配协议的老配置照旧走
    OpenAI 兼容通道）。
    """
    value = str(raw_value or "").strip().lower()
    if value not in AI_PROTOCOL_VALUES:
        value = "openai"
    return _ai_field("protocol", "select", value, "协议",
                     options=[dict(o) for o in AI_PROTOCOL_OPTIONS])


def _ai_protocol_label(raw_value: Any) -> str:
    """协议的中文名（只读展示用；非法值按 openai 显示）。"""
    value = str(raw_value or "").strip().lower()
    for o in AI_PROTOCOL_OPTIONS:
        if o["value"] == value:
            return o["label"]
    return AI_PROTOCOL_OPTIONS[0]["label"]


def _ai_reject_unknown(fields: Dict[str, Any], allowed: set,
                       action: str, target: str) -> None:
    """未知字段 ⇒ 400（机器输入：字段名打错就该当场红，不许静默忽略）。"""
    unknown = sorted(set(fields) - set(allowed))
    if unknown:
        _reject(400, "ai_unknown_field",
                f"不认识的字段：{'、'.join(unknown)}（这一节只认 "
                f"{'、'.join(sorted(allowed))}）", action, target)


# --------------------------------------------------------------------------
# 五节快照（GET）
# --------------------------------------------------------------------------

def _ai_llm_section(raw: Dict[str, Any]) -> Dict[str, Any]:
    cfg = raw.get("llm") if isinstance(raw.get("llm"), dict) else {}
    base_url = str(cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    protocol = str(cfg.get("protocol") or "").strip()
    inline = bool(str(cfg.get("api_key") or "").strip())
    has_key = bool(_llm_secret(cfg))
    note = AI_CHAT_FAMILY_NOTE
    if inline:
        note += ("config.json 里的 llm.api_key 是明文内联：运行时优先用它，"
                 "key_file 只在内联为空时生效（填一次新凭据保存即迁到密钥文件）。")
    return {
        "id": "llm",
        "label": "记忆提炼/合并",
        "note": note,
        "enabled": bool(base_url and model and has_key),
        "enabled_editable": False,
        "editable": True,
# 凭据**真值永不下发**：只有「有没有」这一个位（路径由系统自动管理，
        # 页面看不见 —— 用户只填 key，不碰路径）。
        "has_key": has_key,
        "protocol": protocol.lower() if protocol.lower() in AI_PROTOCOL_VALUES
        else "openai",
        "fields": [
            # 字段顺序（**三卡统一口径**：接口地址 → 模型 → 协议 → 凭据 → 其它）
            _ai_field("base_url", "text", base_url, "如 https://api.minimax.cn/v1"),
            _ai_field("model", "text", model, "如 MiniMax-M3.1-Flash"),
            _ai_protocol_field(protocol),
            # 路径型 secret 字段：**保留 key 名只为兼容既有消费方**（值只剩
            # 「有没有」，**路径不再下发**）；页面不渲染它（前端按 secret_path
            # 过滤）—— 凭据只从 api_key 那一个密码框填。
            _ai_field("key_file", "secret_path", {"set": has_key}, "", secret=True),
            _ai_field("api_key", "secret_value", {"set": has_key},
                      "留空 = 保持现有凭据不变", secret=True),
        ],
    }


def _ai_embedder_section(raw: Dict[str, Any]) -> Dict[str, Any]:
    """embedder 节（向量检索；provider 留空 = 只用 BM25）。"""
    cfg = raw.get("embedder") if isinstance(raw.get("embedder"), dict) else {}
    provider = str(cfg.get("provider") or "").strip()
    base_url = str(cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    inline = bool(str(cfg.get("api_key") or "").strip())
    has_key = bool(_embedder_secret(cfg))
    migrate = ""
    if inline:
        migrate = ("embedder.api_key 目前是明文内联：在下面填一次新凭据并保存，"
                   "它会写进 600 权限的密钥文件、config 里只留 api_key_file；"
                   "旧明文不会自动删（删不删由你这次保存决定）。")
    return {
        "id": "embedder",
        "label": "向量检索",
        "note": ("provider 留空 = 只用 BM25（没有向量，语义召回失效）；"
                 "provider 是只读展示项（要改请改 config.json）。"),
        "migrate_hint": migrate,
        "enabled": bool(provider.lower() not in ("", "default", "none")
                        and model and has_key),
        "enabled_editable": False,
        "editable": True,
        "has_key": has_key,
        # 字段顺序（**三卡统一口径**：接口地址 → 模型 → 协议 → 凭据 → 其它）：
        #   接口地址 / 模型 / 协议（只读）/ 凭据（状态条）→ provider（只读展示项，最后）
        "fields": [
            _ai_field("base_url", "text", base_url, "如 https://api.openai.com/v1"),
            _ai_field("model", "text", model, "如 text-embedding-3-small"),
            # 协议：**只读固定文案**（向量接口只有 OpenAI 兼容一种）。
            _ai_field("protocol", "text", "openai", "", readonly=True,
                      display=AI_EMBEDDER_PROTOCOL_DISPLAY),
            # 路径型 secret 字段：同 llm 节（**只留「有没有」，路径不下发**，
            # 页面按 secret_path 过滤掉）。
            _ai_field("api_key_file", "secret_path", {"set": has_key}, "",
                      secret=True),
            _ai_field("api_key", "secret_value", {"set": has_key},
                      "留空 = 保持现有凭据不变", secret=True),
            # 页面不再给「可选值输入框」（llm / screening 两卡都没这个字段，
            # 口径统一）；显示文案由后端给，前端零硬编码。
# PUT 侧**仍接受 provider 写入**（逃生门留着，不做删除式阉割）。
            _ai_field("provider", "text", provider, "", readonly=True,
                      display=AI_EMBEDDER_PROVIDER_DISPLAY),
        ],
    }


def _ai_screening_section(raw: Dict[str, Any]) -> Dict[str, Any]:
    """screening 节（检索结果筛选）—— 字段口径与 config.json 的 `screening` 节**同源**。"""
    p = _screening_payload(raw)
    protocol = str(p.get("protocol") or "").strip()
    return {
        "id": "screening",
        "label": "检索结果筛选",
        "note": ("关着 = 检索照常返回（不筛）；开着每次检索后多一次 LLM 调用。"
                 " 同族（与「记忆提炼/合并」同一接口）：" + AI_CHAT_FAMILY_NOTE),
        "enabled": bool(p["enabled"]),
        "enabled_editable": True,
        "editable": True,
        "has_key": bool(p["key_present"]),
        "protocol": protocol.lower() if protocol.lower() in AI_PROTOCOL_VALUES
        else "openai",
        # 字段顺序（**三卡统一口径**：接口地址 → 模型 → 协议 → 凭据 → 其它）：
        #   接口地址 / 模型 / 协议 / 凭据（状态条）→ 独有开关 → 数值参数（最后）
        "fields": [
            _ai_field("base_url", "text", p["base_url"], "如 https://api.minimax.cn/v1"),
            _ai_field("model", "text", p["model"], "如 MiniMax-M3.1-Flash"),
            _ai_protocol_field(protocol),
            # 路径型 secret 字段：同 llm 节（**只留「有没有」，路径不下发**，
            # 页面按 secret_path 过滤掉）。
            _ai_field("api_key_file", "secret_path",
                      {"set": bool(p["key_present"])}, "", secret=True),
            _ai_field("api_key", "secret_value", {"set": bool(p["key_present"])},
                      "留空 = 保持现有凭据不变", secret=True),
            _ai_field("default_on", "bool", bool(p["default_on"])),
            _ai_field("max_pick", "number", int(p["max_pick"]), "",
                      min=SCREENING_BOUNDS["max_pick"][0],
                      max=SCREENING_BOUNDS["max_pick"][1]),
            _ai_field("timeout_s", "number", int(p["timeout_s"]), "",
                      min=SCREENING_BOUNDS["timeout_s"][0],
                      max=SCREENING_BOUNDS["timeout_s"][1]),
            _ai_field("max_tokens", "number", int(p["max_tokens"]), "",
                      min=SCREENING_BOUNDS["max_tokens"][0],
                      max=SCREENING_BOUNDS["max_tokens"][1]),
        ],
    }


def _ai_reuse_section(section_id: str, raw: Dict[str, Any],
                      llm_ok: bool, llm_has_key: bool = False,
                      llm_protocol: str = "") -> Dict[str, Any]:
    """「只读说明卡」：没有自己的 AI 配置，全部复用 llm 节。

    协议与凭据状态**跟着 llm 节显示**（只读）：用户一眼能看出班车复核
    用的是哪条通道、有没有凭据 —— 但改要去 llm 节改。
    """
    from keepsake.core import tiering as tiering_mod
    on = bool(tiering_mod.resolve_tiering(raw).get("enabled"))
    label = "分级班车复核"
    note = ("复用 llm 节 + 班车开关（tiering.enabled）：班车关着时没有复核。"
            "下面的协议与凭据状态跟随 llm 节（只读）。")
    return {
        "id": section_id,
        "label": label,
        "note": note,
        "enabled": bool(llm_ok and on),
        "enabled_editable": False,
        "editable": False,
        "has_key": bool(llm_has_key),
        "protocol": llm_protocol or "openai",
        "fields": [
            _ai_field("protocol", "text", llm_protocol or "openai", "",
                      readonly=True, display=_ai_protocol_label(llm_protocol)),
            _ai_field("api_key", "text", "", "", readonly=True,
                      display="已设置" if llm_has_key else "未设置"),
        ],
    }


@router.get("/api/v1/settings/ai", dependencies=[Depends(require_session)])
def get_ai_settings() -> Dict[str, Any]:
    """AI 配置页的**四节快照**（只读端点：不挂 write_guard，绝不碰 config.json）。

     **凭据真值永不下发**：secret 字段只回 `{"set": true/false}`（= 有没有凭据），
    **不回显 key 内容、也不回显密钥文件路径**（路径由系统自动管理，页面看不见）；
    页面显示「已设置 / 未设置」徽标。

     只读端点**绝不因为配置坏了就 500**：config 读不出来时按缺省回
    （页面照常显示「没配」）。"""
    raw = _read_config_quiet()
    llm = _ai_llm_section(raw)
    sections = [
        llm,
        _ai_embedder_section(raw),
        _ai_screening_section(raw),
        _ai_reuse_section("tiering_review", raw, bool(llm["enabled"]),
                          bool(llm.get("has_key")), str(llm.get("protocol") or "")),
    ]
    return {"sections": sections,
            "path": str(config.keepsake_config_file()),
            "backup_dir": str(audit.backup_dir())}


# --------------------------------------------------------------------------
# 保存（PUT）：只动指定节，其余逐字节不变
# --------------------------------------------------------------------------

@router.put("/api/v1/settings/ai/{section_id}",
            dependencies=[Depends(require_session), Depends(write_guard)])
def set_ai_settings(section_id: str,
                    body: Dict[str, Any] = Body(default_factory=dict)) -> Dict[str, Any]:
    """保存 AI 配置（写 config.json 的**一节**）。

     **只动这一节**：读整份 → 只改这一节 → 原样回写（顶层键序不变，
    已存在的键不换位）—— config.json 里还有存储后端、班车站等配置，
    「改 AI」顺手重排/丢键就能让 provider 读不到 DSN。
    写前把原 config 整份备份进审计备份目录（`audit.backup_json`），
    写不成功 ⇒ 一条都不写；必须打 `write_guard`（改的是**进程外**的文件）。

     **凭据不落 config.json**：新凭据写进 0600 的密钥文件
    （`~/.config/keepsake/ai_keys/<节>.key`），config 里只留路径。
    内联的旧明文**只在这次明确给了新凭据时**才摘掉（迁移是人的决定，
    页面先给一行提示让人自己决定）。

    越界 / 空串 ⇒ 400 带人话（控制台提交是机器输入，半截值绝不许落盘）。

    `tiering_review` 一节**没有独立配置** ⇒ 400，
    指引去改 llm 节。"""
    action, target = f"settings.ai.{section_id}", section_id
    if section_id in AI_REUSE_SECTIONS:
        _reject(400, "ai_section_not_editable",
                f"{AI_REUSE_SECTIONS[section_id]}没有独立配置（复用 llm 节）：请改 llm 节",
                action, target)
    if section_id not in AI_EDITABLE_SECTIONS:
        _reject(400, "ai_section_unknown", f"没有这一节：{section_id}", action, target)
    if (body or {}).get("confirm") is not True:
        _reject(400, "confirm_required",
                "保存 AI 配置必须带 confirm=true（这是一次配置写操作）", action, target)

    fields = {k: v for k, v in (body or {}).items() if k != "confirm"}
    raw = _read_config_or_reject(action, target)
    old = raw.get(section_id)
    section = dict(old) if isinstance(old, dict) else {}
    notes: List[str] = []
    key_file: str = ""      # 本次写入的密钥文件路径（没写凭据 ⇒ 空串）

    if section_id == "llm":
        _ai_reject_unknown(fields, {"base_url", "model", "key_file", "api_key",
                                    "protocol"},
                           action, target)
        if "base_url" in fields:
            v = str(fields["base_url"] or "").strip()
            if not v:
                _reject(400, "ai_invalid", "接口地址不能为空（llm 通道靠它发请求）",
                        action, target)
            if not v.startswith(("http://", "https://")):
                _reject(400, "ai_invalid",
                        f"接口地址要以 http:// 或 https:// 开头：{v[:60]}", action, target)
            section["base_url"] = v.rstrip("/")
        if "model" in fields:
            v = str(fields["model"] or "").strip()
            if not v:
                _reject(400, "ai_invalid", "模型名不能为空", action, target)
            section["model"] = v
        if "protocol" in fields:
            v = str(fields["protocol"] or "").strip().lower()
            if v not in AI_PROTOCOL_VALUES:
                _reject(400, "ai_invalid",
                        f"协议只能是 {' 或 '.join(AI_PROTOCOL_VALUES)}：{v[:40]}",
                        action, target)
            section["protocol"] = v
        if "key_file" in fields:
            v = str(fields["key_file"] or "").strip()
            if v:
                section["key_file"] = v
        if "api_key" in fields:
            v = str(fields["api_key"] or "").strip()
            if v:
                path = _write_ai_key("llm", v)
                key_file = str(path)
                section["key_file"] = key_file
                if section.pop("api_key", None):
                    notes.append("旧的内联明文已从 config.json 移除（凭据改走密钥文件）")
                notes.append("新凭据已写入密钥文件（600 权限，路径由系统管理）")

    elif section_id == "embedder":
        _ai_reject_unknown(fields, {"provider", "base_url", "model",
                                    "api_key_file", "api_key"}, action, target)
        if "provider" in fields:
            section["provider"] = str(fields["provider"] or "").strip()
        if "base_url" in fields:
            section["base_url"] = str(fields["base_url"] or "").strip().rstrip("/")
        if "model" in fields:
            section["model"] = str(fields["model"] or "").strip()
        if "api_key_file" in fields:
            v = str(fields["api_key_file"] or "").strip()
            if v:
                section["api_key_file"] = v
        if "api_key" in fields:
            v = str(fields["api_key"] or "").strip()
            if v:
                path = _write_ai_key("embedder", v)
                key_file = str(path)
                section["api_key_file"] = key_file
                if section.pop("api_key", None):
                    notes.append("旧的内联明文已从 config.json 移除（凭据改走密钥文件）")
                notes.append("新凭据已写入密钥文件（600 权限，路径由系统管理）")

    else:   # screening
        _ai_reject_unknown(fields, {"enabled", "default_on", "model", "base_url",
                                    "api_key_file", "api_key", "protocol",
                                    "max_pick", "timeout_s", "max_tokens"},
                           action, target)
        if "enabled" in fields:
            section["enabled"] = _ai_bool(fields["enabled"])
        if "default_on" in fields:
            section["default_on"] = _ai_bool(fields["default_on"])
        if "model" in fields:
            v = str(fields["model"] or "").strip()
            if not v:
                _reject(400, "screening_invalid", "模型名不能为空（筛选靠它发请求）",
                        action, target)
            section["model"] = v
        if "base_url" in fields:
            v = str(fields["base_url"] or "").strip()
            if not v:
                _reject(400, "screening_invalid",
                        "接口地址不能为空（要带 /v1 这样的完整前缀）", action, target)
            section["base_url"] = v.rstrip("/")
        if "protocol" in fields:
            v = str(fields["protocol"] or "").strip().lower()
            if v not in AI_PROTOCOL_VALUES:
                _reject(400, "ai_invalid",
                        f"协议只能是 {' 或 '.join(AI_PROTOCOL_VALUES)}：{v[:40]}",
                        action, target)
            section["protocol"] = v
        if "api_key_file" in fields:
            v = str(fields["api_key_file"] or "").strip()
            if v:
                section["api_key_file"] = v
        if "api_key" in fields:
            v = str(fields["api_key"] or "").strip()
            if v:
                path = _write_ai_key("screening", v)
                key_file = str(path)
                section["api_key_file"] = key_file
                notes.append("新凭据已写入密钥文件（600 权限，路径由系统管理）")
        for name, (lo, hi) in SCREENING_BOUNDS.items():
            if name not in fields:
                continue
            try:
                value = int(fields[name])
            except (TypeError, ValueError):
                _reject(400, "screening_out_of_range", f"{name} 必须是整数", action, target)
            if not (lo <= value <= hi):
                _reject(400, "screening_out_of_range",
                        f"{name} 必须在 {lo}~{hi} 之间，本次 {value}", action, target)
            section[name] = value

    new = dict(raw)                       # 顶层保序
    new[section_id] = section             # 只动这一节
    backup = audit.backup_json(f"config.ai.{audit.stamp()}.json", raw)
    _write_config_or_reject(new, action, target)

    from keepsake.core import screening as screening_mod
    from keepsake.core.ops import consolidator as consolidator_mod

    screening_mod.invalidate_cfg_cache()      # 同尺寸改值时指纹可能不变 ⇒ 主动失效
    consolidator_mod.invalidate_channel_cache()

# 审计只记**字段名**，绝不记值（值里可能有凭据）。
    audit.record(action, target, ok=True,
                 reason=f"fields={sorted(fields)}; backup={backup}; "
                        f"path={config.keepsake_config_file()}")
    return {"ok": True, "action": action, "section": section_id, "notes": notes,
            "key_file": key_file, "backup": backup,
            "path": str(config.keepsake_config_file())}


# --------------------------------------------------------------------------
# 连通检测（POST）：各节定制，**读性质**（不写库、不改 config），但计入审计
# --------------------------------------------------------------------------

def _probe_body_summary(resp: Any, limit: int = 200) -> str:
    """错误体摘要（截 200 字；**调用方负责再抹一遍凭据**）。"""
    try:
        text = resp.text or ""
    except Exception:       # noqa: BLE001 —— 摘要失败不许掀翻探测
        text = ""
    return text[:limit]


def _probe_llm(raw: Dict[str, Any]) -> Dict[str, Any]:
    """llm 连通检测：真发一条最小 chat completion（prompt=ping）。

     `max_tokens` 给足 512：思考型模型给小 token 会「想不完就腰斩」。
    `core.llm_http`（openai / anthropic 分叉）；**非法协议值回落 openai
    并在回包里带告警**（手改 config.json 写错协议名要看得见）。"""
    from keepsake.core.ops.consolidator import LLM_TIMEOUT, resolve_llm_channel

    cfg = raw.get("llm") if isinstance(raw.get("llm"), dict) else {}
    channel = resolve_llm_channel(raw)
    base_url = str(channel.get("base_url") or "").rstrip("/")
    model = str(channel.get("model") or "").strip()
    key = _llm_secret(cfg)
    if not base_url or not model or not key:
        return {"ok": False, "section": "llm", "error": "not_configured",
                "message": "llm 节没配全（接口地址 / 模型 / 凭据缺一不可）"}
    protocol = str(cfg.get("protocol") or "").strip()
    warning = llm_http.protocol_warning(protocol)
    call_cfg = {
        "base_url": base_url,
        "model": model,
        "protocol": protocol,
        "api_key": key,
        "max_tokens": PROBE_MAX_TOKENS,
        "temperature": 0,
    }
    timeout = min(float(LLM_TIMEOUT), float(PROBE_TIMEOUT_CAP_S))
    started = time.monotonic()
    try:
        detail = llm_http.chat_completion_detail(
            call_cfg, [{"role": "user", "content": "ping"}],
            timeout=timeout, client=get_client(base_url, timeout))
    except httpx.TimeoutException:
        return {"ok": False, "section": "llm", "error": "timeout",
                "message": f"请求超时（{timeout:.0f}s 上限）"}
    except llm_http.LlmHttpStatusError as e:
        latency = int((time.monotonic() - started) * 1000)
        out: Dict[str, Any] = {"ok": False, "section": "llm",
                               "status": e.status_code,
                               "error": f"http_{e.status_code}",
                               "latency_ms": latency,
                               "message": _scrub(e.body, key)[:200]}
        if warning:
            out["warning"] = warning
        return out
    except (ValueError, KeyError, IndexError, TypeError):
        latency = int((time.monotonic() - started) * 1000)
        out = {"ok": False, "section": "llm",
               "error": "bad_response", "latency_ms": latency,
               "message": "响应不是合法的 chat completion（choices 为空或不是 JSON）"}
        if warning:
            out["warning"] = warning
        return out
    except Exception as e:      # noqa: BLE001 —— 探测不许抛穿
        return {"ok": False, "section": "llm", "error": "http_error",
                "message": _scrub(f"{type(e).__name__}: {e}", key)[:200]}
    latency = int((time.monotonic() - started) * 1000)
    out = {"ok": True, "section": "llm", "latency_ms": latency,
           "finish_reason": detail["finish_reason"], "model": model,
           "protocol": detail["protocol"]}
    if warning:
        out["warning"] = warning
    return out


def _probe_embedder(raw: Dict[str, Any]) -> Dict[str, Any]:
    """embedder 连通检测：真发一条 embed（输入「检测」），报告维度与延迟。"""
    from keepsake.core.embedder import EMBED_TIMEOUT_S, resolve_dimension

    cfg = raw.get("embedder") if isinstance(raw.get("embedder"), dict) else {}
    base_url = str(cfg.get("base_url") or "").strip().rstrip("/")
    model = str(cfg.get("model") or "").strip()
    key = _embedder_secret(cfg)
    if not base_url or not model or not key:
        return {"ok": False, "section": "embedder", "error": "not_configured",
                "message": "embedder 节没配全（接口地址 / 模型 / 凭据缺一不可）"}
    body = {"model": model, "input": "检测"}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    timeout = min(float(EMBED_TIMEOUT_S), float(PROBE_TIMEOUT_CAP_S))
    started = time.monotonic()
    try:
        resp = get_client(base_url, timeout).post(f"{base_url}/embeddings",
                                                  json=body, headers=headers)
    except httpx.TimeoutException:
        return {"ok": False, "section": "embedder", "error": "timeout",
                "message": f"请求超时（{timeout:.0f}s 上限）"}
    except Exception as e:      # noqa: BLE001 —— 探测不许抛穿
        return {"ok": False, "section": "embedder", "error": "http_error",
                "message": _scrub(f"{type(e).__name__}: {e}", key)[:200]}
    latency = int((time.monotonic() - started) * 1000)
    if resp.status_code >= 400:
        # 400 / 20015 这类错误体**原样转述**（截 200 字，凭据已抹掉）
        return {"ok": False, "section": "embedder", "status": int(resp.status_code),
                "error": f"http_{resp.status_code}", "latency_ms": latency,
                "message": _scrub(_probe_body_summary(resp), key)[:200]}
    try:
        dim = len(resp.json()["data"][0]["embedding"])
    except (ValueError, KeyError, IndexError, TypeError):
        return {"ok": False, "section": "embedder", "status": int(resp.status_code),
                "error": "bad_response", "latency_ms": latency,
                "message": "响应不是合法的 embeddings 结果（data[0].embedding 缺失）"}
    return {"ok": True, "section": "embedder", "latency_ms": latency,
            "dimension": dim, "registered_dimension": resolve_dimension(model),
            "model": model}


def _probe_screening(raw: Dict[str, Any]) -> Dict[str, Any]:
    """screening 连通检测：**走 core/screening.py 的真函数**发一个小样本选择请求。

    探的是**通道**（模型 / 接口 / 凭据能不能用），不是那个总开关 ——
    所以这里临时把 enabled 按 true 传给真函数（**不改 config.json**）。
    """
    from keepsake.core import screening as screening_mod

    cfg = screening_mod.resolve_screening(raw)
    probe_cfg = dict(cfg)
    probe_cfg["enabled"] = True
    probe_cfg["timeout_s"] = min(int(cfg["timeout_s"]), PROBE_TIMEOUT_CAP_S)
    warning = llm_http.protocol_warning(cfg.get("protocol"))
    candidates = [
        {"content": "Keepsake 是跑在本机的记忆库，记忆只留在本地。"},
        {"content": "北京今天的天气是晴。"},
    ]
    started = time.monotonic()
    picked, status = screening_mod.pick_relevant("Keepsake 是什么？", candidates, probe_cfg)
    latency = int((time.monotonic() - started) * 1000)
    if status != "ok":
        out: Dict[str, Any] = {"ok": False, "section": "screening", "error": status,
                               "latency_ms": latency,
                               "message": _SCREENING_SKIP_REASON.get(status,
                                                                   "筛选请求没成功")}
        if warning:
            out["warning"] = warning
        return out
    out = {"ok": True, "section": "screening", "latency_ms": latency,
           "picked": list(picked), "of": len(candidates), "status": status}
    if warning:
        out["warning"] = warning
    return out


@router.post("/api/v1/settings/ai/{section_id}/probe",
             dependencies=[Depends(require_session), Depends(write_guard)])
def probe_ai_settings(section_id: str) -> Dict[str, Any]:
    """连通检测（**读性质**：不写库、不改 config；但计入审计）。

     **永不抛穿**：任何失败都结构化回包（`ok=false` + 原因 + 耗时），
    页面上只显示一行状态，不弹栈。成功时带各自的细节：
    llm → finish_reason；embedder → 向量维度；screening → 挑中的编号。"""
    action, target = f"settings.ai.probe.{section_id}", section_id
    if section_id in AI_REUSE_SECTIONS:
        _reject(400, "ai_section_not_editable",
                f"{AI_REUSE_SECTIONS[section_id]}没有独立配置（复用 llm 节）："
                f"检测请用 llm 节", action, target)
    if section_id not in AI_EDITABLE_SECTIONS:
        _reject(400, "ai_section_unknown", f"没有这一节：{section_id}", action, target)

    raw = _read_config_quiet()
    try:
        if section_id == "llm":
            result = _probe_llm(raw)
        elif section_id == "embedder":
            result = _probe_embedder(raw)
        else:
            result = _probe_screening(raw)
    except Exception as e:      # noqa: BLE001 —— 探测不许抛穿
        result = {"ok": False, "section": section_id, "error": "probe_error",
                  "message": _scrub(f"{type(e).__name__}: {e}")[:200]}
# 审计只记结果与耗时，不记响应体（里面可能有上游回显的凭据）。
    audit.record(action, target, ok=bool(result.get("ok")),
                 reason=f"ok={bool(result.get('ok'))}; error={result.get('error', '')}; "
                        f"latency_ms={result.get('latency_ms', '')}")
    return result


# --------------------------------------------------------------------------
# 勾选批量：改数据（ops/bulk）与纯读（ops/bulk-export）
# --------------------------------------------------------------------------

#: 一次勾选操作的上限。500 条既是交互上限，也压住了单次请求体；超了报 400
#: 而不是截断成「前 500 条」（被截断的批量写 = 用户以为都做了、实际没做）。
BULK_MAX_KEYS = 500

#: 批量动作白名单 —— 每一条都必须有对应的**单条**端点与同一存储路径
BULK_ACTIONS = ("promote", "demote", "archive", "delete")


def _dedup_keys(raw: List[str], action: str, target: str) -> List[str]:
    """勾选的 keys 去重 + 区间校验（保序：与用户勾选顺序一致，回包好对账）。"""
    keys: List[str] = []
    seen = set()
    for k in raw or []:
        s = str(k).strip()
        if s and s not in seen:
            seen.add(s)
            keys.append(s)
    if not keys:
        _reject(400, "bulk_no_keys", "keys 不能为空（请先勾选条目）", action, target)
    if len(keys) > BULK_MAX_KEYS:
        _reject(400, "bulk_too_large",
                f"一次最多 {BULK_MAX_KEYS} 条，本次 {len(keys)} 条：请分批操作（超限不截断）",
                action, target)
    return keys


def _err_code(e: HTTPException) -> str:
    """把 `_apply` 抛出的 HTTPException 收回成可读原因码（批量语义：逐条记，不中断）。"""
    detail = e.detail
    if isinstance(detail, dict):
        return str(detail.get("error") or f"http_{e.status_code}")
    return f"http_{e.status_code}"


@router.post("/api/v1/ops/bulk",
             dependencies=[Depends(require_session), Depends(write_guard)])
def bulk_ops(body: BulkActionBody, storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """**勾选批量**写：promote / demote / archive / delete。

     **逐条走单条端点的同一存储函数**（`_with_core` + `_apply` 打标签、
    `_apply` 归档、`audit.backup_fragment` + `delete_fragments_batch` 真删），
    不是另写一份 SQL：单条端点是这条路线的唯一语义来源，复制一份迟早漂移。

    确认串 = **去重后的选中条数**（与 merge/forget 的「当前计数」同一防手滑口径）：
    勾了 37 条却手输 38 个都不会放行 ⇒ 「我要删的这一批」和「我点确认的那一批」
    必须是同一个数。

    **单条失败不中断整批**：不存在 / 已是常驻 / 不在常驻 / 后端拒写，各自在
    `failed` 里带原因码返回，其余照常执行 —— 批量里 499 条成功不该被第 500 条
    拖成整批 0 成功。审计另记一条批次汇总（成败数 + 备份目录）。

    真删仍是**先逐条备份**、后删：某条备份写不进（磁盘满）就跳过那一条并记
    `backup_failed`（宁删不成，与单条端点同一纪律）。"""
    if body.action not in BULK_ACTIONS:
        _reject(400, "bulk_bad_action",
                f"action 只支持 {list(BULK_ACTIONS)}，本次 {body.action!r}",
                "ops.bulk", "-")
    action = f"ops.bulk.{body.action}"
    keys = _dedup_keys(body.keys, action, "batch")
    _need_text(body.confirm, str(len(keys)), action, "batch",
               f"本次勾选的 {len(keys)} 条")

    failed: List[Dict[str, str]] = []
    succeeded = 0
    for key in keys:
        try:
            row = storage.get_fragment(key)
            if not row:
                failed.append({"key": key, "reason": "not_found"})
                continue
            if body.action == "archive":
                # 与 archive_fragment 同一路径：备份 → is_archived=1 + valid_until
                # （版本化失效，不物理删；重复归档幂等，与单条端点一致）
                audit.backup_fragment(key, row)
                _apply(storage, key,
                       {"is_archived": "1", "valid_until": _now_iso()}, action)
            elif body.action == "delete":
                audit.backup_fragment(key, row)        # 写不进 ⇒ OSError ⇒ 该条跳过
                if storage.delete_fragments_batch([key]) != 1:
                    failed.append({"key": key, "reason": "delete_failed"})
                    continue
            else:
                on = body.action == "promote"
                has = CORE_TAG in _tag_list(row.get("tags"))
                if has == on:                          # 已在那一层 / 不在那一层
                    failed.append({"key": key,
                                    "reason": "already_core" if on else "not_core"})
                    continue
                audit.backup_fragment(key, row)
                _apply(storage, key,
                       {"tags": _with_core(row.get("tags"), on)}, action)
            succeeded += 1
        except HTTPException as e:        # _apply 回读对不上 / 后端拒写
            failed.append({"key": key, "reason": _err_code(e)})
        except OSError:                   # 备份落盘失败 —— 这条宁删不成
            failed.append({"key": key, "reason": "backup_failed"})

    backup_dir = str(audit.backup_dir()) if body.action == "delete" else None
    audit.record(action, f"batch:{len(keys)}", ok=bool(succeeded) or not failed,
                 reason=f"requested={len(keys)}; succeeded={succeeded}; "
                        f"failed={len(failed)}; backup_dir={backup_dir or '-'}")
    out: Dict[str, Any] = {"ok": True, "action": body.action,
                           "requested": len(keys), "succeeded": succeeded,
                           "failed": failed}
    if backup_dir:
        out["backup_dir"] = backup_dir
    return out


@router.post("/api/v1/ops/bulk-export", dependencies=[Depends(require_session)])
def bulk_export(body: BulkExportBody,
                storage: Any = Depends(get_storage)) -> StreamingResponse:
    """**勾选批量导出**（JSONL / CSV）。**只读端点**：不挂 `write_guard`。

    为什么是 POST 而不是 `GET /api/v1/export?keys=a,b,c`：500 个 key 拼进 query
    约 11KB，nginx/uvicorn 的请求行上限（默认 8K）会直接 431 —— 「勾选导出」在最
    大的勾选规模上必然失败。走 body 就没有这个上限。

     **鉴权仍与 GET /api/v1/export 同级**（`require_session`）：它是纯读，但导出
    的是记忆全文，不是公开端点；只是不挂 `write_guard`（不改数据，不必为审计
    落盘位置 fail-closed）。"""
    keys = _dedup_keys(body.keys, "memory.bulk_export", "batch")
    rows = storage.get_fragments_batch(keys)
    data = [dict(rows.get(k) or {}, key=k) for k in keys]
    ext = "csv" if body.format == "csv" else "jsonl"
    media = ("text/csv; charset=utf-8" if ext == "csv"
             else "application/x-ndjson; charset=utf-8")
    fname = f"keepsake-selected-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M')}.{ext}"
    return StreamingResponse(_stream(data, ext), media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{fname}"',
        "Cache-Control": "no-store",
    })


# --------------------------------------------------------------------------
# 导入模板（只读下载）
# --------------------------------------------------------------------------

#: 三种导入模板。**每行都是合法可导入的 JSON**（不塞 `#` 注释行 —— 用户多半
#: 直接把模板改完当 JSONL 喂进来，注释行会被解析成坏行）。示例里零 IP、零口令、
#: 零真实业务数字，全是 `示例`/`demo` 这类占位。
IMPORT_TEMPLATES: Dict[str, str] = {
    "memory": (
        '{"content":"示例：一条要进检索层的记忆","tags":"demo,import"}\n'
        '{"content":"示例：第二条记忆。tags 可省略，省略即空标签；'
        'core / core_candidate / shared / agent:* 是治理保留标签，写了会被后端拒收或剥除"}\n'
    ),
    "kb": (
        '{"title":"示例文档标题","content":"示例正文，可多行\\n转义"}\n'
        '{"title":"示例：第二篇文档","content":"标题与正文都必填，任一为空这篇会被拒收（不静默丢）"}\n'
    ),
    "core": (
        '{"content":"示例：一条要进检索层的记忆","tags":"demo,import"}\n'
        '{"content":"示例：想直接进常驻层？在「常驻层」页点「导入」并勾选「导入即升常驻」，'
        '不必手打 core 标签（core / core_candidate 由后端管控，写了也会被拒收或剥除）",'
        '"tags":"demo,core_candidate"}\n'
    ),
}


@router.get("/api/v1/import/template", dependencies=[Depends(require_session)])
def import_template(
    kind: str = Query("memory", pattern="^(memory|kb|core)$", description="模板形态"),
) -> PlainTextResponse:
    """下载导入模板（JSONL 示例）。**只读端点**：不挂 `write_guard`。

    为什么要有它：导入弹框要求每行一个 JSON 对象，但字段名/形状（记忆条目是
    `content`，知识库是 `title`+`content`）只能靠猜 —— 猜错的表现是「导入了 N 条
    但全是 0」，用户无从判断是自己文件错了还是功能坏了。
    """
    return PlainTextResponse(
        IMPORT_TEMPLATES[kind],
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="keepsake-import-template-{kind}.jsonl"',
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------
# 待审条目计数（read-only · 控制台侧栏徽标的唯一取数口）
# --------------------------------------------------------------------------

@router.get("/api/v1/review/counts", dependencies=[Depends(require_session)])
def review_counts(storage: Any = Depends(get_storage)) -> Dict[str, Any]:
    """待审条目的全量计数（**只读端点**：不挂 `write_guard`，零写动作）。

    返回 `{promote_candidates, demote_candidates, kb_pending}`：
      * `promote_candidates` = 检索层条目打着 `core_candidate`（人工升常驻 / 班车
        提名）的待审条数；
      * `demote_candidates`  = 班车压力轨提名退位的待审条数（挂着
        `tier:demote-candidate`）；
      * `kb_pending`         = 知识库 `documents.status='pending'`
        （子代理经 MCP/通用接口提交等审核）。

    三类都是**全库口径**（顶部徽标的数必须永远等于库里实际待审数），
    与既有的 `fragments?tag=core_candidate` / `tier:demote-candidate` 列表
    与 `kb/pending` 端点的口径一字一致 —— 一边动口径、另一边不跟上 =
    看见和动手的数对不上。

    另带一段 `quality_suspect`（质量地板疑似件计数，distill_quality_gate_wire
    加的一段 —— 复用既有 stats 面，不新增独立页面）：`list_by_tag` 同一原语
    按 `tier:quality-suspect`（判据单点 `storage_shared.QUALITY_SUSPECT_TAG`）
    数全库。读失败退 0（侧栏计数的一个差分，不拖红整页）。

    缺列降级（与 `kb_router.kb_type_counts` 同款）：
      * 记忆库缺 `core_candidate` / `tier:demote-candidate` 标签 ⇒ 对应值为 0
        （list_by_tag 本就返回 []，无需特判）；
      * 知识库未配置 / 库缺 `documents` 表 / `status` 列 ⇒ `kb_pending=0`，**不**
        让整页 500 ——
         单点失败不许把记忆侧的徽标也拖没（侧栏常驻指望的是 promote/demote
        那两个数，知识库挂就挂知识库那颗）。

    复用 `storage.list_by_tag` 这一个原语：两后端（PG / SQLite）的标签
    计数就是它，不在 ops 层另发明 SQL 方言分支。"""
    from keepsake.core import tiering as tiering_mod
    from . import kb as kb_mod

    promote = len(list(storage.list_by_tag(tiering_mod.CANDIDATE_TAG) or []))
    demote = len(list(storage.list_by_tag(tiering_mod.DEMOTE_CANDIDATE_TAG) or []))
    # 质量疑似件计数：单点降级（读失败退 0），不波及 promote/demote 两个主数。
    try:
        from keepsake.core.shared import QUALITY_SUSPECT_TAG
        suspect = len(list(storage.list_by_tag(QUALITY_SUSPECT_TAG) or []))
    except Exception:          # noqa: BLE001 —— 侧栏的一个差分，挂了退 0
        suspect = 0
    kb_pending = 0
# 知识库未配置 / 缺列 / 不存在文档表：单点降级，不波及 promote/demote。
    # 与 `kb_router.kb_pending` 行为不同是因为后者是页面入口（KB 真有问题就该
    # 给白话 500），这里只是侧栏计数（一行字挂了 ≠ 整页炸）。
    try:
        tabs = kb_mod._table_columns(kb_mod._ident(config.pg_schema()),
                                     (config.KB_TABLE_DOCUMENTS,))
        docs_cols = tabs.get(config.KB_TABLE_DOCUMENTS) or set()
        d_status = next((kb_mod._ident(c) for c in ("status",) if c in docs_cols), None)
        if d_status:
            with kb_mod._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT COUNT(*) AS n "
                        f"FROM {kb_mod._ident(config.pg_schema())}.{config.KB_TABLE_DOCUMENTS} "
                        f"WHERE {d_status} = %s",
                        [kb_mod.ingest.STATUS_PENDING],
                    )
                    row = cur.fetchone() or {}
            kb_pending = int(row.get("n") or 0)
    except Exception:
        # 包括 HTTPException（如 KB 未配置/Schema 不存在）—— 这里是侧栏计数
        # 的一个差分，KB 真有错写由 /kb/pending 端点负责给白话 500，
        # 这里挂 = 整页红，不值。
        kb_pending = 0
    return {
        "promote_candidates": promote,
        "demote_candidates": demote,
        "quality_suspect": suspect,
        "kb_pending": kb_pending,
    }
