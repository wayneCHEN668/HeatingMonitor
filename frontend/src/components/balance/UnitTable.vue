<template>
  <div class="panel">
    <div class="panel-title">
      单元阀门与热量表
      <span class="sub">点一行可在收敛曲线中高亮该单元{{ simulated ? '；室温为仿真值，现场单元没有室温测点' : '' }}</span>
    </div>
    <el-table :data="units" size="small" row-key="unit_id" :row-class-name="rowClass" @row-click="(r: BalanceUnit) => emit('select', r.unit_id)">
      <el-table-column label="单元" min-width="150" fixed>
        <template #default="{ row }">
          {{ shortName(row.unit_id) }}
          <el-tag v-if="row.is_worst" size="small" type="success" effect="dark">★ 最不利</el-tag>
          <el-tooltip v-if="row.quality" :content="row.quality">
            <el-tag size="small" type="danger">异常</el-tag>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column label="参与" width="70">
        <template #default="{ row }">
          <el-switch :model-value="row.participate" :disabled="!canOperate" size="small" :aria-label="`${row.name} 参与调节`"
            @click.stop @change="(v: any) => emit('patch', row.unit_id, { participate: !!v })" />
        </template>
      </el-table-column>
      <el-table-column label="偏移 ℃" width="110">
        <template #default="{ row }">
          <el-input-number :model-value="row.offset_c" :disabled="!canOperate || !row.participate" size="small" :min="-5" :max="5"
            :step="0.5" controls-position="right" style="width: 86px" :aria-label="`${row.name} 偏移`" @click.stop
            @change="(v: any) => emit('patch', row.unit_id, { offset_c: v ?? 0 })" />
        </template>
      </el-table-column>
      <el-table-column label="回温 ℃" width="82" align="right" sortable prop="tr_c">
        <template #default="{ row }"><span class="num">{{ row.tr_c?.toFixed(1) ?? '—' }}</span></template>
      </el-table-column>
      <el-table-column label="偏差 ℃" width="86" align="right" sortable prop="dev_c">
        <template #default="{ row }">
          <span class="num" :style="{ color: devColor(row.dev_c) }">{{ row.dev_c == null ? '—' : (row.dev_c > 0 ? '+' : '') + row.dev_c.toFixed(2) }}</span>
        </template>
      </el-table-column>
      <el-table-column label="阀门开度" width="170" sortable prop="valve_pct">
        <template #default="{ row }">
          <el-input-number v-if="!row.participate && canOperate" :model-value="row.valve_pct" size="small" :min="10" :max="100" :step="5"
            style="width: 120px" :aria-label="`${row.name} 手动开度`" @click.stop
            @change="(v: any) => v != null && emit('patch', row.unit_id, { valve_pct: v })" />
          <div v-else class="valve">
            <div class="track"><div class="fill" :style="{ width: `${row.valve_pct}%` }" /></div>
            <span class="num">{{ row.valve_pct.toFixed(0) }}%</span>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="流量 t/h（设计）" width="122" align="right">
        <template #default="{ row }">
          <span class="num">{{ row.flow_tph?.toFixed(1) ?? '—' }}</span> <span class="muted num">（{{ row.design_flow_tph.toFixed(1) }}）</span>
        </template>
      </el-table-column>
      <el-table-column label="热功率 kW" width="90" align="right">
        <template #default="{ row }"><span class="num">{{ row.heat_kw?.toFixed(0) ?? '—' }}</span></template>
      </el-table-column>
      <el-table-column v-if="simulated" label="室温(仿真)" width="90" align="right" sortable prop="room_sim_c">
        <template #default="{ row }"><span class="num">{{ row.room_sim_c.toFixed(1) }}</span></template>
      </el-table-column>
      <el-table-column label="最近一次动作" min-width="240">
        <template #default="{ row }">
          <template v-if="row.quality"><span class="bad">{{ row.quality }}</span></template>
          <span v-else-if="row.last_action" class="muted">{{ row.last_action.reason }}</span>
          <span v-else class="muted">{{ row.participate ? '—' : '不参与调节' }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="canOperate && running" label="" width="88">
        <template #default="{ row }">
          <el-button v-if="row.participate && !row.is_worst && !row.quality" link type="primary" size="small"
            @click.stop="emit('worst', row.unit_id)">设为最不利</el-button>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<script setup lang="ts">
import { COLOR, shortName, type BalanceUnit } from './types'

const props = defineProps<{ units: BalanceUnit[]; canOperate: boolean; running: boolean; simulated: boolean; deadband: number; selected?: string }>()
const emit = defineEmits<{
  (e: 'patch', unitId: string, body: { participate?: boolean; offset_c?: number; valve_pct?: number }): void
  (e: 'worst', unitId: string): void
  (e: 'select', unitId: string): void
}>()

const devColor = (d: number | null) => (d == null || Math.abs(d) <= props.deadband ? undefined : d > 0 ? '#ff7a79' : '#6fb0ff')
const rowClass = ({ row }: { row: BalanceUnit }) => (row.unit_id === props.selected ? 'sel-row' : '')
</script>

<style scoped>
.valve { display: flex; align-items: center; gap: 8px; }
.track { flex: 1; height: 6px; border-radius: 3px; background: #1b2840; overflow: hidden; }
.fill { height: 100%; background: var(--accent); transition: width 0.4s; }
.valve span { width: 36px; text-align: right; }
.bad { color: #ff8a8a; }
:deep(.sel-row) td { background: rgba(59, 140, 255, 0.14) !important; }
</style>
