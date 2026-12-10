<template>
  <div>
    <div class="page-head">
      <h1 class="page-title">常驻层</h1>
      <p class="page-sub">每轮全量注入的记忆条目。</p>
    </div>

    <div v-if="error" class="banner banner--danger">{{ error }}</div>

    <div class="stat-grid">
      <StatCard label="条数" :value="stats?.count ?? '-'" unit="条" :hint="statsScopeHint" />
      <StatCard label="正文字符" :value="stats?.chars ?? '-'" unit="字符" :hint="statsScopeHint" />
      <StatCard label="全局默认注入预算" :value="stats?.budget ?? '-'" unit="字符" hint="没单独设预算的代理都用它" />
      <!-- 包一层：StatCard 的 hint 是纯字符串 prop，放不下可点的「设置」入口，
           而 StatCard.vue 不在本次改动范围内。卡撑满格高，入口贴在卡下沿。 -->
      <div class="budget-cell">
        <StatCard
          :label="budgetCard.label"
          :value="budgetCard.value"
          :percent="budgetCard.percent"
          :tone="budgetCard.tone"
          :hint="budgetCard.hint"
        />
        <button class="soft-btn" @click="openBudget">设置全局默认注入预算…</button>
      </div>
    </div>

    <!-- 本视图口径的预算占用：没筛（或筛了多个）代理 ⇒ 分列摘要；
         正好筛中一个代理 ⇒ 那一个的占用条单独放大（复用 StatCard 那根条）。 -->
    <div v-if="!oneAgentRow" class="panel pad agent-split">
      <div class="filter-title">按代理分列（本视图口径）</div>
      <p class="filter-desc">
        每行一个代理：条数 · 字符 / 它自己生效的预算（没单设就用全局
        {{ stats?.budget ?? '-' }} 字符）。选中代理后这里只留选中的那些。
      </p>
      <div v-for="row in shownAgentRows" :key="row.agent_id" class="agent-line">
        <span class="agent-name" :title="row.agent_id">{{ row.label }}</span>
        <span class="num agent-num">{{ row.count }} 条 · {{ row.chars }}/{{ row.budget }} 字符</span>
        <span class="stat-bar"><i :style="{ width: barWidth(row.percent) + '%' }" :class="row.tone"></i></span>
        <span class="num agent-num">{{ row.percent }}%</span>
      </div>
      <p v-if="!shownAgentRows.length" class="src">没有可分列的代理数据</p>
    </div>

    <div class="filter-panel">
      <!-- 时效降级轨口径行：窗口天数取返回体（不写死 90）；接口拿不到时整行不渲染 -->
      <p v-if="staleOn" class="filter-desc">
        命中 = 近 {{ stale.window_days }} 天检索命中次数，由分级班车时效轨统计；到期后只摘 core
        标退回普通检索层（可回流再晋升），不删除。
      </p>
      <div class="filter-title">常驻记忆</div>
      <p class="filter-desc">
        卡片给 3 行摘要，悬停看完整正文；点 key 旁的图标复制，「查看全文 ↗」进抽屉看全文与编辑。
        卡片上的代理 chip 是这条常驻记忆的归属代理（没有归属的显示「无归属」）。
      </p>
      <div class="filter-ctl">
        <el-input
          v-model="q"
          class="grow"
          placeholder="搜索常驻正文或标签（清空回全量）"
          clearable
          @keyup.enter="search"
          @clear="onClear"
        >
          <template #prefix>
            <span class="search-ico">
              <svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor"
                stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="7" cy="7" r="4.3" />
                <path d="m10.3 10.3 3.4 3.4" />
              </svg>
            </span>
          </template>
        </el-input>
        <el-select
          v-model="agents"
          class="sel sel--agents"
          multiple
          collapse-tags
          :max-collapse-tags="1"
          collapse-tags-tooltip
          popper-class="agents-popper"
          placeholder="按代理筛选（不选＝全部）"
          clearable
          title="只看选中代理名下的记忆（可多选）"
          @change="search"
        >
          <el-option
            v-for="a in agentOptions"
            :key="a.id"
            :label="a.name ? `${a.id}（${a.name}）` : a.id"
            :value="a.id"
          />
        </el-select>
        <el-button type="primary" :loading="loading" @click="search">查询</el-button>
      </div>
      <div class="filter-result">
        <span>共 {{ count }} 条匹配 · 每页 {{ pageSize }}</span>
        <div class="acts">
          <button class="soft-btn" :disabled="!dirty" @click="clearAll">清除筛选</button>
          <button class="ghost-btn" :disabled="loading" @click="load">刷新</button>
          <button class="ghost-btn" :disabled="loading" @click="doExport('jsonl')">导出 JSONL</button>
          <button class="ghost-btn" :disabled="loading" @click="doExport('csv')">导出 CSV</button>
          <el-button @click="openImport">导入</el-button>
        </div>
      </div>
    </div>

    <!-- 勾选批量：与记忆条目页同一组件、同一口径（选中集合跨页保留） -->
    <SelectionBar
      :count="selCount"
      :page-count="items.length"
      :page-selected="pageSelected"
      @select-all="selectAll"
      @clear="clearSel"
    >
      <el-button :disabled="!selCount || busyBulk" @click="askBulk('demote')">降常驻</el-button>
      <el-button
        :disabled="!selCount"
        :loading="busyBulkExport"
        title="未勾选时：用上方「导出 JSONL/CSV」导全部常驻条目"
        @click="doExportSelected"
      >导出选中</el-button>
      <el-button :disabled="!selCount || busyBulk" @click="askBulk('archive')">归档</el-button>
      <el-button
        type="danger"
        plain
        :disabled="!selCount || busyBulk"
        @click="askBulk('delete')"
      >删除</el-button>
    </SelectionBar>

    <div v-if="loading && !items.length" class="panel pad">
      <el-skeleton :rows="5" animated />
    </div>

    <div v-else-if="!items.length" class="panel">
      <div class="empty">
        <svg viewBox="0 0 24 24" width="30" height="30" fill="none" stroke="currentColor" stroke-width="1.2">
          <path d="M12 3.5 3.5 7.5 12 11.5l8.5-4-8.5-4Z" stroke-linejoin="round" />
          <path d="M4.6 12 12 15.6 19.4 12M4.6 16.5 12 20l7.4-3.5" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
        <p v-if="dirty"><b>没匹配到常驻记忆</b>换个更短的核心词试试，或点「清除筛选」回全量常驻层。</p>
        <p v-else><b>常驻层还是空的</b>到「记忆条目」把要每轮注入的记忆点「升常驻」，它们就会出现在这里。</p>
      </div>
    </div>

    <div v-else class="card-grid">
      <ItemCard v-for="row in items" :key="row.key" chip-tone="accent" @lead="open(row)">
        <template #tag>core</template>
        <template #time>{{ toLocal(row.updated_at) }}</template>

        <div class="pick-row">
          <span class="cell-key">
            <span class="k" :title="row.key">{{ row.key }}</span>
            <button class="copy-btn" title="复制 key" @click.stop="doCopy(row.key)">
              <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor"
                stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
                <rect x="5.4" y="5.4" width="8" height="8" rx="1.6" />
                <path d="M10.6 5.4V4A1.4 1.4 0 0 0 9.2 2.6H4A1.4 1.4 0 0 0 2.6 4v5.2A1.4 1.4 0 0 0 4 10.6h1.4" />
              </svg>
            </button>
          </span>
          <!-- 勾选框挪到行尾：占最左会把整条 key 右推 ~28px，卡内左基准线与正文/chip/按钮不齐 -->
          <el-checkbox
            class="pick"
            :model-value="isOn(row.key)"
            title="勾选这条（可跨页累积）"
            @change="toggle(row.key)"
            @click.stop
          />
        </div>
        <p class="card-body" :title="row.content">{{ row.content }}</p>

        <template #tags>
          <!-- 归属代理 chip：一眼看出这条常驻记忆是谁的（无归属走灰色 chip） -->
          <span class="tag" :class="ownerOf(row.tags) ? 'tag--owner' : ''" :title="ownerTitle(row)">
            {{ ownerText(row) }}
          </span>
          <span v-for="t in splitTags(row.tags)" :key="t" class="tag">{{ t }}</span>
          <!-- 时效降级轨 chip（接口拿不到 ⇒ staleOn=false 整组隐藏，不编数字）：
               命中数灰 chip；提名中橙 chip（剩多少天由后端算好给 days_left）；
               到期红 chip —— **只有 eligible=true 才写「可降」**：到期只说明等人审
               的时间够了，窗口内又热回来（或未挂满窗口）时后端会给 eligible=false，
               那时写「可降」就是骗人。 -->
          <template v-if="staleOn">
            <span class="tag" :title="`近 ${stale.window_days} 天检索命中 ${staleMap[row.key]?.hits ?? 0} 次`">
              近 {{ stale.window_days }} 天 {{ staleMap[row.key]?.hits ?? 0 }} 次
            </span>
            <span v-if="staleMap[row.key]?.state === 'nominated'" class="tag tag--warn">
              提名中·剩 {{ staleMap[row.key].days_left ?? 0 }} 天
            </span>
            <span v-else-if="staleMap[row.key]?.state === 'demoted' && staleMap[row.key]?.eligible"
                  class="tag tag--danger">
              已到期可降
            </span>
            <span v-else-if="staleMap[row.key]?.state === 'demoted'" class="tag">
              到期但已回暖·留常驻
            </span>
          </template>
        </template>

        <template #lead>查看全文 ↗</template>
        <template #actions>
          <!-- 钉住=时效降级轨豁免（core:permanent）：已钉态不是危险操作，不加 danger -->
          <button v-if="isPinned(row)" class="act-btn" @click="pinToggle(row)">已钉 📌</button>
          <button v-else class="act-btn" @click="pinToggle(row)">钉住</button>
          <button class="act-btn act-btn--danger" @click="demote(row)">降常驻</button>
          <button class="act-btn act-btn--danger" @click="askDelete(row)">删除</button>
        </template>
      </ItemCard>
    </div>

    <PagerBar
      :total="count"
      :page="page"
      :page-size="pageSize"
      @update:page="onPage"
      @update:page-size="onSize"
    />

    <DetailDrawer
      v-model="drawer"
      :detail="detail"
      :allow-archive="false"
      @saved="load"
    />

    <!-- 设置注入预算：数字 + 手输当前生效值 confirm（改的是全局阈值，回退影响每轮注入） -->
    <el-dialog
      v-model="budgeting"
      title="设置全局默认注入预算"
      width="460px"
      align-center
      :close-on-click-modal="false"
      :close-on-press-escape="!busyBudget"
      :show-close="!busyBudget"
      append-to-body
    >
      <el-form label-position="top">
        <el-form-item label="全局默认注入预算（字符，可设 1000 ~ 500000）">
          <el-input v-model="draftBudget" type="number" :min="1000" :max="500000" step="1000" />
        </el-form-item>
        <el-form-item :label="`手输当前生效值 ${stats?.budget ?? '-'} 以确认`">
          <el-input v-model="draftConfirm" placeholder="见上方「注入预算」卡片" />
        </el-form-item>
      </el-form>
      <p class="tip">改完立刻生效。单个代理可在「代理登记」页覆盖。</p>
      <template #footer>
        <el-button :disabled="busyBudget" @click="budgeting = false">取消</el-button>
        <el-button type="primary" :loading="busyBudget" :disabled="!canSaveBudget" @click="saveBudget">
          保存
        </el-button>
      </template>
    </el-dialog>

    <!-- 常驻层导入：先解析 → 预演（零写入）回显计数 → 手输 N 才实跑；默认「导入即升常驻」 -->
    <el-dialog
      v-model="importing"
      title="导入常驻记忆（JSONL）"
      width="560px"
      align-center
      :close-on-click-modal="false"
      :close-on-press-escape="!busyPlan && !busyRun"
      :show-close="!busyPlan && !busyRun"
      append-to-body
    >
      <el-form label-position="top">
        <el-form-item>
          <span class="fld">
            每行一条 {content, tags?}
            <a class="tpl-link" href="#" @click.prevent="getTemplate">下载模板</a>
          </span>
          <el-input
            v-model="importText"
            type="textarea"
            :rows="7"
            placeholder='{"content": "这条常驻记忆是什么", "tags": "ops"}'
          />
        </el-form-item>
        <el-form-item>
          <!-- 改 promote 就要作废已有预演：would_promote 是按 promote 值算出来的，
               拿着上一次的数去实跑，弹框里「其中 N 条会升常驻」会与实际不符 -->
          <el-checkbox v-model="importPromote" @change="importPlan = null">
            导入即升常驻（每条落库后打 core 标签 —— 与在记忆条目页逐条点「升常驻」同一效果）
          </el-checkbox>
        </el-form-item>
      </el-form>
      <p v-if="importParse.broken" class="banner banner--danger">
        有 {{ importParse.broken }} 行不是合法的 {"content": ...}，未计入下方条目 —— 不静默丢行，请修正后重试。
      </p>
      <p v-else-if="importParse.items.length" class="tip">
        已解析 {{ importParse.items.length }} 条，点「预演」后端会按内容去重、剥治理标签，并回显将新增多少条。
      </p>
      <p v-if="importPlan" class="tip">
        预演结果：将新增 {{ importPlan.would_add }} 条
        <template v-if="importPromote">（含升常驻 {{ importPlan.would_promote ?? 0 }} 条）</template>
        · 跳过重复 {{ importPlan.skipped_duplicate }} 条 · 拒收治理标签 {{ importPlan.rejected_reserved }} 条
        · 空正文 {{ importPlan.rejected_empty }} 条（共 {{ importPlan.total }} 条）。
      </p>
      <template #footer>
        <el-button :disabled="busyPlan || busyRun" @click="importing = false">取消</el-button>
        <el-button :loading="busyPlan" :disabled="busyRun || !importParse.items.length" @click="planImport">
          预演（不写入）
        </el-button>
        <el-button
          type="primary"
          :loading="busyRun"
          :disabled="busyPlan || !importPlan || !importPlan.would_add"
          @click="importRunAsk = true"
        >
          实跑导入
        </el-button>
      </template>
    </el-dialog>

    <!-- 单条真删：与记忆条目页同一口径（手输 key 末 8 位 + 删前备份到审计目录） -->
    <ConfirmDialog
      v-model="deleting"
      title="彻底删除这条常驻记忆？"
      :consequences="deleteConsequences"
      :expect="deleteExpect"
      confirm-text="确认删除"
      :busy="busyDelete"
      @confirm="doDelete"
    />

    <!-- 勾选批量：expect = 选中条数，后果列出前 10 个 key -->
    <ConfirmDialog
      v-model="bulkAsk"
      :title="bulkTitle"
      :consequences="bulkConsequences"
      :expect="bulkExpect"
      :confirm-text="bulkConfirmText"
      :tone="bulkAction === 'demote' ? 'primary' : 'danger'"
      :busy="busyBulk"
      @confirm="doBulk"
    />

    <!-- 实跑确认：expect = 预演给出的「将新增 N 条」，与记忆条目页同一口径 -->
    <ConfirmDialog
      v-model="importRunAsk"
      title="按预演结果实跑导入？"
      :consequences="importConsequences"
      :expect="importExpect"
      confirm-text="确认导入"
      :busy="busyRun"
      tone="primary"
      @confirm="doImportRun"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import DetailDrawer from '../components/DetailDrawer.vue'
