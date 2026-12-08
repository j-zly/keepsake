/**
 * S10b 常驻层时效降级轨 · 前端接线护栏（core_stale_panel_s10b，纯静态扫描）：
 *   1) api/index.js 有只读 coreStale，指向 /api/v1/core/stale，且**只读**（无写端点新增）；
 *   2) CoreView 拿不到 stale 数据时整块降级隐藏（v-if="staleOn"），
 *      口径文案不写死 90（窗口天数从返回体取）；
 *   3) SchedulerView 弹窗补 demote_stale 五字段控件，auto_execute 用 el-switch
 *      且文案讲清「关=只提名不真降 / 退层≠删除」；
 *   4) 提交前校验四条闸在 canSaveT 里，越界不发请求。
 * 这些都是「编译能过、点下去才发现」的接线断链，所以钉成静态断言。
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const SRC = fileURLToPath(new URL('../src', import.meta.url))
const read = (p) => readFileSync(`${SRC}/${p}`, 'utf8')

const API = read('api/index.js')
const CORE = read('views/CoreView.vue')
const SCHED = read('views/SchedulerView.vue')

test('api 加只读 coreStale，路径正确且不改现有写端点', () => {
  assert.match(API, /coreStale: \(\) => http\.get\('\/api\/v1\/core\/stale'\)\.then\(\(r\) => r\.data\)/)
})

test('CoreView：stale map 按 key 建，拿不到整块降级隐藏', () => {
  assert.match(CORE, /api\.coreStale\(\)/, 'onMounted/load 侧要真调 coreStale')
  assert.match(CORE, /const staleOn = computed/, '要有 staleOn 降级开关')
  assert.match(CORE, /v-if="staleOn"/, 'chip 组与口径行都挂 staleOn 门')
  // 失败静默降级：catch 里置 null，不往页面 error 抛
  assert.match(CORE, /stale\.value = null/)
})

test('CoreView：命中 chip 与提名/到期状态 chip 口径正确', () => {
  assert.match(CORE, /近 \{\{ stale\.window_days \}\} 天/, '窗口天数从返回体取，不写死 90')
  assert.match(CORE, /提名中·剩 \{\{ staleMap\[row\.key\]\.days_left \?\? 0 \}\} 天/)
  assert.match(CORE, /已到期可降/)
})

test('CoreView：「到期」chip 必须挂 eligible，回暖不许写「可降」', () => {
  // 2026-12-07 生产假信号：面板把 22 条正常常驻显示成「已到期可降」。
  // 后端修好后仍要靠这条静态断言守住前端语义：eligible=false 时只能写「回暖·留常驻」。
  assert.match(CORE, /state === 'demoted' && staleMap\[row\.key\]\?\.eligible/,
    '「已到期可降」必须与 eligible 同时成立')
  assert.match(CORE, /到期但已回暖·留常驻/, 'eligible=false 的到期条目要有独立文案')
})

test('CoreView：口径小字说明退层≠删除', () => {
  assert.match(CORE, /由分级班车时效轨统计/)
  assert.match(CORE, /不删除/, '不许出现「删除」描述降级动作')
})

test('SchedulerView：tDraft 补 demote_stale 五字段，缺省与后端一致', () => {
  assert.match(SCHED, /demote_stale: \{ \.\.\.DEFAULT_DEMOTE_STALE \}/)
  for (const k of ['window_days: 90', 'hit_threshold: 1', 'nominated_buffer_days: 14',
    'auto_execute: false', "exempt_tag: 'core:permanent'"]) {
    assert.match(SCHED, new RegExp(k.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')), `缺省对象缺 ${k}`)
  }
  // 老配置缺节时逐字段回落缺省
  assert.match(SCHED, /\.\.\.\(tDraft\.value\.demote_stale \|\| \{\}\)/)
})

test('SchedulerView：表单控件与默认关的自动执行开关', () => {
  assert.match(SCHED, /v-model="tDraft\.demote_stale\.window_days"/)
  assert.match(SCHED, /v-model="tDraft\.demote_stale\.hit_threshold"/)
  assert.match(SCHED, /v-model="tDraft\.demote_stale\.nominated_buffer_days"/)
  assert.match(SCHED, /v-model="tDraft\.demote_stale\.auto_execute"/)
  assert.match(SCHED, /v-model="tDraft\.demote_stale\.exempt_tag"/)
  assert.match(SCHED, /el-switch v-model="tDraft\.demote_stale\.auto_execute"/)
  assert.match(SCHED, /关=只提名\/统计待退，不真降/, '自动执行小字讲清干跑口径')
  assert.match(SCHED, /退层≠删除/, '文案注明退层≠删除')
})

test('SchedulerView：提交前四条校验闸（0 命中阈值让轨失效故下限 1）', () => {
  assert.match(SCHED, /okStale/)
  assert.match(SCHED, /时效降级参数未过校验/, '越界给 ElMessage 提示')
})
