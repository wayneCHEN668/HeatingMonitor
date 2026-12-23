<template>
  <div class="page">
    <div v-if="!supported" class="panel">
      <EmptyState title="当前数据源不支持二网平衡"
        hint="SCADA 接入模式下，单元热量表与平衡阀的现场对接尚未实现；仿真模式（HEATNET_SOURCE=sim）可完整演示。" />
    </div>

    <template v-else>
      <div class="stations" role="tablist" aria-label="选择热力站">
        <button v-for="s in stations" :key="s.station_id" type="button" role="tab" :aria-selected="s.station_id === sid"
          class="station" :class="{ active: s.station_id === sid }" @click="select(s.station_id)">
          <span class="name">{{ s.name }}</span>
          <span class="meta">
            <el-tag size="small" :type="STATUS_TAG[s.status]">{{ STATUS_TEXT[s.status] }}</el-tag>
            <span class="num" :class="{ over: (s.std_c ?? 0) > s.std_target_c }">σ {{ s.std_c?.toFixed(2) ?? '—' }}</span>
          </span>
        </button>
      </div>

      <div v-if="state" class="panel">
        <div class="head">
          <div>
            <b class="title">{{ state.name }} 二网平衡</b>
            <el-tag :type="STATUS_TAG[state.status]" effect="dark">{{ state.status_text }}</el-tag>
            <el-tag v-if="state.simulated" type="info">仿真数据</el-tag>
            <el-tag v-if="state.settings.mode === 'advisory'" type="warning">建议模式</el-tag>
            <div class="muted cond">
              二次供温 {{ state.conditions.ts2_c }}℃ · 室外 {{ state.conditions.tout_c }}℃ · 循环泵 {{ state.conditions.pump_freq }}Hz ·
              调节间隔 {{ state.settings.interval_min }} 分钟 · 标准差目标 {{ state.settings.std_target_c }}℃
            </div>
          </div>
          <div v-if="canOperate" class="actions">
            <el-button v-if="!run" type="primary" :loading="busy" @click="start">开始平衡</el-button>
            <template v-else>
              <el-button v-if="state.status === 'paused'" type="primary" :loading="busy" @click="act('resume')">继续</el-button>
              <el-button v-else :loading="busy" @click="act('pause')">暂停</el-button>
              <el-button type="danger" plain @click="stop">停止</el-button>
            </template>
            <el-button @click="openSettings">参数设置</el-button>
          </div>
        </div>

        <div v-if="run && canOperate && state.status !== 'paused'" class="sim-clock">
          <span class="muted">仿真时钟</span>
          <el-radio-group :model-value="run.speed" size="small" aria-label="仿真加速" @change="(v: any) => act('speed', { speed: v })">
            <el-radio-button :value="0">定格</el-radio-button>
            <el-radio-button :value="1">实时</el-radio-button>
            <el-radio-button :value="60">×60</el-radio-button>
            <el-radio-button :value="300">×300</el-radio-button>
          </el-radio-group>
          <el-button size="small" :loading="busy" @click="act('advance')">
            {{ state.status === 'observing' ? '快进到观察期结束' : '快进一个周期' }}
          </el-button>
        </div>

        <el-steps :active="step" :process-status="state.status === 'paused' ? 'error' : 'process'" finish-status="success" align-center class="steps">
          <el-step title="全开观察" :description="observeDesc" />
          <el-step title="确定最不利点" :description="state.summary.worst ? shortName(state.summary.worst.unit_id) : '观察期末自动选择'" />
          <el-step title="循环调节" :description="adjustDesc" />
          <el-step title="稳态" :description="stableDesc" />
        </el-steps>
        <el-alert v-if="state.status === 'paused' && run" type="error" :closable="false" show-icon
          :title="`已暂停：${run.pause_reason}。阀门保持当前开度，确认可以继续后点“继续”。`" />
        <el-alert v-else-if="!run" type="info" :closable="false" show-icon
          :title="`点“开始平衡”后：参与单元阀门全开，先观察 ${state.settings.observe_h} 小时不做调节，再选出最不利点并按 ${state.settings.interval_min} 分钟间隔调节。`" />
      </div>

      <template v-if="state">
        <div class="kpis balance-kpis">
          <KpiCard label="回温标准差" :value="fmt(state.summary.std_c, 2)" unit="℃"
            :tone="state.summary.std_c == null ? '' : state.summary.std_c <= state.summary.std_target_c ? 'ok' : 'warn'"
            :sub="run?.initial_std_c != null ? `全开时 ${run.initial_std_c.toFixed(2)}℃ · 目标 ≤${state.summary.std_target_c}℃` : `目标 ≤${state.summary.std_target_c}℃`" />
          <KpiCard label="平均回温" :value="fmt(state.summary.mean_c, 1)" unit="℃" tone="return"
            :sub="`有效 ${state.summary.n_valid} / 参与 ${state.summary.n_participating} / 共 ${state.summary.n_units} 单元`" />
          <KpiCard label="最不利点" :value="state.summary.worst ? shortName(state.summary.worst.unit_id) : '—'"
            :sub="state.summary.worst ? `回温 ${state.summary.worst.tr_c?.toFixed(1)}℃ · 固定全开` : '启动后确定'" />
          <KpiCard label="二次总流量" :value="fmt(state.summary.total_flow_tph, 0)" unit="t/h" :sub="flowSub" />
          <KpiCard label="本周期动作" :value="state.last_cycle ? `${state.last_cycle.n_open} / ${state.last_cycle.n_close}` : '—'"
            :sub="state.last_cycle?.state === 'proposed' ? '开大 / 关小（建议，未下发）' : '开大 / 关小（单元数）'" />
          <KpiCard v-if="state.simulated" label="室温标准差（仿真）" :value="fmt(state.summary.room_std_sim_c, 2)" unit="℃"
            :sub="run?.initial_room_std_c != null ? `全开时 ${run.initial_room_std_c.toFixed(2)}℃` : '现场无此测点'" />
        </div>

        <el-alert v-if="state.suggest_worst" type="warning" :closable="false" show-icon class="stale-worst"
          :title="`${state.suggest_worst.name} 全开仍比最不利点 ${state.suggest_worst.current} 低 ${state.suggest_worst.gap_c}℃（扣除偏移后）`">
          最不利点固定全开、不会关小，可能一直达不到稳态。请先现场核查该单元，确认无故障后改选它。
          <el-button v-if="canOperate" size="small" type="warning" :loading="busy" @click="reselect">改选为最不利点</el-button>
        </el-alert>

        <div v-if="state.pending.length" class="panel pending">
          <div class="panel-title">
            第 {{ run?.pending_cycle }} 周期调节建议（{{ state.pending.length }} 个单元）
            <span class="sub">建议模式：确认后才下发；下一周期开始时未确认的建议自动作废</span>
            <span v-if="canOperate">
              <el-button size="small" type="primary" :loading="busy" @click="confirm(true)">确认下发</el-button>
              <el-button size="small" :loading="busy" @click="confirm(false)">忽略本周期</el-button>
            </span>
          </div>
          <el-table :data="state.pending" size="small" max-height="240">
            <el-table-column label="单元" width="100"><template #default="{ row }">{{ shortName(row.unit_id) }}</template></el-table-column>
            <el-table-column label="开度" width="130"><template #default="{ row }"><span class="num">{{ row.valve_from }}% → {{ row.valve_to }}%</span></template></el-table-column>
            <el-table-column label="理由" prop="reason" />
          </el-table>
        </div>

        <el-tabs v-model="tab">
          <el-tab-pane label="调节过程" name="process">
            <div v-if="viewRun" class="viewing">
              <el-alert type="warning" :closable="false" title="正在回看历史过程" />
              <el-button size="small" @click="view('')">返回当前</el-button>
            </div>
            <div v-if="history && history.run" class="charts">
              <ProcessCharts :history="history" :target="state.settings.std_target_c" :deadband="state.settings.deadband_c" :selected="selected" />
            </div>
            <div v-else class="panel"><EmptyState title="还没有调节过程" hint="开始平衡后，这里显示回温收敛曲线、周期回放和热力图。" /></div>
          </el-tab-pane>
          <el-tab-pane :label="`单元（${state.summary.n_units}）`" name="units">
            <UnitTable :units="state.units" :can-operate="canOperate" :running="!!run" :simulated="state.simulated"
              :deadband="state.settings.deadband_c" :selected="selected" @patch="patchUnit" @worst="(u: string) => act('worst', { unit_id: u })"
              @select="(u: string) => (selected = selected === u ? '' : u)" />
          </el-tab-pane>
          <el-tab-pane label="室温与偏移" name="room" lazy>
            <RoomPanel :key="sid" :sid="sid" :units="state.units" :can-operate="canOperate" :simulated="state.simulated"
              :can-advance="!!run && state.status !== 'paused'" :stamp="roomStamp" @changed="refresh" @advance="act('advance', { minutes: 1440 })" />
          </el-tab-pane>
          <el-tab-pane label="记录与复用" name="records">
            <Records :snapshots="snapshots" :actions="actions" :runs="runs" :can-operate="canOperate"
              :can-record="!!run && state.status !== 'observing'" @apply="apply" @record="record" @view="view" />
          </el-tab-pane>
        </el-tabs>
      </template>
    </template>

    <el-drawer v-model="settingsOpen" title="调节参数" size="380px">
      <el-form v-if="state" label-position="top" size="small">
        <el-form-item label="执行方式">
          <el-radio-group v-model="form.mode">
            <el-radio-button value="auto">自动执行</el-radio-button>
            <el-radio-button value="advisory">建议，人工确认</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-for="f in FIELDS" :key="f.key" :label="`${f.label}（${state.ranges[f.key][0]}–${state.ranges[f.key][1]}）`">
          <el-input-number v-model="form[f.key]" :min="state.ranges[f.key][0]" :max="state.ranges[f.key][1]" :step="f.step" />
          <div class="hint">{{ f.hint }}</div>
        </el-form-item>
        <el-button type="primary" :loading="busy" @click="saveSettings">保存</el-button>
      </el-form>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ApiError, api, getData, qs } from '@/api/http'