import ItemCard from '../components/ItemCard.vue'
import PagerBar from '../components/PagerBar.vue'
import SelectionBar from '../components/SelectionBar.vue'
import StatCard from '../components/StatCard.vue'
import { api } from '../api'
import { agentUsageRows, filterByOwners, loadAgentOptions, ownerLabel, ownerOf } from '../utils/agents'
import { copyText } from '../utils/clipboard'
import { showConfirm, showError, showToast } from '../utils/dialog'
import { downloadFile, downloadTemplate, exportKeys } from '../utils/export'
import { toLocal } from '../utils/format'
import { isStale } from '../utils/kb'

const q = ref('')
const items = ref([])
const stats = ref(null)
const count = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const error = ref('')
const drawer = ref(false)
const detail = ref(null)

// ---- 代理筛选（多选下拉）：选项来自 /api/v1/agents（注册表）----
/** 选中的 agent_id 列表（空 = 全部 = 现状不变）。 */
const agents = ref([])
const agentOptions = ref([])
/** agent_id → 显示名（注册表备注名）；拿不到显示名就显示裸 id。 */
const agentNames = computed(() => Object.fromEntries(agentOptions.value.map((a) => [a.id, a.name])))

// ---- 单条真删（与记忆条目页同一口径：手输 key 末 8 位，删前备份由后端做）----
const deleting = ref(false)
const deleteRow = ref(null)
const busyDelete = ref(false)
const deleteExpect = computed(() => (deleteRow.value ? deleteRow.value.key.slice(-8) : ''))
const deleteConsequences = computed(() =>
  deleteRow.value
    ? [
        `真删 ${deleteRow.value.key}：从存储层物理移除，检索与常驻层立刻不再返回它，不可恢复。`,
        '删前会自动备份到服务器审计目录（唯一的回退路径）；请照抄上面的 key 末 8 位确认。',
        '写操作会落审计日志。',
      ]
    : [],
)

