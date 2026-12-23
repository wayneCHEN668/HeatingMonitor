<template>
  <div class="panel">
    <div class="panel-title">
      室温抽样
      <span class="sub">达稳态满 24 小时后抽样 → 看建议 → 应用 → 再等一天复测</span>
      <span v-if="canOperate" class="tools">
        <el-button size="small" type="primary" @click="entryOpen = true">录入抽样</el-button>
        <template v-if="simulated">
          <el-select v-model="households" size="small" style="width: 104px" aria-label="仿真抽样每单元户数">
            <el-option v-for="n in [1, 3, 8]" :key="n" :label="`每单元 ${n} 户`" :value="n" />
          </el-select>
          <el-button size="small" :loading="busy" @click="simulate">生成仿真抽样</el-button>
          <el-button v-if="canAdvance" size="small" @click="emit('advance')">快进 1 天</el-button>
        </template>
      </span>
    </div>
    <el-table :data="surveys" size="small" highlight-current-row :current-row-key="selectedId" row-key="survey_id"
      empty-text="还没有室温抽样；录入现场读数，或用“生成仿真抽样”体验完整流程" @row-click="(r: Survey) => pick(r.survey_id)">
      <el-table-column label="抽样时间" width="130">
        <template #default="{ row }">
          {{ row.created_at.slice(5, 16).replace('T', ' ') }}
          <el-tag v-if="row.source === 'simulated'" size="small" type="info">仿真</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="单元 / 户" width="90">
        <template #default="{ row }">{{ row.stats.n_units }} / {{ row.stats.n_households }}</template>
      </el-table-column>
      <el-table-column label="室外 ℃" width="72" align="right"><template #default="{ row }">{{ row.tout_c.toFixed(1) }}</template></el-table-column>
      <el-table-column label="平均室温" width="80" align="right"><template #default="{ row }">{{ fmt(row.stats.mean, 1) }}</template></el-table-column>
      <el-table-column label="单元间标准差 ℃（扣除抽样噪声）" min-width="220">
        <template #default="{ row }">
          <b class="num">{{ row.stats.between_std === 0 ? '分辨不出' : fmt(row.stats.between_std, 2) }}</b>
          <el-tag v-if="row.stats.coverage < COVERAGE" size="small" type="warning">覆盖不足</el-tag>
          <span v-if="row.stats.ci_low != null" class="muted">（95% 约 {{ fmt(row.stats.ci_low, 2) }}–{{ fmt(row.stats.ci_high, 2) }}；直接算 {{ fmt(row.stats.observed_std, 2) }}）</span>
        </template>
      </el-table-column>
      <el-table-column label="户间 σ" width="100">
        <template #default="{ row }">
          {{ fmt(row.stats.sigma_w, 2) }}<span class="muted"> {{ row.stats.sigma_w_source === 'data' ? '实测' : '默认' }}</span>
        </template>
      </el-table-column>
      <el-table-column label="最低 / 低于18℃" width="112">
        <template #default="{ row }">{{ fmt(row.stats.min_reading, 1) }} / {{ row.stats.below_comfort }} 户</template>
      </el-table-column>
      <el-table-column v-if="canOperate" label="" width="60">
        <template #default="{ row }"><el-button link type="danger" size="small" @click.stop="remove(row)">删除</el-button></template>
      </el-table-column>
    </el-table>

    <div v-if="current?.paired" class="paired">
      与上一批配对比较（同一批 {{ current.paired.n_households }} 户、{{ current.paired.n_units }} 个单元）：这些户的单元均值标准差
      <b>{{ current.paired.unit_std_before.toFixed(2) }} → {{ current.paired.unit_std_after.toFixed(2) }}℃</b>，平均室温
      {{ signed(current.paired.mean_change, 2) }}℃（标准误 {{ current.paired.se_change.toFixed(2) }}）
      <span v-if="current.paired.weather_differs" class="warn">
        · 两批室外温度相差 {{ signed(current.paired.tout_gap, 1) }}℃，变化不全是调节造成的
      </span>
    </div>
  </div>

  <div v-if="covered.length > 1" class="panel">
    <div class="panel-title">单元间室温标准差的变化 <span class="sub">只画覆盖七成以上单元的批次；竖线为近似 95% 区间，区间重叠时不要下结论</span></div>
    <EChart :option="trendOption" height="200px" not-merge />
  </div>

  <div v-if="detail" class="panel">
    <div class="panel-title">
      各单元抽样室温
      <span class="sub">圆点是单户读数，菱形是收缩后的单元估计（样本越少越靠近全站均值）</span>
    </div>
    <EChart :option="scatterOption" height="250px" not-merge />
  </div>

  <div v-if="surveys.length" class="panel">
    <div class="panel-title">
      回温偏移建议
      <el-radio-group v-model="mode" size="small" aria-label="建议依据">
        <el-radio-button value="survey">按所选批次</el-radio-button>
        <el-radio-button value="signature" :disabled="!nSignatures">按当前天气换算</el-radio-button>
      </el-radio-group>
    </div>
    <div class="apply-bar">
      <span class="muted">每次应用建议变化量的</span>
      <el-slider v-model="percent" :min="30" :max="100" :step="10" style="width: 180px" :show-tooltip="false" aria-label="应用比例" @change="loadSuggestion" />
      <b class="num">{{ percent }}%</b>
      <el-button v-if="canOperate && suggestion" type="primary" size="small" :loading="busy" :disabled="!picked.length" @click="apply">
        应用到 {{ picked.length }} 个单元
      </el-button>
    </div>
    <template v-if="suggestion">
      <el-alert v-for="w in suggestion.warnings" :key="w" type="warning" :closable="false" show-icon :title="w" class="alert" />
      <div class="muted note">
        按当前室外 {{ suggestion.tout_c }}℃、各单元供温换算，目标共同室温约 {{ suggestion.room_target_c }}℃。偏移只有相对大小起作用；最终以调节到稳态后的复测为准。
        <template v-if="Object.keys(suggestion.skipped).length">未计算：{{ Object.entries(suggestion.skipped).map(([k, v]) => `${k}（${v}）`).join('、') }}</template>
      </div>
      <el-table ref="table" :data="suggestion.units" size="small" row-key="unit_id" max-height="420" @selection-change="(rows: Row[]) => (picked = rows.map((r) => r.unit_id))">
        <el-table-column v-if="canOperate" type="selection" width="42" />
        <el-table-column label="单元" width="100"><template #default="{ row }">{{ shortName(row.unit_id) }}</template></el-table-column>
        <el-table-column label="户数" width="56" prop="n" />
        <el-table-column v-if="mode === 'survey'" label="抽样均值 → 估计 ℃" width="140">
          <template #default="{ row }"><span class="num">{{ fmt(row.room_mean_c, 1) }} → {{ fmt(row.room_est_c, 1) }}</span></template>
        </el-table-column>
        <el-table-column v-if="mode === 'survey'" label="收缩系数" width="80" align="right"><template #default="{ row }">{{ fmt(row.lam, 2) }}</template></el-table-column>
        <el-table-column label="热特征 r" width="80" align="right"><template #default="{ row }">{{ row.r.toFixed(3) }}</template></el-table-column>
        <el-table-column label="现偏移" width="72" align="right"><template #default="{ row }">{{ signed(row.current_c, 1) }}</template></el-table-column>
        <el-table-column label="建议" width="72" align="right" sortable prop="suggested_c"><template #default="{ row }">{{ signed(row.suggested_c, 1) }}</template></el-table-column>
        <el-table-column label="本次改为" width="84" align="right">
          <template #default="{ row }"><b class="num">{{ signed(row.new_c, 1) }}</b></template>
        </el-table-column>
        <el-table-column label="说明" min-width="180"><template #default="{ row }"><span class="muted">{{ row.note }}</span></template></el-table-column>
      </el-table>
    </template>
    <EmptyState v-else compact :title="suggestionError || '选择一批抽样查看建议'" />
  </div>

  <el-dialog v-model="entryOpen" title="录入室温抽样" width="560px">
    <p class="muted">
      每行一户：单元、户号、室温，用空格、逗号或制表符分隔，可直接从 Excel 粘贴。单元写作 <code>1-2</code>（1栋2单元）。
      读数会与<b>录入时刻</b>的单元供回温配对，请在抽样当时录入。不要录入姓名、电话。
    </p>
    <el-input v-model="text" type="textarea" :rows="10" placeholder="1-1  302  19.5&#10;1-1  501  20.1&#10;1-2  201  18.4" aria-label="室温读数" />
    <div class="muted parsed">已识别 {{ parsed.rows.length }} 条</div>
    <div v-for="e in parsed.errors.slice(0, 5)" :key="e" class="warn">{{ e }}</div>
    <template #footer>
      <el-button @click="entryOpen = false">取消</el-button>
      <el-button type="primary" :loading="busy" :disabled="!parsed.rows.length || !!parsed.errors.length" @click="submit">保存</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type TableInstance } from 'element-plus'