import { useAuth } from '@/stores/auth'
import KpiCard from '@/components/KpiCard.vue'
import EmptyState from '@/components/EmptyState.vue'
import ProcessCharts from '@/components/balance/ProcessCharts.vue'
import UnitTable from '@/components/balance/UnitTable.vue'
import Records from '@/components/balance/Records.vue'
import RoomPanel from '@/components/balance/RoomPanel.vue'
import {
  STATUS_TAG, STATUS_TEXT, duration, shortName,
  type BalanceHistory, type BalanceRun, type BalanceSettings, type BalanceState, type Snapshot, type StationOverview,
} from '@/components/balance/types'

const route = useRoute()
const router = useRouter()
const auth = useAuth()
const canOperate = computed(() => auth.has('balance:operate'))

const supported = ref(true)
const stations = ref<StationOverview[]>([])
const sid = ref('')
const state = shallowRef<BalanceState>()
const history = shallowRef<BalanceHistory>()
const snapshots = ref<Snapshot[]>([])
const actions = ref<any[]>([])
const runs = ref<BalanceRun[]>([])
const tab = ref('process')
const selected = ref('')
const viewRun = ref('')
const busy = ref(false)

const run = computed(() => state.value?.run ?? null)
const fmt = (v: number | null | undefined, d: number) => (v == null ? '—' : v.toFixed(d))
const roomStamp = computed(() => {
  const s = state.value
  return `${s?.status}|${s?.run?.cycle_no}|${s?.units.map((u) => u.offset_c).join()}`
})
const refresh = () => guard(async () => { historyKey = ''; await loadState(); await loadOverview() })