function askDelete(row) {
  deleteRow.value = row
  deleting.value = true
}

async function doDelete(typed) {
  const row = deleteRow.value
  if (!row) return
  busyDelete.value = true
  try {
    await api.deleteFragment(row.key, typed)
    deleting.value = false
    showToast(`已删除：${row.key}`)
    load()
  } catch (e) {
    showError(`删除失败：${e.message}`)
  } finally {
    busyDelete.value = false
  }
}

// ---- 设置注入预算 ----
const budgeting = ref(false)
const busyBudget = ref(false)
const draftBudget = ref('')
const draftConfirm = ref('')
/** 与后端同一区间（1000~500000）；confirm 必须逐字等于当前生效值 */
const canSaveBudget = computed(() => {
  const n = Number(draftBudget.value)
  return Number.isInteger(n) && n >= 1000 && n <= 500000
    && String(draftConfirm.value).trim() === String(stats.value?.budget ?? '')
})

// ---- 常驻层导入 ----
const importing = ref(false)
const importText = ref('')
const importParse = reactive({ items: [], broken: 0 })
const importPlan = ref(null)
const busyPlan = ref(false)
const busyRun = ref(false)
const importPromote = ref(true)     // 常驻层页的导入，默认就是「导入即升常驻」
const importRunAsk = ref(false)
const importExpect = computed(() => (importPlan.value ? String(importPlan.value.would_add) : ''))
const importConsequences = computed(() =>
  importPlan.value
    ? [
        `将写入 ${importPlan.value.would_add} 条新常驻记忆（重复 ${importPlan.value.skipped_duplicate} 条会跳过，不覆盖旧条目）。`,
        importPromote.value
          ? `其中 ${importPlan.value.would_promote ?? 0} 条会同时打上 core 标签，之后每轮都注入。`
          : '未勾「导入即升常驻」：这些条目只进检索层，不会被注入。',
        `请照抄「${importExpect.value}」确认 —— 这个数就是预演出来的将新增条数，写进去一条都不会多。`,
      ]
    : [],
)

