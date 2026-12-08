# config.json `tiering.demote_stale` 节 —— 常驻层时效降级轨（S10-r2）

> 本文件是 `~/.config/keepsake/config.json` 的 `tiering.demote_stale` 节形状文档。
> 代码侧唯一取用口：`keepsake.core.tiering.resolve_tiering` / `_rule_core_stale_demote`；
> 只读视图：`GET /api/v1/core/stale`。

## 节形状

```jsonc
{
  "tiering": {
    "enabled": false,          // 班车总开关（缺省关）
    "demote_stale": {
      "window_days": 90,              // 「挂常驻满一个窗口 + 窗口内命中 ≤ 阈值」的双判据窗口
      "hit_threshold": 1,             // 窗口内命中数 ≤ 此值 ⇒ 冷
      "nominated_buffer_days": 14,    // 提名后缓冲期满才谈自动降
      "auto_execute": false,          // false = 只提名/统计待退；true = 缓冲期满真降（摘 core 标不删行）
      "exempt_tag": "core:permanent"  // 带此标签的条目永不提名
    }
  }
}
```

## 字段

| 字段 | 缺省 | 说明 |
|---|---|---|
| `window_days` | 90 | 双判据窗口：条目须挂常驻 ≥ N 天（自 `updated_at`/`created` 起算）且窗口内命中 ≤ `hit_threshold`。非法回落 90。 |
| `hit_threshold` | 1 | 命中数下限（1 起步，0 会让整轨失效）。`==` 阈值算冷，`>` 阈值不提名也不摘标。 |
| `nominated_buffer_days` | 14 | 提名日戳（`tier:auto-hot:<日>`）起算的缓冲期；期满且 `auto_execute=true` 才真降。 |
| `auto_execute` | false | 自动降总闸。false 时缓冲期满只进 `stats.demote_stale.pending`，批不批在人手里。 |
| `exempt_tag` | `core:permanent` | 豁免标签：命中的条目永不提名（与 `demote_exempt.explicit_core` 两套口径互不覆盖）。 |

## 两段式动作（同一张候选队列）

1. **提名**：冷条目挂 `tier:demote-candidate` + `tier:auto-hot:<提名日>`（进既有审核队列，不新造徽标）；
2. **到期降**：缓冲期满且 `auto_execute=true` ⇒ `_demote` 只摘 core 标**不删行**，加
   `tier:auto-demoted:<日>` 留痕；false 只统计待退（pending）。

## 只读视图

`GET /api/v1/core/stale` 返回 `{window_days, hit_threshold, nominated_buffer_days,
auto_execute, items:[{key, hits, nominated_at, days_left, state}]}`，state ∈
`none | nominated | demoted`；条目一次全量、不分页、不回正文。