// ---------------------------------------------------------------- 步骤条
const step = computed(() => {
  const s = state.value
  if (!s?.run) return 0
  const phase = s.status === 'paused' ? s.run.resume_status : s.status
  return phase === 'observing' ? 0 : phase === 'stable' ? 4 : 2
})
const simLeft = (min: number) => {
  const speed = run.value?.speed
  if (!speed) return `还需 ${duration(min)}`
  const sec = Math.ceil((min * 60) / speed)
  return `还需 ${duration(min)}（约 ${sec >= 90 ? `${Math.round(sec / 60)} 分钟` : `${sec} 秒`}）`
}
const observeDesc = computed(() => {
  const r = run.value
  if (!r) return `${state.value?.settings.observe_h} 小时不调节`
  if (r.source_snapshot_id && !r.observe_min) return '已套用稳态记录，跳过'
  if (step.value === 0) return simLeft(Math.max(r.observe_min - r.elapsed_min, 0))
  return `已观察 ${duration(r.observe_min)}`
})
const adjustDesc = computed(() => {
  const r = run.value
  if (!r || step.value < 2) return `每 ${state.value?.settings.interval_min} 分钟一次`
  if (step.value === 4) return `共 ${r.cycle_no} 个周期`
  if (!r.cycle_no) return `首个周期在 ${duration(Math.max(r.next_cycle_min - r.elapsed_min, 0))}后`
  return `第 ${r.cycle_no} 周期 · 下次${simLeft(Math.max(r.next_cycle_min - r.elapsed_min, 0)).replace('还需', '在')}后`
})
const stableDesc = computed(() => {
  const r = run.value
  if (r && step.value === 4 && r.stable_at_min != null) return `运行 ${duration(r.stable_at_min)}后达到`
  return `标准差 ≤ ${state.value?.settings.std_target_c}℃ 连续 ${state.value?.settings.stable_cycles} 周期`
})
const flowSub = computed(() => {
  const s = state.value?.summary
  if (!s?.open_flow_tph) return '站内二次流量计'
  const d = ((s.total_flow_tph - s.open_flow_tph) / s.open_flow_tph) * 100
  const pct = Math.abs(d) < 0.05 ? '持平' : `${d > 0 ? '+' : ''}${d.toFixed(1)}%`
  return `全开时 ${s.open_flow_tph.toFixed(0)} t/h（${pct}）`
})