// ---- 勾选批量（跨页保留：Set 存 key，翻页不清，只有「清空选择」才清）----
const sel = ref(new Set())
const selKeys = computed(() => [...sel.value])
const selCount = computed(() => sel.value.size)
const pageSelected = computed(() => items.value.filter((r) => sel.value.has(r.key)).length)

function isOn(key) {
  return sel.value.has(key)
}

/** 这条是否已钉（tags 逗号边界含豁免标 core:permanent —— 与后端 _tag_list 同口径） */
function isPinned(row) {
  return splitTags(row.tags).includes('core:permanent')
}

/** 钉住/取消钉住：已钉 ⇒ ConfirmDialog 二次确认后摘；未钉 ⇒ 点了直接钉（非危险操作）。
 *  成功用响应 tags 就地回填该行，不整页 reload。 */
async function pinToggle(row) {
  if (isPinned(row)) {
    const ok = await showConfirm(
      `确认取消钉住 ${row.key}？之后它会重新参与时效降级轨的提名（窗口内长期 0 命中会被提名降常驻）。`,
      '取消钉住',
    )
    if (!ok) return
  }
  try {
    const r = await api.corePin(row.key, !isPinned(row))
    row.tags = r.tags
    showToast(isPinned(row) ? `已钉住：${row.key}` : `已取消钉住：${row.key}`)
  } catch (e) {
    showError(`钉住操作失败：${e.message}`)
  }
}
function toggle(key) {
  const next = new Set(sel.value)
  next.has(key) ? next.delete(key) : next.add(key)
  sel.value = next
}
function selectAll(on) {
  const next = new Set(sel.value)
  items.value.forEach((r) => (on ? next.add(r.key) : next.delete(r.key)))
  sel.value = next
}
function clearSel() {
  sel.value = new Set()
}

