<template>
  <div class="panel">
    <div class="panel-title">
      回温收敛过程
      <el-radio-group v-if="hasOffsets" v-model="adjusted" size="small" aria-label="回温口径">
        <el-radio-button :value="true">扣除偏移</el-radio-button>
        <el-radio-button :value="false">原始回温</el-radio-button>
      </el-radio-group>
      <span class="sub">每条灰线是一个单元；白色虚线为均值，绿色点线为均值 ±{{ target }}℃{{ hidden.length ? `；未绘制异常单元：${hidden.join('、')}` : '' }}</span>
    </div>
    <EChart :option="trendOption" height="300px" not-merge />
    <EChart :option="stdOption" height="170px" not-merge />
  </div>

  <div class="panel">
    <div class="panel-title">
      周期回放
      <span class="sub">柱高为各单元回温偏差（回温 − 偏移 − 均值），颜色为本周期动作</span>
    </div>
    <template v-if="history.cycles.length">
      <div class="replay-bar">
        <el-button size="small" @click="togglePlay">{{ playing ? '暂停' : '播放' }}</el-button>
        <el-slider v-model="index" :min="0" :max="history.cycles.length - 1" :show-tooltip="false" @input="follow = false" />
        <el-checkbox v-model="follow">跟随最新</el-checkbox>
      </div>
      <div v-if="cycle" class="replay-info">
        第 <b>{{ cycle.cycle_no }}</b> 周期 · 运行 {{ duration(cycle.t_min) }} · 标准差 <b>{{ cycle.std_c.toFixed(2) }}℃</b> · 开大
        {{ cycle.n_open }} / 关小 {{ cycle.n_close }} · 总流量 {{ cycle.total_flow_tph.toFixed(1) }} t/h
        <span v-if="STATE_TEXT[cycle.state]" class="state">（{{ STATE_TEXT[cycle.state] }}）</span>
        <span v-if="cycle.note" class="note">{{ cycle.note }}</span>
      </div>
      <div class="legend-row">
        <span><i :style="{ background: COLOR.hot }" />关小</span>
        <span><i :style="{ background: COLOR.cold }" />开大</span>
        <span><i :style="{ background: COLOR.hold }" />保持</span>
        <span><i :style="{ background: COLOR.worst }" />★ 最不利点</span>
        <span class="muted">阴影区为死区；柱端数字是调整后的开度</span>
      </div>
      <EChart :option="replayOption" height="260px" not-merge />
    </template>
    <EmptyState v-else compact title="还没有调节周期" hint="观察期结束后开始记录每个周期的动作" />
  </div>

  <div class="panel">
    <div class="panel-title">
      单元 × 周期热力图
      <span class="sub">空白格为数据异常的单元</span>
      <el-radio-group v-model="heatKind" size="small">
        <el-radio-button value="dev">回温偏差</el-radio-button>
        <el-radio-button value="valve">阀门开度</el-radio-button>
      </el-radio-group>
    </div>
    <EChart v-if="history.cycles.length" :option="heatOption" :height="heatHeight" not-merge />
    <EmptyState v-else compact title="暂无周期数据" />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import type { EChartsOption } from 'echarts'
import EChart from '@/components/EChart.vue'
import EmptyState from '@/components/EmptyState.vue'
import { COLOR, duration, hours, shortName, type BalanceHistory } from './types'

const props = defineProps<{ history: BalanceHistory; target: number; deadband: number; selected?: string }>()

const STATE_TEXT: Record<string, string> = {
  proposed: '建议待确认',
  rejected: '建议已忽略',
  expired: '建议已过期',
  skipped: '供温突变，未调节',
}

// 有偏移时，原始回温本来就应当散开；扣除当时生效的偏移后才看得出是否收敛
const hasOffsets = computed(() => props.history.units.some((u) => u.offset.some((o) => o)))
const adjusted = ref(true)

const observeEnd = computed(() => hours(props.history.run?.observe_min ?? 0))
const elapsed = computed(() => hours(props.history.t[props.history.t.length - 1] ?? 0))
const hidden = computed(() => props.history.units.filter((u) => u.abnormal).map((u) => shortName(u.unit_id)))

const phaseArea = () =>
  observeEnd.value > 0
    ? {
        silent: true,
        itemStyle: { color: 'rgba(245,165,36,0.08)' },
        label: { color: '#b8c6dc', position: 'insideTop' as const },
        data: [[{ name: '全开观察', xAxis: 0 }, { xAxis: Math.min(observeEnd.value, Math.max(elapsed.value, 0.01)) }]] as [any, any][],
      }
    : undefined

const xAxis = () => ({
  type: 'value' as const,
  min: 0,
  max: Math.max(elapsed.value, 0.5),
  axisLabel: { formatter: '{value}h' },
  splitLine: { show: false },
})

const points = (ys: (number | null)[]) => props.history.t.map((t, i) => [hours(t), ys[i]])