// ---------------------------------------------------------------- 数据加载
// 切换站点后丢弃旧请求的结果
let seq = 0
let historyKey = ''
let timer: number | undefined
let alive = true

async function loadOverview() {
  const d = await getData<{ supported: boolean; stations: StationOverview[] }>('/api/balance/overview')
  supported.value = d.supported
  stations.value = d.stations
}
async function loadState() {
  const my = seq
  const d = await getData<BalanceState>(`/api/balance/${sid.value}`)
  if (my === seq) await apply_state(d)
}
async function apply_state(d: BalanceState) {
  state.value = d
  const r = d.run
  const key = `${d.station_id}|${viewRun.value}|${r?.run_id}|${r?.elapsed_min}|${r?.cycle_no}|${d.status}|${r?.worst_unit_id}|${r?.pending_cycle}`
  if (key !== historyKey) {
    historyKey = key
    await loadHistory()
  }
}
async function loadHistory() {
  const my = seq
  const base = `/api/balance/${sid.value}`
  const q = qs({ run_id: viewRun.value })
  const h = await getData<BalanceHistory>(`${base}/history${q}`)
  if (my !== seq) return
  history.value = h
  if (tab.value === 'records') await loadRecords()
}
async function loadRecords() {
  const my = seq
  const base = `/api/balance/${sid.value}`
  const [s, a, r] = await Promise.all([
    getData<Snapshot[]>(`${base}/snapshots`),
    getData<any[]>(`${base}/actions${qs({ run_id: viewRun.value })}`),
    getData<BalanceRun[]>(`${base}/runs`),
  ])
  if (my !== seq) return
  snapshots.value = s
  actions.value = a
  runs.value = r
}