const BULK_TITLES = {
  demote: '把选中的常驻记忆移出常驻层？',
  archive: '归档选中的常驻记忆？',
  delete: '彻底删除选中的常驻记忆？',
}
const BULK_CONFIRM_TEXT = { demote: '降常驻', archive: '归档', delete: '确认删除' }
const bulkAction = ref('')
const bulkAsk = ref(false)
const busyBulk = ref(false)
const busyBulkExport = ref(false)
const bulkExpect = computed(() => String(selKeys.value.length))
const bulkTitle = computed(() => BULK_TITLES[bulkAction.value] || '批量操作')
const bulkConfirmText = computed(() => BULK_CONFIRM_TEXT[bulkAction.value] || '确认执行')

/** 后果文案：只列前 10 个 key，多的折成一句 */
function _previewKeys() {
  const ks = selKeys.value
  return ks.slice(0, 10).join('、') + (ks.length > 10 ? `（共 ${ks.length} 条，其余略）` : '')
}

const bulkConsequences = computed(() => {
  const n = selCount.value
  if (!n) return []
  const base = [`本次操作 ${n} 条：${_previewKeys()}`,
    `请照抄「${n}」确认 —— 这个数就是当前勾选条数，写进去一条都不会多。`]
  if (bulkAction.value === 'demote') {
    base.push('降常驻后每轮 system_prompt 不再注入这些条目（条目本身仍在检索层，可回滚）。')
  } else if (bulkAction.value === 'archive') {
    base.push('置为失效：不再被召回，不物理删除，备份留在审计目录，可回溯。')
  } else {
    base.push('物理删除，不可恢复；删前逐条全文已备份到服务器审计目录（唯一的回退路径）。')
    base.push('单条失败（不存在 / 备份写不进）只跳过那一条，其余照常执行 —— 结果会报「成功 X · 失败 Y」。')
  }
  base.push('写操作会落审计日志（批次汇总一条 + 每条改前备份）。')
  return base
})

function askBulk(action) {
  if (!selCount.value) return
  bulkAction.value = action
  bulkAsk.value = true
}

/**
 * 批量实跑：`POST /api/v1/ops/bulk`（api.bulkOps 纯透传）。成功的清出勾选、
 * 失败的**留在勾选里**（下一步逐条单点处理）。
 */
async function doBulk(typed) {
  const action = bulkAction.value
  const keys = selKeys.value
  busyBulk.value = true
  try {
    const r = await api.bulkOps({ action, keys, confirm: typed })
    bulkAsk.value = false
    const bad = new Set((r.failed || []).map((f) => f.key))
    sel.value = new Set([...sel.value].filter((k) => bad.has(k)))
    if (r.failed?.length) {
      const why = r.failed.slice(0, 3).map((f) => `${f.key}(${f.reason})`).join('、')
      showError(`成功 ${r.succeeded} · 失败 ${r.failed.length}：${why}${r.failed.length > 3 ? '…' : ''}`)
    } else {
      showToast(`批量${BULK_CONFIRM_TEXT[action]}完成：成功 ${r.succeeded} 条`)
    }
    load()
  } catch (e) {
    showError(`批量操作失败：${e.message}`)
  } finally {
    busyBulk.value = false
  }
}