import type { EChartsOption } from 'echarts'
import { ApiError, api, getData, qs } from '@/api/http'
import EChart from '@/components/EChart.vue'
import EmptyState from '@/components/EmptyState.vue'
import { COLOR, shortName, type BalanceUnit } from './types'

interface Stats {
  n_units: number; n_households: number; mean: number; observed_std: number; between_std: number
  ci_low: number | null; ci_high: number | null; sigma_w: number; sigma_w_source: string
  min_reading: number; below_comfort: number; coverage: number
}
interface Survey {
  survey_id: string; created_at: string; source: string; tout_c: number; stats: Stats
  paired: null | {
    n_households: number; n_units: number; mean_change: number; se_change: number
    unit_std_before: number; unit_std_after: number; tout_gap: number; weather_differs: boolean
  }
}
interface Detail {
  survey_id: string; stats: Stats
  units: { unit_id: string; readings: Record<string, number>; used: boolean; est_c: number | null }[]
}
interface Row {
  unit_id: string; n: number; room_mean_c: number | null; room_est_c: number | null; lam: number | null; r: number
  current_c: number; suggested_c: number; new_c: number; note: string
}
interface Suggestion { units: Row[]; warnings: string[]; skipped: Record<string, string>; room_target_c: number; tout_c: number }

