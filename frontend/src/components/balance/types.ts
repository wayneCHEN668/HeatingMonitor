export type BalanceStatus = 'idle' | 'observing' | 'adjusting' | 'stable' | 'paused' | 'stopped'
export type ActionKind = 'open' | 'close' | 'hold' | 'anchor' | 'excluded'

export interface BalanceSettings {
  interval_min: number
  observe_h: number
  std_target_c: number
  deadband_c: number
  gain_pct_per_c: number
  max_step_pct: number
  min_open_pct: number
  stable_cycles: number
  mode: 'auto' | 'advisory'
}

export interface BalanceRun {
  run_id: string
  station_id: string
  status: BalanceStatus
  resume_status?: BalanceStatus
  pause_reason: string
  started_at: string
  started_by: string
  ended_at?: string
  virtual_ts: string
  elapsed_min: number
  observe_min: number
  next_cycle_min: number
  cycle_no: number
  speed: number
  worst_unit_id: string | null
  pending_cycle: number | null
  stable_at_min: number | null
  initial_std_c?: number
  initial_room_std_c?: number
  open_flow_tph?: number
  source_snapshot_id: string | null
}

export interface BalanceUnit {
  unit_id: string
  name: string
  building_id: string
  area_m2: number
  households: number
  participate: boolean
  offset_c: number
  valve_pct: number
  tg_c: number | null
  tr_c: number | null
  flow_tph: number | null
  heat_kw: number | null
  design_flow_tph: number
  quality: string
  dev_c: number | null
  target_c: number | null
  is_worst: boolean
  room_sim_c: number
  last_action: null | { action: ActionKind; reason: string; valve_from: number; valve_to: number; status: string; t_min: number }
}

export interface PendingAction {
  unit_id: string
  name: string
  cycle_no: number
  dev_c: number
  valve_from: number
  valve_to: number
  reason: string
}

export interface BalanceState {
  suggest_worst: { unit_id: string; name: string; current: string; gap_c: number } | null
  station_id: string
  name: string
  simulated: boolean
  status: BalanceStatus
  status_text: string
  conditions: { online: boolean; ts2_c: number; tout_c: number; pump_freq: number }
  settings: BalanceSettings
  ranges: Record<string, [number, number]>
  run: BalanceRun | null
  units: BalanceUnit[]
  summary: {
    mean_c: number | null
    std_c: number | null
    max_dev_c: number | null
    std_target_c: number
    n_units: number
    n_participating: number
    n_valid: number
    total_flow_tph: number
    open_flow_tph: number | null
    room_std_sim_c: number | null
    worst: null | { unit_id: string; name: string; tr_c: number }
  }
  last_cycle: null | { cycle_no: number; n_open: number; n_close: number; note: string; state: string }
  pending: PendingAction[]
}

export interface CycleAction {
  tr_c: number | null
  dev_c: number | null
  valve_from: number
  valve_to: number
  action: ActionKind
  reason: string
  status: string
}

export interface BalanceCycle {
  cycle_no: number
  t_min: number
  phase: BalanceStatus
  mean_c: number
  std_c: number
  total_flow_tph: number
  n_open: number
  n_close: number
  state: string
  note: string
  actions: Record<string, CycleAction>
}

export interface BalanceHistory {
  run: BalanceRun | null
  t: number[]
  mean: (number | null)[]
  std: (number | null)[]
  units: {
    unit_id: string
    name: string
    worst: boolean
    abnormal: boolean
    participate: boolean
    offset: number[]
    tr: (number | null)[]
    valve: (number | null)[]
  }[]
  cycles: BalanceCycle[]
}

export interface Snapshot {
  snapshot_id: string
  run_id: string
  created_at: string
  created_by: string
  total_flow_tph: number
  open_flow_tph: number
  ts2_c: number
  tout_c: number
  pump_freq: number
  std_c: number
  note: string
  worst_unit_id: string
  units: { unit_id: string; name: string; valve_pct: number; flow_tph: number | null; tr_c: number | null; participate: boolean }[]
  similarity: { current_flow_tph: number; ref_flow_tph: number; ref_kind: string; diff_pct: number; similar: boolean; tolerance_pct: number }
}

export interface StationOverview {
  station_id: string
  name: string
  n_units: number
  n_participating: number
  status: BalanceStatus
  std_c: number | null
  std_target_c: number
  cycle_no: number | null
}

export const STATUS_TEXT: Record<BalanceStatus, string> = {
  idle: '未启动',
  observing: '全开观察',
  adjusting: '自动调节',
  stable: '稳态',
  paused: '已暂停',
  stopped: '已停止',
}

export const STATUS_TAG: Record<BalanceStatus, 'info' | 'warning' | 'primary' | 'success' | 'danger'> = {
  idle: 'info',
  observing: 'warning',
  adjusting: 'primary',
  stable: 'success',
  paused: 'danger',
  stopped: 'info',
}

/** 经 dataviz 校验脚本在深色面板上验证过的配色；最不利点另加 ★，不只靠颜色区分 */
export const COLOR = {
  cold: '#3987e5', // 回温偏低 → 开大
  hot: '#e34948', // 回温偏高 → 关小
  worst: '#199e70',
  hold: '#5a6885',
  mean: '#e8eefb',
  other: 'rgba(135,151,179,0.38)',
  neutral: '#2b3650',
}

/** "ST02-B03-U1" → "3栋1单元" */
export function shortName(unitId: string) {
  const m = unitId.match(/-B(\d+)-U(\d+)$/)
  return m ? `${Number(m[1])}栋${Number(m[2])}单元` : unitId
}

export const hours = (min: number) => Math.round((min / 60) * 100) / 100

export function duration(min: number) {
  const h = Math.floor(min / 60)
  const m = Math.round(min % 60)
  return h ? `${h} 小时${m ? ` ${m} 分` : ''}` : `${m} 分钟`
}
