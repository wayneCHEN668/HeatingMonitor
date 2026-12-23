<template>
  <div class="panel">
    <div class="panel-title">
      稳态记录
      <span class="sub">二次流量相近（±10%）时直接套用开度，跳过观察期</span>
      <el-button v-if="canOperate && canRecord" size="small" @click="emit('record')">记录当前状态</el-button>
    </div>
    <el-table :data="snapshots" size="small" empty-text="还没有稳态记录；首次达到稳态时系统自动记录">
      <el-table-column type="expand">
        <template #default="{ row }">
          <div class="openings">
            <span v-for="u in row.units" :key="u.unit_id" :class="{ off: !u.participate }">
              {{ shortName(u.unit_id) }} <b class="num">{{ u.valve_pct.toFixed(0) }}%</b>
              <i class="num">{{ u.flow_tph?.toFixed(1) ?? '—' }} t/h</i>
            </span>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="记录时间" width="150">
        <template #default="{ row }">{{ row.created_at.slice(5, 16).replace('T', ' ') }}</template>
      </el-table-column>
      <el-table-column label="二次流量 t/h" width="140">
        <template #default="{ row }"><span class="num">{{ row.total_flow_tph }}</span> <span class="muted">全开 {{ row.open_flow_tph }}</span></template>
      </el-table-column>
      <el-table-column label="标准差" width="80">
        <template #default="{ row }"><span class="num">{{ row.std_c?.toFixed(2) }}℃</span></template>
      </el-table-column>
      <el-table-column label="当时工况" min-width="170">
        <template #default="{ row }">供温 {{ row.ts2_c }}℃ · 室外 {{ row.tout_c }}℃ · {{ row.pump_freq }}Hz</template>
      </el-table-column>
      <el-table-column label="来源" min-width="150">
        <template #default="{ row }">{{ row.note }}<span class="muted"> · {{ row.created_by }}</span></template>
      </el-table-column>
      <el-table-column label="与当前流量" min-width="200">
        <template #default="{ row }">
          <el-tag size="small" :type="row.similarity.similar ? 'success' : 'warning'">
            {{ row.similarity.similar ? '相近' : '差异大' }} {{ row.similarity.diff_pct > 0 ? '+' : '' }}{{ row.similarity.diff_pct }}%
          </el-tag>
          <span class="muted"> 对{{ row.similarity.ref_kind }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="canOperate" label="" width="96" fixed="right">
        <template #default="{ row }">
          <el-button size="small" type="primary" plain @click="emit('apply', row)">套用开度</el-button>
        </template>
      </el-table-column>
    </el-table>
  </div>

  <div class="panel">
    <div class="panel-title">调节记录 <span class="sub">仅列出阀位有变化的单元，最新在前</span></div>
    <el-table :data="actions" size="small" max-height="380" empty-text="本次过程还没有阀位变化">
      <el-table-column label="周期" prop="cycle_no" width="60" />
      <el-table-column label="运行时长" width="110">
        <template #default="{ row }">{{ duration(row.t_min) }}</template>
      </el-table-column>
      <el-table-column label="单元" width="100">
        <template #default="{ row }">{{ shortName(row.unit_id) }}</template>
      </el-table-column>
      <el-table-column label="开度" width="120">
        <template #default="{ row }"><span class="num">{{ row.valve_from }}% → {{ row.valve_to }}%</span></template>
      </el-table-column>
      <el-table-column label="理由" min-width="220" prop="reason" />
      <el-table-column label="状态" width="90">
        <template #default="{ row }">{{ STATUS[row.status] ?? row.status }}</template>
      </el-table-column>
    </el-table>
  </div>

  <div class="panel">
    <div class="panel-title">历史过程 <span class="sub">点“回看”可重放任一次过程的曲线与周期</span></div>
    <el-table :data="runs" size="small" empty-text="该站还没有做过二网平衡">
      <el-table-column label="开始时间" width="150">
        <template #default="{ row }">{{ row.started_at.slice(5, 16).replace('T', ' ') }}</template>
      </el-table-column>
      <el-table-column label="发起人" width="120" prop="started_by" />
      <el-table-column label="状态" width="90">
        <template #default="{ row }">{{ STATUS_TEXT[row.status as BalanceStatus] }}</template>
      </el-table-column>
      <el-table-column label="运行时长（仿真）" width="140">
        <template #default="{ row }">{{ duration(row.elapsed_min) }}</template>
      </el-table-column>
      <el-table-column label="周期数" width="80" prop="cycle_no" />
      <el-table-column label="达稳态用时" width="120">
        <template #default="{ row }">{{ row.stable_at_min == null ? '—' : duration(row.stable_at_min) }}</template>
      </el-table-column>
      <el-table-column label="全开时标准差" width="110">
        <template #default="{ row }">{{ row.initial_std_c == null ? '—' : row.initial_std_c.toFixed(2) + '℃' }}</template>
      </el-table-column>
      <el-table-column label="启动方式" min-width="110">
        <template #default="{ row }">{{ row.source_snapshot_id ? '套用稳态记录' : '全开观察' }}</template>
      </el-table-column>
      <el-table-column label="" width="70">
        <template #default="{ row }">
          <el-button link type="primary" size="small" @click="emit('view', row.run_id)">回看</el-button>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<script setup lang="ts">
import { STATUS_TEXT, duration, shortName, type BalanceRun, type BalanceStatus, type Snapshot } from './types'

defineProps<{ snapshots: Snapshot[]; actions: any[]; runs: BalanceRun[]; canOperate: boolean; canRecord: boolean }>()
const emit = defineEmits<{ (e: 'apply', s: Snapshot): void; (e: 'record'): void; (e: 'view', runId: string): void }>()

const STATUS: Record<string, string> = { executed: '已下发', proposed: '待确认', rejected: '已忽略', expired: '已过期' }
</script>

<style scoped>
.openings { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 4px 16px; padding: 4px 48px; font-size: 12px; }
.openings i { font-style: normal; color: var(--muted); margin-left: 6px; }
.openings .off { opacity: 0.55; }
</style>
