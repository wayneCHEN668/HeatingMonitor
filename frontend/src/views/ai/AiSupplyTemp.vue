<template>
  <div class="wrap">
    <div class="panel">
      <div class="toolbar">
        <el-select v-model="scope" size="small" filterable style="width: 200px">
          <el-option v-for="o in scopes" :key="o.value" :value="o.value" :label="o.label" />
        </el-select>
        <el-select v-model="horizon" size="small" style="width: 130px">
          <el-option v-for="h in [24, 48, 72]" :key="h" :value="h" :label="`未来 ${h} 小时`" />
        </el-select>
        <el-radio-group v-model="mode" size="small">
          <el-radio-button value="auto">按各站实际传感器</el-radio-button>
          <el-radio-button value="openloop">全部按无室温反馈（对比）</el-radio-button>
        </el-radio-group>
        <el-button size="small" type="primary" :loading="loading" @click="load">生成建议</el-button>
      </div>
      <template v-if="d">
        <div class="kpis">
          <div><span class="muted">现行曲线供热量</span><b>{{ d.totals.heat_current_mwh }}</b> MWh</div>
          <div><span class="muted">按建议供热量</span><b>{{ d.totals.heat_recommended_mwh }}</b> MWh</div>
          <div><span class="muted">节热</span><b :class="d.totals.saving_pct >= 0 ? 'ok' : 'warn'">{{ d.totals.saving_pct }}%</b></div>
          <div><span class="muted">有 / 无室温反馈</span><b>{{ d.totals.feedback }} / {{ d.totals.openloop }}</b> 站</div>
          <div v-for="s in d.sources" :key="s.source_id">
            <span class="muted">{{ s.source_id }} 峰值（现行→建议 / 上限）</span>
            <b>{{ s.peak_current_mw }}→{{ s.peak_recommended_mw }}</b> / {{ s.limit_mw }} MW
          </div>
        </div>
        <el-table :data="d.stations" size="small" highlight-current-row class="clickable" @row-click="(r: any) => (sel = r.station_id)">
          <el-table-column label="热力站" width="120"><template #default="{ row }">{{ row.station_id }} {{ row.name }}</template></el-table-column>
          <el-table-column label="室温反馈" width="86">
            <template #default="{ row }">
              <el-tag size="small" :type="row.mode === 'feedback' ? 'success' : 'info'">{{ row.mode === 'feedback' ? '有' : '无' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="估计室温" width="80" align="right"><template #default="{ row }">{{ row.tin_now_est }}℃</template></el-table-column>
          <el-table-column label="代表室温下限" width="112" align="right">
            <template #default="{ row }">{{ row.household_floor_c }}<span class="muted"> +{{ row.margin_c }}</span></template>
          </el-table-column>
          <el-table-column label="二次供温 当前→建议" width="140" align="right">
            <template #default="{ row }">{{ row.ts2_now_current }} → <b>{{ row.ts2_now_recommended }}</b></template>
          </el-table-column>
          <el-table-column label="近6h平均调整" width="108" align="right">
            <template #default="{ row }">
              <span :class="row.shift_next6h_c < -0.3 ? 'ok' : row.shift_next6h_c > 0.3 ? 'warn' : ''">
                {{ row.shift_next6h_c > 0 ? '+' : '' }}{{ row.shift_next6h_c }}℃
              </span>
            </template>
          </el-table-column>
          <el-table-column label="节热" width="70" align="right"><template #default="{ row }">{{ row.saving_pct }}%</template></el-table-column>
          <el-table-column label="注意事项" min-width="220">
            <template #default="{ row }"><span class="muted">{{ row.notes.join('；') }}</span></template>
          </el-table-column>
          <el-table-column v-if="auth.has('control:draft')" label="" width="96">
            <template #default="{ row }">
              <el-button v-if="Math.abs(row.shift_next6h_c) >= 0.5" size="small" text type="success" @click.stop="draft(row)">生成草案</el-button>
            </template>
          </el-table-column>
        </el-table>
      </template>
    </div>

    <div v-if="cur" class="panel">
      <div class="panel-title">
        {{ cur.station_id }} {{ cur.name }} · 逐时建议
        <span class="sub">{{ cur.sensor_note }}；α={{ cur.model.alpha }}，τ={{ cur.model.tau_h }} h</span>
      </div>
      <EChart :option="ts2Opt" height="260px" not-merge />
      <EChart :option="tinOpt" height="240px" not-merge />
      <div class="muted">
        室温曲线是模型预测值；“室温下限”已含安全裕度（预报误差和参数不确定度）。
        <template v-if="cur.mode === 'openloop'">无室温反馈的站不会只因“拿不准”而升温，下限不超过现行曲线的预计室温，两条线可能重合。</template>
      </div>
    </div>

    <div class="panel">
      <div class="toolbar">
        <span class="panel-title bt-title">滚动回测（两种情况节能与舒适度对比）</span>
        <el-select v-model="days" size="small" style="width: 110px">
          <el-option v-for="n in [7, 14, 30]" :key="n" :value="n" :label="`近 ${n} 天`" />
        </el-select>
        <el-button size="small" :loading="btLoading" @click="backtest">运行回测（约半分钟）</el-button>
      </div>
      <template v-if="bt">
        <el-table :data="policyRows" size="small">
          <el-table-column prop="name" label="策略" min-width="200" />
          <el-table-column prop="heat_gj" label="供热量 GJ" align="right" />
          <el-table-column prop="saving_pct" label="节热 %" align="right" />
          <el-table-column prop="household_cold_pct" label="住户低于下限的时间占比 %" align="right" width="200" />
          <el-table-column prop="tin_mean" label="平均室温 ℃" align="right" />
        </el-table>
        <div class="muted gap">理论节热上限（参数完全已知、无扰动、代表室温恰好等于下限）：<b>{{ bt.ideal_saving_pct }}%</b></div>
        <div class="grid2 gap">
          <div>
            <div class="sect">装室温采集器的价值（无反馈 − 有反馈 的供热量差，负值表示装了以后发现该站偏冷）</div>
            <el-table :data="bt.stations" size="small" max-height="320">
              <el-table-column label="热力站" width="120"><template #default="{ row }">{{ row.station_id }} {{ row.name }}</template></el-table-column>
              <el-table-column label="现有" width="60"><template #default="{ row }">{{ row.has_sensor ? '有' : '无' }}</template></el-table-column>
              <el-table-column prop="sensor_value_gj_day" label="GJ/天" align="right" />
              <el-table-column label="现状偏冷住户 %" align="right"><template #default="{ row }">{{ row.current.household_cold_pct }}</template></el-table-column>
              <el-table-column label="有反馈后 %" align="right"><template #default="{ row }">{{ row.feedback.household_cold_pct }}</template></el-table-column>
            </el-table>
          </div>
          <div>
            <div class="sect">无反馈估计的准确度（留一验证：假装该站没有室温）</div>
            <el-table :data="bt.loo" size="small" max-height="320">
              <el-table-column prop="station_id" label="热力站" width="70" />
              <el-table-column prop="alpha_measured" label="α 实测" align="right" />
              <el-table-column prop="alpha_estimated" label="α 估计" align="right" />
              <el-table-column prop="tin_error_c" label="室温误差 ℃" align="right" />
            </el-table>
          </div>
        </div>
        <ul class="muted gap"><li v-for="n in bt.notes" :key="n">{{ n }}</li></ul>
      </template>
    </div>

    <el-alert v-if="d" type="warning" :closable="false" show-icon title="建议仅供参考，不会自动下发" :description="d.assumptions.join('；')" />
    <CommandWizard v-model="wizard" :request="req" @done="load" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import type { EChartsOption } from 'echarts'
import EChart from '@/components/EChart.vue'
import CommandWizard from '@/components/CommandWizard.vue'
import { api } from '@/api/http'
import { useAuth } from '@/stores/auth'
import { useRealtime } from '@/stores/realtime'
import type { CommandRequest } from '@/api/types'

const auth = useAuth()
const rt = useRealtime()
const scope = ref('NET')
const horizon = ref(24)
const mode = ref<'auto' | 'openloop'>('auto')
const days = ref(14)
const d = ref<any>(null)
const bt = ref<any>(null)
const sel = ref('')
const loading = ref(false)
const btLoading = ref(false)
const wizard = ref(false)
const req = ref<CommandRequest | null>(null)

const scopes = computed(() => [
  { value: 'NET', label: '全网' },
  ...(rt.meta?.sources ?? []).map((s) => ({ value: s.id, label: `${s.id} ${s.name}` })),
  ...(rt.meta?.stations ?? []).map((s) => ({ value: s.id, label: `${s.id} ${s.name}` })),
])
const cur = computed(() => d.value?.stations.find((s: any) => s.station_id === sel.value))

async function load() {
  loading.value = true
  try {
    d.value = (await api.get<any>(`/api/ai/ts2-advice?scope=${scope.value}&horizon=${horizon.value}&mode=${mode.value}`)).data
    if (!cur.value) sel.value = d.value.stations[0]?.station_id ?? ''
  } catch (e: any) {
    ElMessage.error(e.message)
  } finally {
    loading.value = false
  }
}
async function backtest() {
  btLoading.value = true
  try {
    bt.value = (await api.get<any>(`/api/ai/ts2-advice/backtest?days=${days.value}`)).data
  } catch (e: any) {
    ElMessage.error(e.message)
  } finally {
    btLoading.value = false
  }
}
onMounted(load)

function draft(row: any) {
  req.value = {
    station_id: row.station_id,
    param: 'climate_curve',
    value: row.suggested_curve,
    reason: `按未来 ${d.value.horizon_h}h 预报的供温建议：曲线整体平移 ${row.shift_next6h_c > 0 ? '+' : ''}${row.shift_next6h_c}℃（单次最多 8℃）`,
    source: 'ai',
  }
  wizard.value = true
}

const line = (name: string, data: number[], extra: Record<string, unknown> = {}) =>
  ({ name, type: 'line' as const, data, showSymbol: false, ...extra })
const hours = () => cur.value.hourly.map((h: any) => h.ts)

const ts2Opt = computed<EChartsOption>(() => ({
  xAxis: { type: 'category', data: hours() },
  yAxis: [
    { type: 'value', name: '二次供温 ℃', scale: true },
    { type: 'value', name: '室外 ℃', scale: true, splitLine: { show: false } },
  ],
  series: [
    line('现行曲线', cur.value.hourly.map((h: any) => h.ts2_current), { lineStyle: { type: 'dashed' } }),
    line('建议供温', cur.value.hourly.map((h: any) => h.ts2), { lineStyle: { width: 3 } }),
    line('室外温度', cur.value.hourly.map((h: any) => h.tout), { yAxisIndex: 1 }),
  ],
}))
const tinOpt = computed<EChartsOption>(() => ({
  xAxis: { type: 'category', data: hours() },
  yAxis: { type: 'value', name: '代表室温 ℃', scale: true },
  series: [
    line('按现行曲线', cur.value.hourly.map((h: any) => h.tin_current), { lineStyle: { type: 'dashed' } }),
    line('按建议', cur.value.hourly.map((h: any) => h.tin), { lineStyle: { width: 3 } }),
    line('室温下限（含裕度）', cur.value.hourly.map((h: any) => h.tin_floor), { lineStyle: { type: 'dotted' } }),
  ],
}))

const POLICIES: [string, string][] = [
  ['current', '现行气候补偿曲线'],
  ['configured', '按实际传感器配置（有反馈 + 无反馈混合）'],
  ['feedback', '全部站有室温反馈'],
  ['openloop', '全部站无室温反馈'],
  ['feedback_nofc', '有反馈、但不用天气预报'],
]
const policyRows = computed(() => POLICIES.map(([k, name]) => ({ name, ...bt.value.totals[k] })))
</script>

<style scoped>
.wrap { display: flex; flex-direction: column; gap: 12px; }
.toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; }
.bt-title { margin: 0 8px 0 0; }
.kpis { display: flex; gap: 28px; flex-wrap: wrap; margin-bottom: 8px; }
/* 标签单独一行，数值与单位同一行 */
.kpis > div > span:first-child { display: block; }
.kpis b { font-size: 20px; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 900px) { .grid2 { grid-template-columns: 1fr; } }
.gap { margin-top: 10px; }
.sect { font-size: 12px; margin-bottom: 4px; }
.warn { color: #f5a524; }
.clickable :deep(.el-table__row) { cursor: pointer; }
</style>