const props = defineProps<{
  sid: string; units: BalanceUnit[]; canOperate: boolean; simulated: boolean; canAdvance: boolean
  /** 过程状态变化时刷新建议（建议按当前工况换算） */
  stamp: string
}>()
const emit = defineEmits<{ (e: 'changed'): void; (e: 'advance'): void }>()

const surveys = ref<Survey[]>([])
const nSignatures = ref(0)
const selectedId = ref('')
const detail = ref<Detail>()
const suggestion = ref<Suggestion>()
const suggestionError = ref('')
const mode = ref<'survey' | 'signature'>('survey')
const percent = ref(60)
const households = ref(3)
const picked = ref<string[]>([])
const busy = ref(false)
const table = ref<TableInstance>()
const current = computed(() => surveys.value.find((s) => s.survey_id === selectedId.value))
const COVERAGE = 0.7
const covered = computed(() => surveys.value.filter((s) => s.stats.coverage >= COVERAGE))

const fmt = (v: number | null | undefined, d: number) => (v == null ? '—' : v.toFixed(d))
const signed = (v: number, d: number) => (v > 0 ? '+' : '') + v.toFixed(d)
const base = () => `/api/balance/${props.sid}`
const message = (e: unknown) => (e instanceof ApiError ? e.message : String(e))

async function guard(fn: () => Promise<void>) {
  busy.value = true
  try {
    await fn()
  } catch (e) {
    ElMessage.error(message(e))
  }
  busy.value = false
}

async function load(select?: string) {
  const d = await getData<{ surveys: Survey[]; n_signatures: number }>(`${base()}/room`)
  surveys.value = d.surveys
  nSignatures.value = d.n_signatures
  if (!nSignatures.value) mode.value = 'survey'
  const id = select ?? (d.surveys.some((s) => s.survey_id === selectedId.value) ? selectedId.value : d.surveys[0]?.survey_id ?? '')
  await pick(id)
}
async function pick(id: string) {
  selectedId.value = id
  detail.value = id ? await getData<Detail>(`${base()}/room/${id}`) : undefined
  await loadSuggestion()
}
let seq = 0
async function loadSuggestion() {
  const my = ++seq
  suggestionError.value = ''
  if (!selectedId.value) {
    suggestion.value = undefined
    return
  }
  try {
    const q = qs({ survey_id: mode.value === 'survey' ? selectedId.value : '', fraction: percent.value / 100 })
    const s = await getData<Suggestion>(`${base()}/room-suggestion${q}`)
    if (my !== seq) return
    suggestion.value = s
    await nextTick()
    for (const row of s.units) table.value?.toggleRowSelection(row, row.new_c !== row.current_c)
  } catch (e) {
    if (my !== seq) return
    suggestion.value = undefined
    picked.value = []
    suggestionError.value = message(e)
  }
}
watch(mode, loadSuggestion)
watch(() => props.stamp, () => { if (!busy.value) loadSuggestion() })

