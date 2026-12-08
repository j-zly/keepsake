/**
 * S10c 常驻层「钉住/已钉」操作列 · 前端接线护栏（core_pin_column_s10c，纯静态扫描）：
 *   1) api/index.js 有 corePin(key, pin)，指向 /api/v1/core/{key}/pin，
 *      body 同时带 pin 与 confirm=true；
 *   2) CoreView 两态渲染：tags 含 core:permanent ⇒「已钉 📌」（无 danger），
 *      否则「钉住」，都挂在操作列「删除」按钮旁边（同款 act-btn）；
 *   3) 点击走 pinToggle：已钉先 ConfirmDialog 二次确认，成功用响应 tags 就地回填；
 *   4) 零新色值字面量（DESIGN.md 纪律，颜色全走 tokens.css）。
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

test('api 加 corePin，路径正确且 body 带 pin 与 confirm', () => {
  assert.match(API,
    /corePin: \(key, pin\) => http\.post\(`\/api\/v1\/core\/\$\{encodeURIComponent\(key\)\}\/pin`, \{ pin, confirm: true \}\)\.then\(\(r\) => r\.data\)/)
})

test('CoreView：两态渲染 —— 已钉「已钉 📌」无 danger，未钉「钉住」', () => {
  assert.match(CORE, /v-if="isPinned\(row\)" class="act-btn" @click="pinToggle\(row\)">已钉 📌</,
    '已钉态按钮：act-btn 同款、不加 danger')
  assert.match(CORE, /v-else class="act-btn" @click="pinToggle\(row\)">钉住</,
    '未钉态按钮：同一位置同一函数')
  // 两态按钮都必须在「删除」按钮之前（同一行操作区，删除按钮是既有锚）
  const acts = CORE.indexOf('<template #actions>')
  const pin = CORE.indexOf('已钉 📌')
  const del = CORE.indexOf('@click="askDelete(row)"')
  assert.ok(acts !== -1 && pin > acts && pin < del, '钉住按钮加在操作列删除按钮旁')
})

test('CoreView：isPinned 按逗号边界判豁免标，点击走 corePin', () => {
  assert.match(CORE, /function isPinned\(row\) \{[\s\S]*?splitTags\(row\.tags\)\.includes\('core:permanent'\)/,
    '判据走既有 splitTags（逗号边界），不许裸子串 row.tags.includes')
  assert.match(CORE, /api\.corePin\(row\.key, !isPinned\(row\)\)/,
    '点击真调 corePin，目标态 = 当前态取反')
  assert.match(CORE, /row\.tags = r\.tags/, '成功后用响应 tags 就地回填该行（不整页 reload）')
  assert.match(CORE, /showError\(`钉住操作失败：\$\{e\.message\}`\)/, '失败 showError')
})

test('CoreView：已钉态先二次确认再摘，未钉直接钉', () => {
  // pinToggle 里先 showConfirm 再调 corePin：取消钉是治理动作，防手滑
  const fn = CORE.match(/async function pinToggle\(row\) \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(fn, /isPinned\(row\)/)
  assert.match(fn, /showConfirm\(/, '已钉 ⇒ ConfirmDialog 二次确认')
  assert.match(fn, /确认取消钉住/, '确认文案讲清后果（重新参与时效降级轨）')
  assert.ok(fn.indexOf('showConfirm(') < fn.indexOf('corePin('), '确认通过才发请求')
})

test('零新色值：CoreView 不落硬编码色，全走 tokens.css', () => {
  const color = CORE.match(/#[0-9a-fA-F]{3,8}\b|\brgba?\(/g)
  assert.equal(color, null, `不许出现硬编码色值（首条 ${color && color[0]}），一律走 tokens.css`)
})