/** 勾选导出：只导选中的那几条（未勾选时用上方「导出 JSONL/CSV」导全部常驻） */
async function doExportSelected() {
  if (!selKeys.value.length) return
  busyBulkExport.value = true
  try {
    const name = await exportKeys(selKeys.value, 'jsonl')
    showToast(`已导出选中 ${selKeys.value.length} 条：${name}`)
  } catch (e) {
    showError(`导出选中失败：${e.message}`)
  } finally {
    busyBulkExport.value = false
  }
}

/** 有搜索词在生效吗：空态分支与「清除筛选」按钮都看它 */
const dirty = computed(() => !!(q.value || '').trim() || agents.value.length > 0)

/** 占用越高越红：80% 起转蓝（与主色同一套），过 100% 红 —— 超预算注入会截断。 */
const budgetTone = computed(() => {
  const p = stats.value?.percent
  if (p === undefined || p === null) return ''
  if (p >= 100) return 'danger'
  if (p >= 80) return 'accent'
  return 'ok'
})

/* ---------------------------------------------------------------- 代理维度
 * 多代理时代：**每个代理的常驻层预算是自己的**（core_budget_chars ?? 全局），
 * 顶部那根条要按「本视图口径」说话 ——
 *   * 没筛代理（或筛了多个）⇒ 下方分列摘要（每个代理一行）；
 *   * 正好筛中一个代理      ⇒ 那个代理的占用条单独放大成一张卡。 */
const perAgent = ref({})           // GET /api/v1/stats/core-per-agent

// ---- 常驻层时效降级轨（只读面板，S10b）----
// `GET /api/v1/core/stale` 一次全量：{window_days, hit_threshold, nominated_buffer_days,
// auto_execute, items:[{key,hits,nominated_at,days_left,state}]}。
// key → {hits,state,nominated_at,days_left} 的 map 供卡片 chip 取数。
const stale = ref(null)
const staleMap = computed(() => {
  const out = {}
  for (const it of stale.value?.items || []) out[it.key] = it
  return out
})
/** 接口拿不到（报错/空体）⇒ 整块降级隐藏：口径行与 chip 组都不渲染，页面其余照常。 */
const staleOn = computed(() => !!stale.value && Array.isArray(stale.value.items))

/** 与列表并行拉一次；失败只静默关掉这块，绝不把常驻页整体拖成报错。
 * （函数名刻意不带 load 前缀：agent-filter-ui 的静态断言从主加载函数头起
 *   截取 900 字符找 agents 透传，别让它截到这段。） */
async function pullStale() {
  try {
    stale.value = await api.coreStale()
  } catch {
    stale.value = null
  }
}
/** 全部分列行（标签用注册表备注名）。 */
const coreAgentRows = computed(() => agentUsageRows(perAgent.value, agentNames.value))
/** 正好选中一个代理时的那一行（没有 ⇒ null）。 */
const oneAgentRow = computed(() =>
    agents.value.length === 1
      ? coreAgentRows.value.find((r) => r.agent_id === agents.value[0]) || null
      : null,
)
/** 分列摘要要显示哪些行：没筛 ⇒ 全部；筛了 ⇒ 只留选中的。 */
const shownAgentRows = computed(() =>
    agents.value.length
      ? coreAgentRows.value.filter((r) => agents.value.includes(r.agent_id))
      : coreAgentRows.value,
)
/** 顶部那张预算卡：选中单个代理 ⇒ 那个代理的占用；否则 ⇒ 全量占用。 */
const budgetCard = computed(() => {
  const one = oneAgentRow.value
  if (one) {
    return {
      label: `${one.label} 的预算占用`,
      value: `${one.percent}%`,
      percent: one.percent,
      tone: one.tone,
      hint: `${one.count} 条 · ${one.chars}/${one.budget} 字符（该代理自己的预算）`,
    }
  }
  const s = stats.value
  return {
    label: '预算占用',
    value: s ? `${s.percent}%` : '-',
    percent: s ? s.percent : null,
    tone: budgetTone.value,
    hint: s
      ? (s.percent >= 100 ? '已超预算，注入时会截断' : `全量常驻 ${s.chars}/${s.budget} 字符`)
      : '',
  }
})

/**
 * 「条数 / 正文字符」两张卡的口径提示：筛了代理时它们**仍是全库数**
 * （后端 `/core/stats` 恒为全量 —— 拿搜索结果当预算会把「以为没超预算」写进脑子）。
 * 说清楚，别让人把两个数当成筛选后的。
 */
const statsScopeHint = computed(() =>
    agents.value.length ? '全库口径（不随代理筛选变）' : '',
)

/** 进度条永远画 0~100：超预算的那部分由 tone=danger 表达，不让条溢出。 */
function barWidth(percent) {
  return Math.min(100, Math.max(0, Number(percent) || 0))
}