async function simulate() {
  await guard(async () => {
    const r = await api.post<{ survey_id: string }>(`${base()}/room/simulate`, { households: households.value })
    ElMessage.success(r.summary)
    mode.value = 'survey'
    await load(r.data.survey_id)
  })
}
async function remove(row: Survey) {
  const ok = await ElMessageBox.confirm('删除这批抽样读数？由它得到的单元热特征一并删除，已应用的偏移不变。', '删除抽样批次', {
    confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning',
  }).then(() => true, () => false)
  if (ok) await guard(async () => { await api.del(`${base()}/room/${row.survey_id}`); await load() })
}
async function apply() {
  const ok = await ElMessageBox.confirm(
    `修改 ${picked.value.length} 个单元的回温偏移。进行中的平衡会退回“自动调节”，按新目标调阀。`, '应用偏移建议',
    { confirmButtonText: '应用', cancelButtonText: '取消', type: 'warning' },
  ).then(() => true, () => false)
  if (!ok) return
  await guard(async () => {
    const r = await api.post(`${base()}/room-apply`, {
      survey_id: mode.value === 'survey' ? selectedId.value : null, fraction: percent.value / 100, unit_ids: picked.value,
    })
    ElMessage.success(r.summary)
    emit('changed')
    await load()
  })
}

// ---------------------------------------------------------------- 录入
const entryOpen = ref(false)
const text = ref('')
const parsed = computed(() => {
  const byKey = new Map<string, string>()
  for (const u of props.units) {
    const m = u.unit_id.match(/-B(\d+)-U(\d+)$/)
    if (m) byKey.set(`${Number(m[1])}-${Number(m[2])}`, u.unit_id)
    byKey.set(u.unit_id, u.unit_id)
    byKey.set(shortName(u.unit_id), u.unit_id)
  }
  const rows: { unit_id: string; household: string; room_c: number }[] = []
  const errors: string[] = []
  text.value.split('\n').forEach((line, i) => {
    const cells = line.trim().split(/[\s,，;；]+/).filter(Boolean)
    if (!cells.length) return
    const unit = byKey.get(cells[0])
    const room = Number(cells[2])
    if (cells.length !== 3) errors.push(`第 ${i + 1} 行：应为“单元 户号 室温”三项`)
    else if (!unit) errors.push(`第 ${i + 1} 行：本站没有单元 ${cells[0]}`)
    else if (!Number.isFinite(room) || room < 5 || room > 35) errors.push(`第 ${i + 1} 行：室温须在 5–35℃`)
    else rows.push({ unit_id: unit, household: cells[1], room_c: room })
  })
  return { rows, errors }
})
async function submit() {
  await guard(async () => {
    const r = await api.post<{ survey_id: string }>(`${base()}/room`, { readings: parsed.value.rows })
    ElMessage.success(r.summary)
    entryOpen.value = false
    text.value = ''
    mode.value = 'survey'
    await load(r.data.survey_id)
  })
}

