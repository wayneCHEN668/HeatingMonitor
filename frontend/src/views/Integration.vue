<template>
  <div class="page">
    <div class="panel intro">
      <div class="panel-title">
        <span>接入管理 <span class="sub">现场采集网关、标准点表、网关指令回执</span></span>
        <el-tag :type="mode === 'scada' ? 'success' : 'warning'" effect="dark">{{ mode === 'scada' ? 'SCADA 接入模式' : '仿真模式' }}</el-tag>
      </div>
      <p v-if="mode === 'scada'">平台数据来自现场网关：网关按《SCADA 对接指南》推送实时值与心跳，调控指令经 Ed25519 签名下发，
        网关写入 PLC 后回读确认。点表版本 <b>{{ version }}</b>，修改点位后网关在下次心跳时拿到新版本。</p>
      <p v-else>当前用内置仿真器生成数据（<code>HEATNET_SOURCE=sim</code>）。点表和网关登记已就绪，可以先在这里核对点位映射、签发网关令牌；
        切换到 <code>HEATNET_SOURCE=scada</code> 并启动网关（或 <code>python -m gateway_sim</code> 模拟网关）后数据即改由现场采集。</p>
    </div>

    <el-tabs v-model="tab" class="panel">
      <el-tab-pane label="采集网关" name="gw">
        <el-table :data="gateways" size="small" data-guide="gw-table" v-loading="!gwLoaded">
          <el-table-column label="网关" min-width="200">
            <template #default="{ row }"><b>{{ row.gateway_id }}</b><div class="muted">{{ row.name }}</div></template>
          </el-table-column>
          <el-table-column label="状态" width="80">
            <template #default="{ row }"><el-tag size="small" :type="row.online ? 'success' : 'danger'">{{ row.online ? '在线' : '离线' }}</el-tag></template>
          </el-table-column>
          <el-table-column label="最后心跳" width="150"><template #default="{ row }">{{ fmtTime(row.last_heartbeat) }}</template></el-table-column>
          <el-table-column label="点位 / 新鲜 / 完整率" width="150">
            <template #default="{ row }">{{ row.points }} / {{ row.fresh_points }} / {{ row.completeness ?? '-' }}%</template>
          </el-table-column>
          <el-table-column label="下发方式" min-width="170">
            <template #default="{ row }">
              <span v-if="row.push_url">推送 <code>{{ row.push_url }}</code></span><span v-else class="muted">拉取（网关轮询待执行指令）</span>
            </template>
          </el-table-column>
          <el-table-column label="待执行" width="70" prop="commands_pending" />
          <el-table-column label="令牌" width="150">
            <template #default="{ row }">
              <span v-if="row.token">到期 {{ fmtTime(row.token.expires_at) }}</span><span v-else class="muted">未签发</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="150" fixed="right">
            <template #default="{ row, $index }">
              <span :data-guide="$index === 0 ? 'gw-token' : undefined">
                <el-button size="small" link type="primary" :disabled="!canManage" @click="issueToken(row)">签发令牌</el-button>
              </span>
              <el-button size="small" link :disabled="!canManage" @click="editPush(row)">下发方式</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="linkRows.length" class="links">
          <div class="sub-title">现场链路</div>
          <el-tag v-for="l in linkRows" :key="l.key" size="small" :type="l.ok ? 'success' : 'danger'" effect="plain" class="link">{{ l.text }}</el-tag>
        </div>
        <el-collapse class="pk">
          <el-collapse-item title="指令验签公钥（交给网关厂商配置）" name="pk">
            <el-button size="small" @click="loadPk">获取公钥</el-button>
            <pre v-if="publicKey" class="mono">{{ publicKey }}</pre>
          </el-collapse-item>
        </el-collapse>
      </el-tab-pane>

      <el-tab-pane label="点表" name="points">
        <div class="toolbar" data-guide="gw-points">
          <el-select v-model="pf.gateway_id" clearable placeholder="网关" size="small" style="width: 140px" @change="loadPoints">
            <el-option v-for="g in gateways" :key="g.gateway_id" :value="g.gateway_id" :label="g.gateway_id" />
          </el-select>
          <el-select v-model="pf.object_id" clearable filterable placeholder="对象" size="small" style="width: 180px" @change="loadPoints">
            <el-option v-for="o in objects" :key="o.id" :value="o.id" :label="`${o.id} ${o.name}`" />
          </el-select>
          <el-input v-model="pf.q" placeholder="搜索标签/现场地址/描述" size="small" clearable style="width: 220px" @keyup.enter="loadPoints" @clear="loadPoints" />
          <el-button size="small" @click="loadPoints">查询</el-button>
          <span class="muted">{{ points.length }} 个点位</span>
        </div>
        <el-table :data="pagedPoints" size="small" max-height="520" v-loading="ptLoading">
          <el-table-column prop="tag" label="标准标签" width="170" />
          <el-table-column prop="description" label="描述" min-width="150" />
          <el-table-column prop="field_tag" label="现场地址" width="170" />
          <el-table-column label="单位/系数" width="130"><template #default="{ row }">{{ row.unit }} ×{{ row.scale }}{{ row.offset ? ` ${row.offset > 0 ? '+' : ''}${row.offset}` : '' }}</template></el-table-column>
          <el-table-column label="量程" width="130"><template #default="{ row }">{{ row.range_lo }} ~ {{ row.range_hi }}</template></el-table-column>
          <el-table-column label="读写" width="60"><template #default="{ row }"><el-tag size="small" :type="row.rw === 'rw' ? 'warning' : 'info'">{{ row.rw }}</el-tag></template></el-table-column>
          <el-table-column label="最新值" width="150">
            <template #default="{ row }">
              <template v-if="row.latest"><span :class="{ bad: row.latest.quality !== 'good' }">{{ row.latest.value }}</span> <span class="muted">{{ row.latest.quality }}</span></template>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="确认" width="60"><template #default="{ row }"><el-icon v-if="row.confirmed" color="#22c55e"><Check /></el-icon></template></el-table-column>
          <el-table-column label="操作" width="110">
            <template #default="{ row }">
              <el-button size="small" link type="primary" :disabled="!canManage" @click="editPoint(row)">编辑</el-button>
              <el-button size="small" link @click="showRaw(row)">原始值</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination v-if="points.length > pageSize" v-model:current-page="page" :page-size="pageSize" :total="points.length" layout="prev, pager, next" small class="pager" />
      </el-tab-pane>

      <el-tab-pane label="网关指令" name="cmds">
        <div class="toolbar"><el-button size="small" @click="loadCmds">刷新</el-button><span class="muted">平台下发到网关的写值指令及其回执（签名字段不展示）</span></div>
        <el-table :data="cmds" size="small" max-height="560">
          <el-table-column prop="command_id" label="网关指令" width="170" />
          <el-table-column prop="gateway_id" label="网关" width="90" />
          <el-table-column label="站点 / 平台指令" width="170"><template #default="{ row }">{{ row.station_id }} · {{ row.control_command_id ?? "-" }}<div class="muted">{{ row.kind === "rollback" ? "回退" : "执行" }}</div></template></el-table-column>
          <el-table-column label="写值" min-width="200">
            <template #default="{ row }"><code v-for="w in row.writes" :key="w.tag" class="w">{{ w.tag }}={{ fmtVal(w.value) }}</code></template>
          </el-table-column>
          <el-table-column label="状态" width="100"><template #default="{ row }"><el-tag size="small" :type="gcType(row.status)">{{ GC_STATUS[row.status] ?? row.status }}</el-tag></template></el-table-column>
          <el-table-column label="下发" width="160"><template #default="{ row }">{{ fmtTime(row.issued_at) }}</template></el-table-column>
          <el-table-column label="说明" min-width="180"><template #default="{ row }">{{ row.reason ?? '' }}<span v-if="row.readback" class="muted"> 回读 {{ Object.entries(row.readback).map(([k, v]) => `${k}=${fmtVal(v)}`).join(' ') }}</span></template></el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="点位映射助手" name="map">
        <p class="muted">把现场点表（每行：<code>现场地址,描述,单位</code>）粘贴进来，助手按关键词、单位族和量程给出到标准点位的映射建议；
          置信度不足或有歧义的点标为“需人工确认”。只有确认后才写入点表。</p>
        <div class="toolbar">
          <el-select v-model="mp.object_id" filterable placeholder="对象" size="small" style="width: 200px">
            <el-option v-for="o in objects" :key="o.id" :value="o.id" :label="`${o.id} ${o.name}`" />
          </el-select>
          <el-button size="small" @click="mp.csv = SAMPLE_CSV">填入示例</el-button>
          <el-button size="small" type="primary" :disabled="!mp.object_id || !mp.csv.trim()" @click="suggest">生成建议</el-button>
        </div>
        <el-input v-model="mp.csv" type="textarea" :rows="6" placeholder="ST07_PLC.AI_001,一次供水温度,℃" class="csv" />
        <template v-if="mapRes">
          <el-alert :title="mapSummary" :type="mapRes.summary.missing_required.length ? 'warning' : 'success'" :closable="false" show-icon class="gap" />
          <el-table :data="mapRes.points" size="small" class="gap" @selection-change="(s: any[]) => (mapSel = s)">
            <el-table-column type="selection" width="40" :selectable="(r: any) => !!r.suggestion" />
            <el-table-column prop="field_tag" label="现场地址" width="150" />
            <el-table-column prop="description" label="描述" min-width="130" />
            <el-table-column prop="unit" label="单位" width="70" />
            <el-table-column label="建议标准点位" min-width="180">
              <template #default="{ row }">
                <el-select v-model="row.suggestion.metric" size="small" style="width: 170px" @change="(m: string) => pickAlt(row, m)">
                  <el-option :value="row.suggestion.metric" :label="row.suggestion.label" />
                  <el-option v-for="a in row.alternatives" :key="a.metric" :value="a.metric" :label="a.label" />
                </el-select>
              </template>
            </el-table-column>
            <el-table-column label="系数" width="80"><template #default="{ row }">×{{ row.suggestion.scale }}</template></el-table-column>
            <el-table-column label="置信度" width="80"><template #default="{ row }">{{ Math.round(row.suggestion.confidence * 100) }}%</template></el-table-column>
            <el-table-column label="结论" min-width="150">
              <template #default="{ row }"><el-tag size="small" :type="row.status === 'auto' ? 'success' : 'warning'">{{ row.status === 'auto' ? '自动匹配' : '需人工确认' }}</el-tag>
                <span class="muted"> {{ row.reasons.join('；') }}</span></template>
            </el-table-column>
          </el-table>
          <div class="toolbar gap">
            <el-button type="primary" size="small" :disabled="!canManage || !mapSel.length" @click="confirmMap">确认选中的 {{ mapSel.length }} 个映射</el-button>
            <span class="muted">{{ mapRes.method }}</span>
          </div>
        </template>
      </el-tab-pane>

      <el-tab-pane label="数据质量" name="quality">
        <div class="toolbar">
          <el-select v-model="qf.object_id" filterable size="small" style="width: 200px">
            <el-option v-for="o in objects" :key="o.id" :value="o.id" :label="`${o.id} ${o.name}`" />
          </el-select>
          <el-select v-model="qf.days" size="small" style="width: 100px"><el-option v-for="d in [1, 3, 7, 14, 30]" :key="d" :value="d" :label="`近 ${d} 天`" /></el-select>
          <el-button size="small" type="primary" @click="loadQuality">检查</el-button>
        </div>
        <template v-if="quality">
          <div class="qhead">
            <div class="score" :class="quality.score >= 85 ? 'ok' : quality.score >= 60 ? 'mid' : 'bad'">{{ quality.score }}</div>
            <div><b>{{ quality.grade }}</b><div class="muted">应有 {{ quality.expected_hours }} 个小时样本</div></div>
            <ul class="issues"><li v-for="(i, k) in quality.issues" :key="k">{{ i.text }}</li><li v-if="!quality.issues.length" class="muted">未发现问题</li></ul>
          </div>
          <el-table :data="quality.metrics" size="small">
            <el-table-column prop="label" label="指标" min-width="140" />
            <el-table-column label="完整率" width="100"><template #default="{ row }"><span :class="{ bad: row.completeness < 95 }">{{ row.completeness }}%</span></template></el-table-column>
            <el-table-column label="最长不变(h)" width="110"><template #default="{ row }"><span :class="{ bad: row.flatline_h >= 6 }">{{ row.flatline_h }}</span></template></el-table-column>
            <el-table-column prop="jumps" label="跳变" width="80" />
            <el-table-column prop="out_of_range" label="越量程" width="80" />
          </el-table>
        </template>
      </el-tab-pane>
    </el-tabs>

    <el-dialog v-model="tokenDlg.show" title="网关令牌（只显示这一次）" width="560px">
      <el-alert type="warning" :closable="false" title="请立即复制并配置到网关；关闭后无法再次查看。该网关此前的令牌已作废。" />
      <pre class="mono token">{{ tokenDlg.token }}</pre>
      <div class="muted">网关 {{ tokenDlg.gateway }}，到期 {{ fmtTime(tokenDlg.expires) }}</div>
      <template #footer><el-button @click="copy(tokenDlg.token)">复制</el-button><el-button type="primary" @click="tokenDlg.show = false">我已保存</el-button></template>
    </el-dialog>

    <el-dialog v-model="ptDlg.show" :title="`编辑点位 ${ptDlg.tag}`" width="480px">
      <el-form label-width="90px" size="small">
        <el-form-item label="现场地址"><el-input v-model="ptDlg.field_tag" /></el-form-item>
        <el-form-item label="系数"><el-input-number v-model="ptDlg.scale" :step="0.001" :precision="6" /></el-form-item>
        <el-form-item label="偏移"><el-input-number v-model="ptDlg.offset" :step="0.1" /></el-form-item>
        <el-form-item label="量程下限"><el-input-number v-model="ptDlg.range_lo" /></el-form-item>
        <el-form-item label="量程上限"><el-input-number v-model="ptDlg.range_hi" /></el-form-item>
        <el-form-item label="描述"><el-input v-model="ptDlg.description" /></el-form-item>
      </el-form>
      <div class="muted">工程值 = 现场原始值 × 系数 + 偏移；超出量程的值入库但质量标为 uncertain。</div>
      <template #footer><el-button @click="ptDlg.show = false">取消</el-button><el-button type="primary" @click="savePoint">保存</el-button></template>
    </el-dialog>

    <el-dialog v-model="rawDlg.show" :title="`原始采集值 ${rawDlg.tag}（近 ${rawDlg.minutes} 分钟）`" width="760px">
      <el-radio-group v-model="rawDlg.minutes" size="small" @change="loadRaw">
        <el-radio-button v-for="m in [60, 360, 1440]" :key="m" :value="m">{{ m >= 1440 ? '24 小时' : `${m / 60} 小时` }}</el-radio-button>
      </el-radio-group>
      <EChart v-if="rawDlg.rows.length" :option="rawOpt" height="300px" />
      <EmptyState v-else :title="mode === 'scada' ? '这段时间没有收到该点位的数据' : '仿真模式下没有原始采集值'"
                  :hint="mode === 'scada' ? '换一个更长的时间范围，或到“采集网关”检查网关是否在线。' : '仿真器不写原始采集表（ts_raw）；切换到 scada 模式并启动网关后这里才有数据。'" />
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import EmptyState from '@/components/EmptyState.vue'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Check } from '@element-plus/icons-vue'
import type { EChartsOption } from 'echarts'
import EChart from '@/components/EChart.vue'
import { api, getData, qs } from '@/api/http'
import { useAuth } from '@/stores/auth'
import { useRealtime } from '@/stores/realtime'