/** tags 是逗号分隔的一串，拆成一个个 chip 展示 */
function splitTags(s) {
  return (s || '')
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean)
}

// 请求序号：连续改词时旧响应只丢弃，不覆盖新结果（照抄 KbView 的收口口径）
let reqSeq = 0

async function load() {
  const seq = ++reqSeq
  loading.value = true
  error.value = ''
  try {
    const [list, st] = await Promise.all([
      // q 只透传，匹配语义在服务端（正文+标签子串，大小写不敏感）
      api.coreList({
        q: (q.value || '').trim() || undefined,
        // 代理筛选**服务端过滤**（这条列表是服务端分页的，前端只切当前页就是漏筛）
        agents: agents.value.length ? agents.value.join(',') : undefined,
        page: page.value,
        page_size: pageSize.value,
      }),
      api.coreStats(),
    ])
    if (isStale(seq, reqSeq)) return
    // 后端已按 agents 过滤过；这里再过同一把尺子（屏上不许出现别的代理的记忆）
    items.value = filterByOwners(list.items, agents.value)
    count.value = list.count
    stats.value = st
    // 按代理分列（各自生效的预算）：**独立取数** —— 它挂了只掉分列摘要，
    // 不许把常驻层列表一起拖成报错（那一页的主功能是列表）。
    try {
      perAgent.value = (await api.corePerAgent()) || {}
    } catch {
      perAgent.value = {}
    }
  } catch (e) {
    if (isStale(seq, reqSeq)) return
    error.value = `读取常驻层失败：${e.message}`
    ElMessage.error(error.value)
  } finally {
    if (!isStale(seq, reqSeq)) loading.value = false
  }
}

function search() {
  page.value = 1
  load()
}
/** 输入框里的 ✕：只清关键词（代理筛选不动）。 */
function onClear() {
  q.value = ''
  search()
}
/** 「清除筛选」：关键词与代理一起清 ⇒ 回全量常驻层（不是空态）。 */
function clearAll() {
  q.value = ''
  agents.value = []
  search()
}

/** 代理下拉的选项（来自 /api/v1/agents；只取 id 与显示名）。 */
async function loadAgents() {
  try {
    agentOptions.value = await loadAgentOptions(api.listAgents)
  } catch (e) {
    // 下拉空着也能用（不筛代理照样看全部）—— 不在这里报错打断页面
    agentOptions.value = []
  }
}

/** 卡片上那个归属 chip 的文字：显示名（拿不到就裸 id）· 没有归属就「无归属」。 */
function ownerText(row) {
  return ownerLabel(row?.tags, agentNames.value)
}

/** 归属 chip 的悬浮说明：有归属给 id，没有归属就说清「没有归属」。 */
function ownerTitle(row) {
  const id = ownerOf(row?.tags)
  return id ? `归属代理：${id}` : '这条记忆没有归属代理'
}

function onPage(p) {
  page.value = p
  load()
}
function onSize(s) {
  pageSize.value = s
  page.value = 1
  load()
}

async function doCopy(key) {
  const ok = await copyText(key)
  ok ? showToast(`已复制 key：${key}`) : showError('复制失败，请手动选中复制')
}

/** 打开全文抽屉：详情按 key 单查，与记忆条目页同一个接口。 */
async function open(row) {
  try {
    detail.value = await api.fragment(row.key)
    drawer.value = true
  } catch (e) {
    showError(`读取详情失败：${e.message}`)
  }
}

/** 降常驻：去掉 core 标签（不再每轮注入）。二次确认 + 成功后刷新 + toast。 */
async function demote(row) {
  const ok = await showConfirm(
    `确认把 ${row.key} 移出常驻层？之后每轮不再注入这条记忆（写前会自动备份，可回滚）。`,
    '降常驻',
  )
  if (!ok) return
  try {
    const r = await api.demote(row.key)
    showToast(`已降常驻：${row.key}（tags=${r.tags || '空'}）`)
    load()
  } catch (e) {
    showError(`降常驻失败：${e.message}`)
  }
}

// ---- 设置注入预算 ----
/** 打开时把当前生效值预填进输入框，confirm 留空手输（防手滑：改全局阈值） */
function openBudget() {
  draftBudget.value = stats.value?.budget ?? 60000
  draftConfirm.value = ''
  budgeting.value = true
}

async function saveBudget() {
  if (!canSaveBudget.value) return
  busyBudget.value = true
  try {
    const r = await api.setCoreBudget(Number(draftBudget.value), draftConfirm.value.trim())
    budgeting.value = false
    showToast(`已设置注入预算：${r.budget} 字符（写入 ${r.path}）`)
    load()
  } catch (e) {
    showError(`设置预算失败：${e.message}`)
  } finally {
    busyBudget.value = false
  }
}

// ---- 导出 ----
/**
 * 常驻层导出：固定 `?tag=core`（**不带 q**）—— 导出的必须是「升常驻的那批」本身，
 * 不受页面上那个搜索词影响；搜索词只管屏幕上这页列表。
 */