let ticks = 0
async function poll() {
  try {
    if (!document.hidden && sid.value && supported.value) {
      // 只有时钟在走时才高频刷新
      const moving = run.value && run.value.speed > 0 && state.value?.status !== 'paused'
      if (moving || ticks % 5 === 0) await loadState()
      if (ticks % 3 === 0) await loadOverview()
    }
  } catch {
    /* 轮询失败时保留上次数据，下一轮再试 */
  }
  ticks++
  if (alive) timer = window.setTimeout(poll, 2000)
}

async function select(id: string) {
  if (id === sid.value) return
  seq++
  sid.value = id
  historyKey = ''
  state.value = undefined
  history.value = undefined
  snapshots.value = []
  actions.value = []
  runs.value = []
  selected.value = ''
  viewRun.value = ''
  router.replace({ query: { station: id } })
  await guard(loadState)
  if (tab.value === 'records') await guard(loadRecords)
}

watch(tab, (t) => { if (t === 'records' && sid.value) guard(loadRecords) })

// ---------------------------------------------------------------- 操作
async function guard(fn: () => Promise<unknown>) {
  try {
    await fn()
  } catch (e) {
    ElMessage.error(e instanceof ApiError ? e.message : String(e))
  }
}
async function mutate(fn: () => Promise<{ data: BalanceState; summary: string }>) {
  busy.value = true
  const my = seq
  await guard(async () => {
    const r = await fn()
    if (my !== seq) return
    if (r.summary) ElMessage.success(r.summary)
    historyKey = ''
    await apply_state(r.data)
    await loadOverview()
    if (tab.value === 'records') await loadRecords()
  })
  busy.value = false
}
const url = (path: string) => `/api/balance/${sid.value}/${path}`
const act = (path: string, body?: unknown) => mutate(() => api.post<BalanceState>(url(path), body))
const patchUnit = (unitId: string, body: object) => mutate(() => api.patch<BalanceState>(url(`units/${unitId}`), body))
const reselect = () => act('worst', { unit_id: state.value!.suggest_worst!.unit_id })
const confirm = (ok: boolean) => act(`cycles/${run.value!.pending_cycle}/confirm`, { apply: ok })

async function start() {
  const s = state.value!
  const ok = await ElMessageBox.confirm(
    `参与调节的 ${s.summary.n_participating} 个单元阀门将开到 100%，观察 ${s.settings.observe_h} 小时后开始${s.settings.mode === 'auto' ? '自动调节' : '给出调节建议'}。`,
    `开始 ${s.name} 二网平衡`,
    { confirmButtonText: '开始', cancelButtonText: '取消', type: 'warning' },
  ).then(() => true, () => false)
  if (ok) {
    viewRun.value = ''
    await act('start', {})
    tab.value = 'process'
  }
}
async function stop() {
  const choice = await ElMessageBox.confirm('停止后系统不再调节。阀门开度如何处理？', '停止二网平衡', {
    confirmButtonText: '保持当前开度',
    cancelButtonText: '恢复全开',
    distinguishCancelAndClose: true,
    type: 'warning',
  }).then(() => 'keep', (a) => (a === 'cancel' ? 'full' : ''))
  if (choice) await act('stop', { restore_full: choice === 'full' })
}
async function apply(s: Snapshot) {
  const sim = s.similarity
  const text = sim.similar
    ? `当前流量 ${sim.current_flow_tph} t/h 与记录的${sim.ref_kind} ${sim.ref_flow_tph} t/h 相近。将套用记录的阀门开度并进入微调。`
    : `当前流量 ${sim.current_flow_tph} t/h 与记录的${sim.ref_kind} ${sim.ref_flow_tph} t/h 相差 ${sim.diff_pct}%，超过 ±${sim.tolerance_pct}%。套用后可能需要较长时间重新收敛，仍要套用吗？`
  const ok = await ElMessageBox.confirm(text, '套用稳态记录', {
    confirmButtonText: sim.similar ? '套用' : '仍要套用',
    cancelButtonText: '取消',
    type: sim.similar ? 'info' : 'warning',
  }).then(() => true, () => false)
  if (ok) {
    viewRun.value = ''
    await act(`snapshots/${s.snapshot_id}/apply`, { force: !sim.similar })
  }
}
async function record() {
  busy.value = true
  await guard(async () => {
    const r = await api.post(url('snapshots'), {})
    ElMessage.success(r.summary)
    await loadRecords()
  })
  busy.value = false
}
async function view(runId: string) {
  viewRun.value = runId === run.value?.run_id ? '' : runId
  historyKey = ''
  await guard(loadHistory)
  tab.value = 'process'
}