const route = useRoute()
const auth = useAuth()
const rt = useRealtime()
const canManage = computed(() => auth.has('gateway:manage'))
const tab = ref(String(route.query.tab || 'gw'))

const objects = computed(() => [...(rt.meta?.sources ?? []), ...(rt.meta?.stations ?? [])].map((o: any) => ({ id: o.id, name: o.name })))
const fmtTime = (s?: string | null) => (s ? s.replace('T', ' ').slice(0, 19) : '—')
const fmtVal = (v: unknown) => (Array.isArray(v) ? `[${v.join(',')}]` : String(v))
const copy = async (s: string) => {
  try {
    await navigator.clipboard.writeText(s)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('浏览器不允许访问剪贴板，请手动选择复制')
  }
}

/* ---------- 网关 ---------- */
const mode = ref<'sim' | 'scada'>('sim')
const version = ref(0)
const gateways = ref<any[]>([])
const gwLoaded = ref(false)
const publicKey = ref('')
const linkRows = computed(() =>
  gateways.value.flatMap((g) => (g.links ?? []).map((l: any) => ({
    key: `${g.gateway_id}-${l.object_id}`, ok: l.online !== false,
    text: `${l.object_id} ${l.online === false ? '通讯中断' : '在线'}${l.remote === false ? ' · 就地控制' : ''}`,
  }))),
)
async function loadGateways() {
  const d = await getData<any>('/api/gateways')
  mode.value = d.mode
  version.value = d.point_map_version
  gateways.value = d.gateways
  gwLoaded.value = true
}
const tokenDlg = reactive({ show: false, token: '', gateway: '', expires: '' })
async function issueToken(g: any) {
  try {
    await ElMessageBox.confirm(`为 ${g.gateway_id} 签发新令牌？该网关现有令牌会立即作废，需要同步更新网关配置。`, '签发网关令牌', { type: 'warning' })
  } catch {
    return
  }
  try {
    const r = await api.post<any>(`/api/gateways/${g.gateway_id}/token`)
    Object.assign(tokenDlg, { show: true, token: r.data.token, gateway: g.gateway_id, expires: r.data.record.expires_at })
    loadGateways()
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
async function editPush(g: any) {
  let value: string
  try {
    ;({ value } = await ElMessageBox.prompt('网关的指令接收地址（留空 = 拉取模式，网关轮询 /api/ingest/commands/pending）', `${g.gateway_id} 下发方式`, {
      inputValue: g.push_url ?? '', inputPlaceholder: 'http://10.0.1.20:8110',
    }))
  } catch {
    return
  }
  try {
    ElMessage.success((await api.patch<any>(`/api/gateways/${g.gateway_id}`, { push_url: value || null })).summary)
    loadGateways()
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
async function loadPk() {
  publicKey.value = (await getData<any>('/api/ingest/public-key')).public_key
}

/* ---------- 点表 ---------- */
const pf = reactive({ gateway_id: '', object_id: '', q: '' })
const points = ref<any[]>([])
const ptLoading = ref(false)
const page = ref(1)
const pageSize = 50
const pagedPoints = computed(() => points.value.slice((page.value - 1) * pageSize, page.value * pageSize))
async function loadPoints() {
  ptLoading.value = true
  try {
    points.value = await getData<any[]>(`/api/points${qs({ gateway_id: pf.gateway_id || undefined, object_id: pf.object_id || undefined, q: pf.q || undefined })}`)
    page.value = 1
  } finally {
    ptLoading.value = false
  }
}
const ptDlg = reactive({ show: false, tag: '', field_tag: '', scale: 1, offset: 0, range_lo: 0, range_hi: 0, description: '' })
function editPoint(p: any) {
  Object.assign(ptDlg, { show: true, tag: p.tag, field_tag: p.field_tag ?? '', scale: p.scale, offset: p.offset, range_lo: p.range_lo, range_hi: p.range_hi, description: p.description ?? '' })
}
async function savePoint() {
  try {
    const { show: _s, tag, ...body } = ptDlg
    ElMessage.success((await api.patch<any>(`/api/points/${tag}`, body)).summary)
    ptDlg.show = false
    loadPoints()
    loadGateways()
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
const rawDlg = reactive({ show: false, tag: '', minutes: 60, rows: [] as any[] })
async function loadRaw() {
  rawDlg.rows = await getData<any[]>(`/api/points/${rawDlg.tag}/raw?minutes=${rawDlg.minutes}`)
}
function showRaw(p: any) {
  Object.assign(rawDlg, { show: true, tag: p.tag, rows: [] })
  loadRaw()
}
const rawOpt = computed<EChartsOption>(() => ({
  xAxis: { type: 'time' },
  yAxis: { type: 'value', scale: true },
  series: [
    { name: '值', type: 'line', showSymbol: false, data: rawDlg.rows.filter((r) => r.value != null).map((r) => [r.ts, r.value]) },
    { name: '非 good 质量', type: 'scatter', symbolSize: 6, itemStyle: { color: '#ff6b4a' },
      data: rawDlg.rows.filter((r) => r.value != null && r.quality !== 'good').map((r) => [r.ts, r.value]) },
  ],
}))

/* ---------- 网关指令 ---------- */
const GC_STATUS: Record<string, string> = {
  issued: '已下发', push_failed: '推送失败待拉取', accepted: '网关已接收', written: '已写入', confirmed: '回读确认', rejected: '网关拒绝', failed: '失败', expired: '已过期', timeout: '确认超时',
}
const gcType = (s: string) => (s === 'confirmed' ? 'success' : ['rejected', 'failed', 'expired', 'timeout'].includes(s) ? 'danger' : 'warning')
const cmds = ref<any[]>([])
async function loadCmds() {
  cmds.value = await getData<any[]>('/api/gateway-commands')
}

/* ---------- 映射助手 ---------- */
const SAMPLE_CSV = `PLC1.AI_001,一次供水温度,℃
PLC1.AI_002,一次回水温度,℃
PLC1.AI_003,一次供水压力,kPa
PLC1.AI_004,一次回水压力,kPa
PLC1.AI_005,一次瞬时流量,m3/h
PLC1.AI_006,二次供水温度,℃
PLC1.AI_007,ret temp sec,degC
PLC1.AI_008,电动调节阀开度反馈,%
PLC1.AI_009,1#循环泵频率,Hz
PLC1.DI_001,远程/就地,`
const mp = reactive({ object_id: 'ST07', csv: '' })
const mapRes = ref<any>(null)
const mapSel = ref<any[]>([])
const mapSummary = computed(() => {
  const s = mapRes.value?.summary
  if (!s) return ''
  return `${s.total} 个原始点：自动匹配 ${s.auto} 个，需人工确认 ${s.review} 个` + (s.missing_required.length ? `；该对象仍缺必需点 ${s.missing_required.join('、')}` : '')
})
async function suggest() {
  const pts = mp.csv.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).map((l) => {
    const [field_tag, description = '', unit = ''] = l.split(/[,，\t]/).map((x) => x.trim())
    return { field_tag, description, unit }
  })
  try {
    mapRes.value = (await api.post<any>('/api/onboard/map-points', { object_id: mp.object_id, points: pts })).data
    mapSel.value = []
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
function pickAlt(row: any, metric: string) {
  const alt = row.alternatives.find((a: any) => a.metric === metric)
  if (!alt) return
  row.alternatives = [{ metric: row.suggestion.metric, label: row.suggestion.label, score: row.suggestion.confidence },
    ...row.alternatives.filter((a: any) => a.metric !== metric)]
  row.suggestion = { ...row.suggestion, metric, label: alt.label, tag: `${mp.object_id}.${metric}`, confidence: alt.score }
}
async function confirmMap() {
  const items = mapSel.value.map((r) => ({ tag: r.suggestion.tag, field_tag: r.field_tag, scale: r.suggestion.scale, offset: r.suggestion.offset }))
  const tags = items.map((i) => i.tag)
  if (new Set(tags).size !== tags.length) return ElMessage.error('有多个现场点映射到了同一个标准点位，请先调整')
  try {
    ElMessage.success((await api.post<any>('/api/onboard/map-points/confirm', { items })).summary)
    loadPoints()
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}

/* ---------- 数据质量 ---------- */
const qf = reactive({ object_id: 'ST07', days: 7 })
const quality = ref<any>(null)
async function loadQuality() {
  try {
    quality.value = await getData<any>(`/api/onboard/quality/${qf.object_id}?days=${qf.days}`)
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}

watch(tab, (t) => {
  if (t === 'points' && !points.value.length) loadPoints()
  if (t === 'cmds') loadCmds()
  if (t === 'quality' && !quality.value) loadQuality()
})
onMounted(async () => {
  await rt.loadMeta()
  loadGateways()
  if (tab.value !== 'gw') {
    if (tab.value === 'points') loadPoints()
    if (tab.value === 'cmds') loadCmds()
    if (tab.value === 'quality') loadQuality()
  }
})
</script>

<style scoped>
.intro p { margin: 6px 0 0; line-height: 1.7; color: var(--el-text-color-regular); }
.toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.bad { color: #ff6b4a; }
.links { margin-top: 12px; }
.link { margin: 2px 6px 2px 0; }
.sub-title { font-size: 13px; margin-bottom: 6px; }
.pk { margin-top: 12px; }
.mono { font-family: ui-monospace, Menlo, monospace; font-size: 12px; white-space: pre-wrap; word-break: break-all; background: rgba(0, 0, 0, 0.25); padding: 8px; border-radius: 4px; }
.token { margin: 12px 0 6px; }
.w { margin-right: 6px; font-size: 12px; }
.pager { margin-top: 8px; }
.csv :deep(textarea) { font-family: ui-monospace, Menlo, monospace; }
.gap { margin-top: 10px; }
.qhead { display: flex; gap: 16px; align-items: center; margin-bottom: 12px; }
.score { font-size: 34px; font-weight: 700; width: 70px; text-align: center; }
.score.ok { color: #22c55e; } .score.mid { color: #f5a524; } .score.bad { color: #ff6b4a; }
.issues { margin: 0; padding-left: 18px; font-size: 13px; }
</style>