const trendOption = computed<EChartsOption>(() => {
  const h = props.history
  const shown = h.units.filter((u) => !u.abnormal && u.participate)
  const series: any[] = [
    // 目标范围：均值 ±目标值两条细虚线
    ...[-1, 1].map((k) => ({
      type: 'line', symbol: 'none', silent: true, z: 3, lineStyle: { width: 1, type: 'dotted', color: '#22c55e' },
      data: points(h.mean.map((m) => (m == null ? null : m + k * props.target))),
    })),
    ...shown.map((u) => {
      const sel = u.unit_id === props.selected
      return {
        name: u.name, type: 'line', symbol: 'none',
        lineStyle: { width: u.worst || sel ? 2.5 : 1, color: sel ? COLOR.cold : u.worst ? COLOR.worst : COLOR.other },
        itemStyle: { color: sel ? COLOR.cold : u.worst ? COLOR.worst : COLOR.other },
        z: u.worst || sel ? 4 : 2,
        endLabel: { show: u.worst || sel, formatter: `${u.worst ? '★ ' : ''}${shortName(u.unit_id)}`, color: '#dbe5f4' },
        data: points(adjusted.value ? u.tr.map((v, i) => (v == null ? null : Math.round((v - u.offset[i]) * 100) / 100)) : u.tr),
      }
    }),
    { name: '均值', type: 'line', symbol: 'none', z: 5, lineStyle: { width: 2.5, color: COLOR.mean, type: 'dashed' },
      itemStyle: { color: COLOR.mean }, data: points(h.mean), markArea: phaseArea() },
  ]
  return {
    grid: { left: 8, right: 86, top: 34, bottom: 4, containLabel: true },
    legend: { show: false },
    tooltip: {
      trigger: 'axis',
      formatter: (ps: any) => {
        const x = (Array.isArray(ps) ? ps[0] : ps).axisValue as number
        let i = 0
        h.t.forEach((t, k) => { if (Math.abs(hours(t) - x) < Math.abs(hours(h.t[i]) - x)) i = k })
        const vals = shown.map((u) => ({ u, v: u.tr[i] == null ? null : u.tr[i]! - (adjusted.value ? u.offset[i] : 0) })).filter((a) => a.v != null) as { u: (typeof shown)[number]; v: number }[]
        if (!vals.length) return ''
        vals.sort((a, b) => a.v - b.v)
        const lo = vals[0], hi = vals[vals.length - 1]
        const worst = vals.find((a) => a.u.worst)
        return [
          `运行 ${duration(h.t[i])}`,
          `均值 <b>${h.mean[i]?.toFixed(2)}℃</b>　标准差 <b>${h.std[i]?.toFixed(2)}℃</b>`,
          `最高 ${hi.v.toFixed(1)}℃（${shortName(hi.u.unit_id)}）`,
          `最低 ${lo.v.toFixed(1)}℃（${shortName(lo.u.unit_id)}）`,
          worst ? `★ 最不利点 ${worst.v.toFixed(1)}℃` : '',
        ].filter(Boolean).join('<br>')
      },
    },
    xAxis: xAxis(),
    yAxis: { type: 'value', name: '回温 ℃', scale: true, min: (v: any) => Math.floor(v.min - 0.5), max: (v: any) => Math.ceil(v.max + 0.5) },
    series,
  }
})

const stdOption = computed<EChartsOption>(() => ({
  grid: { left: 8, right: 86, top: 30, bottom: 4, containLabel: true },
  tooltip: { trigger: 'axis', valueFormatter: (v: any) => `${v}℃` },
  xAxis: xAxis(),
  yAxis: { type: 'value', name: '标准差 ℃', min: 0, max: (v: any) => Math.ceil(Math.max(v.max, props.target * 1.4)) },
  series: [
    {
      name: '回温标准差', type: 'line', symbol: 'none', lineStyle: { width: 2, color: COLOR.cold }, itemStyle: { color: COLOR.cold },
      data: points(props.history.std),
      markArea: phaseArea() && { ...phaseArea()!, label: { show: false } },
      markLine: {
        silent: true, symbol: 'none', lineStyle: { color: '#22c55e', type: 'dashed' },
        label: { formatter: `目标 ${props.target}℃`, position: 'end', color: '#b8c6dc', textBorderWidth: 0 },
        data: [{ yAxis: props.target }],
      },
    },
  ],
}))

// ---------------------------------------------------------------- 周期回放
const index = ref(0)
const follow = ref(true)
const playing = ref(false)
let timer: number | undefined
const cycle = computed(() => props.history.cycles[Math.min(index.value, props.history.cycles.length - 1)])

watch(
  () => [props.history.run?.run_id, props.history.cycles.length] as const,
  ([run, n], old) => {
    if (run !== old?.[0]) { follow.value = true; stopPlay() }
    if (follow.value) index.value = Math.max(n - 1, 0)
  },
  { immediate: true },
)
watch(follow, (f) => { if (f) { stopPlay(); index.value = Math.max(props.history.cycles.length - 1, 0) } })

function stopPlay() {
  playing.value = false
  window.clearInterval(timer)
}
function togglePlay() {
  if (playing.value) return stopPlay()
  follow.value = false
  if (index.value >= props.history.cycles.length - 1) index.value = 0
  playing.value = true
  timer = window.setInterval(() => {
    if (index.value >= props.history.cycles.length - 1) stopPlay()
    else index.value++
  }, 700)
}
onBeforeUnmount(stopPlay)