async function doExport(fmt) {
  try {
    const name = await downloadFile(`/api/v1/export?tag=core&format=${fmt}`, `keepsake-core.${fmt}`)
    showToast(`导出已开始下载：${name}`)
  } catch (e) {
    showError(`导出失败：${e.message}`)
  }
}

// ---- 导入 ----
/** JSONL 逐行解析成 items；坏行**计数返回**，绝不静默丢（与记忆条目页同一口径） */
function parseJsonl(text) {
  const items = []
  let broken = 0
  for (const line of (text || '').split('\n')) {
    const s = line.trim()
    if (!s) continue
    try {
      const o = JSON.parse(s)
      if (o && typeof o.content === 'string') items.push({ content: o.content, tags: o.tags || '' })
      else broken += 1
    } catch {
      broken += 1
    }
  }
  return { items, broken }
}

function openImport() {
  importText.value = ''
  importParse.items = []
  importParse.broken = 0
  importPlan.value = null
  importing.value = true
}

/** 模板下载走 fetch+blob（端点要 Authorization 头，裸 href 会把 token 丢给浏览器历史） */
async function getTemplate() {
  try {
    await downloadTemplate('core')
    showToast('已下载导入模板（keepsake-import-template-core.jsonl）')
  } catch (e) {
    showError(`下载模板失败：${e.message}`)
  }
}

function currentItems() {
  const p = parseJsonl(importText.value)
  importParse.items = p.items
  importParse.broken = p.broken
  return p.items
}

/** 预演：后端零写入，回显「将新增 / 其中升常驻 / 跳过重复 / 拒收」 */
async function planImport() {
  busyPlan.value = true
  try {
    importPlan.value = await api.importFragments({
      items: currentItems(),
      dry_run: true,
      promote: importPromote.value,
    })
  } catch (e) {
    showError(`导入预演失败：${e.message}`)
  } finally {
    busyPlan.value = false
  }
}

async function doImportRun(typed) {
  busyRun.value = true
  try {
    const r = await api.importFragments({
      items: importParse.items,
      dry_run: false,
      confirm: typed,
      promote: importPromote.value,
    })
    importRunAsk.value = false
    importing.value = false
    showToast(
      `导入完成：新增 ${r.would_add} 条 · 升常驻 ${r.promoted} 条 · 跳过重复 ${r.skipped_duplicate} 条`,
    )
    load()
  } catch (e) {
    showError(`导入失败：${e.message}`)
  } finally {
    busyRun.value = false
  }
}

onMounted(() => {
  load()
  loadAgents()
  pullStale()
})
</script>

<style scoped>
.pad {
  padding: 20px;
}
/* 勾选框与 key 同一行（与 FragmentsView 同一份配方：scoped 跨组件不生效，只能各写一份） */
.pick-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.pick-row .cell-key {
  flex: 1;
  min-width: 0;
}
/* 行尾勾选框：不参与伸缩、不吃 element-plus 自带的 30px 右外边距，
   贴着 key 行右缘即可（key 过长时由上面的 min-width:0 省略号让位） */
.pick {
  flex: none;
  margin: 0;
}
/* 预算格：卡 + 「设置」入口同一列（StatCard 的 hint 是纯字符串，放不下按钮） */
.budget-cell {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.budget-cell :deep(.stat) {
  flex: 1;
}
/* 按代理分列摘要：一行一个代理（名字 · 条数/字符 · 占用条 · 百分比）。
   占用条复用全局 .stat-bar（token 里的那根条），零新色。 */
.agent-split {
  margin-bottom: 20px;
}
.agent-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 0;
}
.agent-line + .agent-line {
  border-top: 1px solid var(--border-2);
}
.agent-name {
  font-weight: 600;
  color: var(--text);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.agent-num {
  color: var(--text-dim);
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}
.agent-line .stat-bar {
  flex: 1 1 120px;
  min-width: 80px;
  max-width: 320px;
}
/* 时效降级轨 chip 变体：沿用全局 .tag 描边 chip，只换底/字色
   （提名中=warn 橙、到期=danger 红，与待办临期 chip 同一套语义色）。 */
.tag--warn {
  background: var(--warn-soft);
  border-color: var(--warn);
  color: var(--warn);
}
.tag--danger {
  background: var(--danger-soft);
  border-color: var(--danger);
  color: var(--danger);
}
/* 字段名旁的「下载模板」：和正文标题同一行，不另起一行抢视线 */
.fld {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 6px;
}
.tpl-link {
  color: var(--accent);
  font-size: 12px;
  text-decoration: none;
}
.tpl-link:hover {
  text-decoration: underline;
}
/* 弹框里的说明行：与 FragmentsView 的 .tip 同一份配方（scoped 跨组件不生效，
   只能各写一份，数值不许自创） */
.tip {
  margin: 12px 0 0;
  color: var(--text-faint);
  font-size: 12px;
  line-height: 1.7;
}
</style>