// ---------------------------------------------------------------- 图
const trendOption = computed<EChartsOption>(() => {
  const list = [...covered.value].reverse()
  return {
    grid: { left: 8, right: 24, top: 30, bottom: 4, containLabel: true },
    tooltip: {
      trigger: 'axis',
      formatter: (ps: any) => {
        const s = list[(Array.isArray(ps) ? ps[0] : ps).dataIndex]
        return `${s.created_at.slice(5, 16).replace('T', ' ')}<br>单元间标准差 <b>${s.stats.between_std.toFixed(2)}℃</b><br>室外 ${s.tout_c}℃ · ${s.stats.n_households} 户`
      },
    },
    xAxis: { type: 'category', data: list.map((s, i) => `第${i + 1}批 ${s.created_at.slice(11, 16)}`) },
    yAxis: { type: 'value', name: '标准差 ℃', min: 0 },
    series: [
      {
        type: 'custom', silent: true, z: 2,
        renderItem: (_: any, api: any) => {
          const x = api.value(0)
          const lo = api.coord([x, api.value(1)])
          const hi = api.coord([x, api.value(2)])
          const style = { stroke: '#8797b3', lineWidth: 1.5 }
          const line = (x1: number, y1: number, x2: number, y2: number) => ({ type: 'line' as const, shape: { x1, y1, x2, y2 }, style })
          const cap = (p: number[]) => line(p[0] - 6, p[1], p[0] + 6, p[1])
          return { type: 'group' as const, children: [line(lo[0], lo[1], hi[0], hi[1]), cap(lo), cap(hi)] }
        },
        encode: { x: 0, y: [1, 2] },
        data: list.map((s, i) => [i, s.stats.ci_low ?? s.stats.between_std, s.stats.ci_high ?? s.stats.between_std]),
      },
      {
        type: 'line', symbol: 'circle', symbolSize: 9, z: 3, lineStyle: { width: 2, color: COLOR.cold }, itemStyle: { color: COLOR.cold },
        data: list.map((s) => s.stats.between_std),
      },
    ],
  }
})

const scatterOption = computed<EChartsOption>(() => {
  const d = detail.value
  if (!d) return {}
  const units = d.units
  const dots = units.flatMap((u, i) => Object.entries(u.readings).map(([door, v]) => ({ value: [i, v], door, used: u.used })))
  return {
    grid: { left: 8, right: 70, top: 30, bottom: 4, containLabel: true },
    legend: { show: false },
    tooltip: {
      trigger: 'item',
      formatter: (p: any) => {
        const u = units[p.value[0]]
        return p.data.door
          ? `${shortName(u.unit_id)} ${p.data.door} 户<br>室温 ${p.value[1]}℃`
          : `${shortName(u.unit_id)}<br>单元估计 ${p.value[1]}℃`
      },
    },
    xAxis: { type: 'category', data: units.map((u) => shortName(u.unit_id) + (u.used ? '' : '（未计入）')), axisLabel: { interval: 0, rotate: 45 } },
    yAxis: { type: 'value', name: '室温 ℃', scale: true, min: (v: any) => Math.floor(v.min - 0.5), max: (v: any) => Math.ceil(v.max + 0.5) },
    series: [
      {
        type: 'scatter', symbolSize: 8,
        data: dots.map((p) => ({ ...p, itemStyle: { color: p.used ? 'rgba(135,151,179,0.75)' : 'rgba(135,151,179,0.3)' } })),
        markLine: {
          silent: true, symbol: 'none', label: { color: '#b8c6dc', textBorderWidth: 0, position: 'end' },
          data: [
            { yAxis: d.stats.mean, lineStyle: { color: COLOR.mean, type: 'dashed' }, label: { formatter: `均值 ${d.stats.mean.toFixed(1)}` } },
            { yAxis: 18, lineStyle: { color: '#f5a524', type: 'dotted' }, label: { formatter: '18℃' } },
          ],
        },
      },
      {
        type: 'scatter', symbol: 'diamond', symbolSize: 12, itemStyle: { color: COLOR.cold },
        data: units.map((u, i) => (u.est_c == null ? null : [i, u.est_c])).filter(Boolean) as number[][],
      },
    ],
  }
})

onMounted(() => guard(() => load()))
</script>

<style scoped>
.tools { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.tools .el-button + .el-button { margin-left: 0; }
.paired { margin-top: 10px; font-size: 13px; }
.warn { color: var(--warn); font-size: 12px; }
.apply-bar { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; font-size: 12px; margin-bottom: 8px; }
.alert { margin-bottom: 6px; }
.note { font-size: 12px; margin: 4px 0 8px; line-height: 1.6; }
.parsed { font-size: 12px; margin-top: 6px; }
</style>