const replayOption = computed<EChartsOption>(() => {
  const c = cycle.value
  const units = props.history.units.filter((u) => c?.actions[u.unit_id])
  const color = { close: COLOR.hot, open: COLOR.cold, hold: COLOR.hold, anchor: COLOR.worst, excluded: COLOR.neutral }
  return {
    grid: { left: 8, right: 16, top: 30, bottom: 4, containLabel: true },
    tooltip: {
      trigger: 'item',
      formatter: (p: any) => {
        const u = units[p.dataIndex]
        const a = c.actions[u.unit_id]
        return `${u.name}<br>回温 ${a.tr_c ?? '—'}℃　偏差 ${a.dev_c == null ? '—' : a.dev_c.toFixed(2) + '℃'}<br>开度 ${a.valve_from}% → <b>${a.valve_to}%</b><br>${a.reason}`
      },
    },
    xAxis: { type: 'category', data: units.map((u) => shortName(u.unit_id)), axisLabel: { interval: 0, rotate: 45 } },
    yAxis: { type: 'value', name: '偏差 ℃', min: (v: any) => 2 * Math.floor(Math.min(v.min - 0.8, -2) / 2), max: (v: any) => 2 * Math.ceil(Math.max(v.max + 0.8, 2) / 2) },
    series: [
      {
        type: 'bar', barMaxWidth: 22,
        data: units.map((u) => {
          const a = c.actions[u.unit_id]
          const up = (a.dev_c ?? 0) >= 0
          return {
            value: a.dev_c ?? 0,
            itemStyle: { color: color[a.action], borderRadius: up ? [4, 4, 0, 0] : [0, 0, 4, 4] },
            label: {
              show: a.valve_to !== a.valve_from || a.action === 'anchor' || a.action === 'excluded',
              position: up ? 'top' : 'bottom', color: '#b8c6dc', fontSize: 11,
              formatter: a.action === 'excluded' ? '异常' : a.action === 'anchor' ? '★' : `${Math.round(a.valve_to)}`,
            },
          }
        }),
        markArea: { silent: true, itemStyle: { color: 'rgba(135,151,179,0.12)' }, data: [[{ yAxis: -props.deadband }, { yAxis: props.deadband }]] as [any, any][] },
      },
    ],
  }
})

// ---------------------------------------------------------------- 热力图
const heatKind = ref<'dev' | 'valve'>('dev')
const heatHeight = computed(() => `${Math.max(220, props.history.units.length * 20 + 80)}px`)

const heatOption = computed<EChartsOption>(() => {
  const h = props.history
  const units = h.units.filter((u) => u.participate)
  const dev = heatKind.value === 'dev'
  const data: [number, number, number][] = []
  h.cycles.forEach((c, x) =>
    units.forEach((u, y) => {
      const a = c.actions[u.unit_id]
      const v = dev ? a?.dev_c : a?.valve_to
      if (v != null && a.action !== 'excluded') data.push([x, y, v])
    }),
  )
  return {
    grid: { left: 8, right: 16, top: 4, bottom: 46, containLabel: true },
    tooltip: {
      trigger: 'item',
      formatter: (p: any) => {
        const [x, y, v] = p.data
        const a = h.cycles[x].actions[units[y].unit_id]
        return `${units[y].name}<br>第 ${h.cycles[x].cycle_no} 周期：${dev ? `偏差 ${v.toFixed(2)}℃` : `开度 ${v}%`}<br>${a.reason}`
      },
    },
    xAxis: { type: 'category', data: h.cycles.map((c) => String(c.cycle_no)), splitLine: { show: false } },
    yAxis: { type: 'category', inverse: true, data: units.map((u) => `${u.worst ? '★ ' : ''}${shortName(u.unit_id)}`), axisLabel: { interval: 0 } },
    visualMap: {
      type: 'continuous', orient: 'horizontal', left: 'center', bottom: 0, calculable: false,
      textStyle: { color: '#8797b3' }, itemHeight: 160, itemWidth: 10,
      min: dev ? -4 : 20, max: dev ? 4 : 100,
      text: dev ? ['偏热 +4℃', '偏冷 −4℃'] : ['100%', '20%'],
      inRange: { color: dev ? [COLOR.cold, COLOR.neutral, COLOR.hot] : ['#1a2a44', '#2a63ad', '#8fc0ff'] },
    },
    series: [{ type: 'heatmap', data, itemStyle: { borderColor: '#0f1a2e', borderWidth: 1 } }],
  }
})
</script>

<style scoped>
.replay-bar { display: flex; align-items: center; gap: 14px; }
.replay-bar .el-slider { flex: 1; }
.replay-info { font-size: 13px; margin: 4px 0; }
.replay-info .state { color: var(--warn); }
.replay-info .note { display: block; color: var(--warn); font-size: 12px; margin-top: 2px; }
.legend-row { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; margin-top: 4px; }
.legend-row i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 5px; }
</style>