// ---------------------------------------------------------------- 参数
type NumKey = Exclude<keyof BalanceSettings, 'mode'>
const FIELDS: { key: NumKey; label: string; step: number; hint: string }[] = [
  { key: 'interval_min', label: '调节间隔 分钟', step: 5, hint: '回温对阀位的响应滞后约 20–40 分钟，间隔过短会按比例减小动作' },
  { key: 'observe_h', label: '观察时长 小时', step: 0.5, hint: '启动后全开、不调节的时间' },
  { key: 'std_target_c', label: '标准差目标 ℃', step: 0.1, hint: '达到并保持即判为稳态' },
  { key: 'deadband_c', label: '死区 ℃', step: 0.1, hint: '偏差小于该值的单元不动作' },
  { key: 'gain_pct_per_c', label: '增益 %/℃', step: 1, hint: '每偏差 1℃ 调整的开度；偏大容易振荡' },
  { key: 'max_step_pct', label: '单次最大步长 %', step: 1, hint: '每周期单个阀门最多变化量' },
  { key: 'min_open_pct', label: '最小开度 %', step: 5, hint: '防冻与防断流的下限' },
  { key: 'stable_cycles', label: '稳态判定周期数', step: 1, hint: '连续达标多少个周期' },
]
const settingsOpen = ref(false)
const form = reactive({} as BalanceSettings)
function openSettings() {
  Object.assign(form, state.value!.settings)
  settingsOpen.value = true
}
async function saveSettings() {
  await mutate(() => api.patch<BalanceState>(url('settings'), { ...form }))
  settingsOpen.value = false
}

onMounted(async () => {
  await guard(loadOverview)
  if (!supported.value) return
  const q = String(route.query.station ?? '')
  const first = stations.value.find((s) => s.station_id === q) ?? stations.value.find((s) => s.status !== 'idle') ?? stations.value[0]
  if (first) await select(first.station_id)
  poll()
})
onBeforeUnmount(() => {
  alive = false
  window.clearTimeout(timer)
})
</script>

<style scoped>
.stations { display: grid; grid-template-columns: repeat(auto-fill, minmax(158px, 1fr)); gap: 8px; }
.station { text-align: left; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; color: var(--text); cursor: pointer; font: inherit; min-width: 0; }
.station:hover, .station:focus-visible { border-color: var(--accent); }
.station.active { border-color: var(--accent); background: #142440; box-shadow: inset 0 0 0 1px var(--accent); }
.station .name { display: block; font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.station .meta { display: flex; justify-content: space-between; align-items: center; margin-top: 6px; font-size: 12px; color: var(--muted); }
.station .over { color: var(--warn); }
.head { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.head .title { font-size: 15px; margin-right: 8px; }
.head .el-tag { margin-right: 6px; }
.cond { font-size: 12px; margin-top: 6px; }
.sim-clock { display: flex; align-items: center; gap: 10px; margin-top: 10px; flex-wrap: wrap; font-size: 12px; }
.steps { margin: 16px 0 12px; }
.balance-kpis { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); }
.charts { display: flex; flex-direction: column; gap: 12px; }
.viewing { display: flex; gap: 10px; align-items: center; margin-bottom: 10px; }
.viewing .el-alert { flex: 1; }
.pending { border-color: var(--warn); }
.stale-worst .el-button { margin-left: 8px; }
.hint { font-size: 12px; color: var(--muted); width: 100%; line-height: 1.5; margin-top: 2px; }
:deep(.el-tab-pane) > .panel + .panel { margin-top: 12px; }
</style>
