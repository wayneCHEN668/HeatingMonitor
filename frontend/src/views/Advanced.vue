<template>
  <div class="page">
    <el-tabs v-model="tab" class="panel">
      <!-- ============ 水力失调 ============ -->
      <el-tab-pane v-if="hasAi" label="水力失调" name="hydraulic">
        <div class="toolbar">
          <SourcePick v-model="hy.source_id" />
          <el-select v-model="hy.hours" size="small" style="width: 110px"><el-option v-for="h in [12, 24, 72, 168]" :key="h" :value="h" :label="`近 ${h} 小时`" /></el-select>
          <el-button size="small" type="primary" :loading="busy.hydraulic" @click="run('hydraulic')">分析</el-button>
        </div>
        <template v-if="res.hydraulic">
          <Findings :items="res.hydraulic.findings" :method="res.hydraulic.method" />
          <div class="grid2">
            <EChart :option="hyOpt" height="300px" />
            <div class="facts">
              <div>失调度范围 <b>{{ res.hydraulic.network.x_min }} ~ {{ res.hydraulic.network.x_max }}</b></div>
              <div>标准差 <b>{{ res.hydraulic.network.std }}</b></div>
              <div>与距离的 Spearman ρ <b>{{ res.hydraulic.network.spearman_rho_distance }}</b>（p={{ res.hydraulic.network.p_value }}）</div>
              <div class="muted">ρ 显著为负表示“远端欠流、近端过流”的典型失调形态；不显著时多为个别站阀门或设定问题。</div>
            </div>
          </div>
          <el-table :data="res.hydraulic.stations" size="small">
            <el-table-column prop="name" label="站" width="120" />
            <el-table-column prop="distance_km" label="距离 km" width="80" />
            <el-table-column label="实际/所需流量 t/h" width="150"><template #default="{ row }">{{ row.g1_tph }} / {{ row.g1_required_tph }}</template></el-table-column>
            <el-table-column label="x" width="70"><template #default="{ row }"><b :class="xClass(row.x)">{{ row.x }}</b></template></el-table-column>
            <el-table-column prop="state" label="状态" width="70" />
            <el-table-column prop="valve_pct" label="阀位%" width="70" />
            <el-table-column prop="valve_saturated_h" label="阀饱和h" width="80" />
            <el-table-column prop="tin" label="室温" width="70" />
            <el-table-column prop="advice" label="建议" min-width="200" />
          </el-table>
        </template>
        <EmptyState v-else :title="busy.hydraulic ? '正在计算…' : '还没有结果'" :hint="busy.hydraulic ? '' : '调整条件后点“分析”。'" />
      </el-tab-pane>

      <!-- ============ 设备健康 ============ -->
      <el-tab-pane v-if="hasAi" label="设备健康" name="health">
        <div class="toolbar">
          <ScopePick v-model="he.scope" />
          <el-select v-model="he.days" size="small" style="width: 110px"><el-option v-for="d in [7, 14, 30, 60]" :key="d" :value="d" :label="`近 ${d} 天`" /></el-select>
          <el-button size="small" type="primary" :loading="busy.health" @click="run('health')">评估</el-button>
        </div>
        <template v-if="res.health">
          <Findings :method="res.health.method" />
          <el-table :data="res.health.stations" size="small">
            <el-table-column prop="name" label="站" width="120" />
            <el-table-column label="评分" width="90"><template #default="{ row }"><b :class="row.score >= 85 ? 'ok' : row.score >= 70 ? 'mid' : 'bad'">{{ row.score }}</b> {{ row.grade }}</template></el-table-column>
            <el-table-column label="换热 UA 比" width="100"><template #default="{ row }">{{ row.metrics.hx_ua_ratio ?? '-' }}</template></el-table-column>
            <el-table-column label="UA 30天趋势" width="110"><template #default="{ row }">{{ row.metrics.hx_ua_trend_pct_30d ?? '-' }}%</template></el-table-column>
            <el-table-column label="热平衡偏差" width="100"><template #default="{ row }">{{ pct(row.metrics.heat_balance_dev) }}</template></el-table-column>
            <el-table-column label="泵功率比" width="90"><template #default="{ row }">{{ row.metrics.pump_power_ratio ?? '-' }}</template></el-table-column>
            <el-table-column label="补水倍数" width="90"><template #default="{ row }">{{ row.metrics.makeup_ratio ?? '-' }}</template></el-table-column>
            <el-table-column label="问题" min-width="260">
              <template #default="{ row }">
                <div v-for="(i, k) in row.issues" :key="k"><el-tag size="small" :type="i.severity >= 2 ? 'danger' : 'warning'">{{ i.part }}</el-tag> {{ i.text }}</div>
                <span v-if="!row.issues.length" class="muted">无</span>
              </template>
            </el-table-column>
            <el-table-column width="90"><template #default="{ row }"><el-button v-if="row.issues.length" size="small" link type="primary" @click="toRootCause(row.station_id)">根因分析</el-button></template></el-table-column>
          </el-table>
        </template>
        <EmptyState v-else :title="busy.health ? '正在计算…' : '还没有结果'" :hint="busy.health ? '' : '调整条件后点“评估”。'" />
      </el-tab-pane>

      <!-- ============ 根因分析 ============ -->
      <el-tab-pane v-if="hasAi" label="根因分析" name="root">
        <div class="toolbar">
          <StationPick v-model="rc.sid" />
          <el-select v-model="rc.symptom" size="small" style="width: 150px">
            <el-option v-for="(v, k) in SYMPTOMS" :key="k" :value="k" :label="v" />
          </el-select>
          <el-button size="small" type="primary" :loading="busy.root" @click="run('root')">分析</el-button>
        </div>
        <template v-if="res.root">
          <el-alert :title="`${res.root.station_name}：${res.root.symptom_text}`" :description="res.root.note" type="info" :closable="false" show-icon />
          <div class="cur">
            <span v-for="(v, k) in res.root.current" :key="k"><span class="muted">{{ CUR_LABEL[k] ?? k }}</span> {{ v }}</span>
          </div>
          <el-table :data="res.root.hypotheses" size="small">
            <el-table-column prop="cause" label="候选原因" width="160" />
            <el-table-column label="证据强度" width="140"><template #default="{ row }"><el-progress :percentage="Math.round(row.score * 100)" :stroke-width="10" /></template></el-table-column>
            <el-table-column label="证据" min-width="260"><template #default="{ row }"><div v-for="(e, k) in row.evidence" :key="k">· {{ e }}</div></template></el-table-column>
            <el-table-column prop="check" label="现场检查" min-width="220" />
          </el-table>
          <div v-if="res.root.similar_cases?.length" class="gap">
            <div class="sub-title">知识库相似案例</div>
            <div v-for="c in res.root.similar_cases" :key="c.case_id" class="case"><b>{{ c.case_id }} {{ c.title }}</b> — {{ c.cause }}</div>
          </div>
          <div class="muted gap">{{ res.root.method }}</div>
        </template>
        <EmptyState v-else :title="busy.root ? '正在计算…' : '还没有结果'" :hint="busy.root ? '' : '调整条件后点“分析”。'" />
      </el-tab-pane>

      <!-- ============ 室温达标 ============ -->
      <el-tab-pane v-if="hasAn" label="室温达标" name="compliance">
        <div class="toolbar">
          <ScopePick v-model="co.scope" />
          <el-select v-model="co.days" size="small" style="width: 110px"><el-option v-for="d in [3, 7, 14, 30]" :key="d" :value="d" :label="`近 ${d} 天`" /></el-select>
          <el-button size="small" type="primary" :loading="busy.compliance" @click="run('compliance')">分析</el-button>
        </div>
        <template v-if="res.compliance">
          <Findings :items="res.compliance.findings" :method="res.compliance.method" />
          <div class="grid2">
            <EChart :option="coOpt" height="260px" />
            <div class="facts">
              <div>{{ res.compliance.scope_name }}平均达标率 <b>{{ res.compliance.overall_compliance }}%</b></div>
              <div>欠热站时合计 <b>{{ res.compliance.under_hours_total }}</b> 小时</div>
            </div>
          </div>
          <el-table :data="res.compliance.stations" size="small">
            <el-table-column prop="name" label="站" width="120" />
            <el-table-column label="达标率" width="90"><template #default="{ row }"><b :class="row.compliance >= 95 ? 'ok' : row.compliance >= 80 ? 'mid' : 'bad'">{{ row.compliance }}%</b></template></el-table-column>
            <el-table-column prop="under_h" label="欠热h" width="80" />
            <el-table-column prop="severe_under_h" label="严重欠热h" width="90" />
            <el-table-column prop="over_h" label="过热h" width="80" />
            <el-table-column prop="mean" label="平均室温" width="90" />
            <el-table-column prop="min" label="最低" width="70" />
            <el-table-column label="受影响户(估)" width="110"><template #default="{ row }">{{ row.households_affected_est }} / {{ row.households }}</template></el-table-column>
          </el-table>
        </template>
        <EmptyState v-else :title="busy.compliance ? '正在计算…' : '还没有结果'" :hint="busy.compliance ? '' : '调整条件后点“分析”。'" />
      </el-tab-pane>

      <!-- ============ 对比分析 ============ -->
      <el-tab-pane v-if="hasAn" label="对比分析" name="compare">
        <div class="toolbar">
          <el-select v-model="cp.objects" multiple filterable collapse-tags size="small" placeholder="对象" style="width: 260px">
            <el-option v-for="o in allObjects" :key="o.id" :value="o.id" :label="`${o.id} ${o.name}`" />
          </el-select>
          <el-select v-model="cp.metrics" multiple size="small" style="width: 260px">
            <el-option v-for="(v, k) in CMP_METRICS" :key="k" :value="k" :label="v" />
          </el-select>
          <el-select v-model="cp.days" size="small" style="width: 100px"><el-option v-for="d in [3, 7, 14, 30]" :key="d" :value="d" :label="`近 ${d} 天`" /></el-select>
          <el-checkbox v-model="cp.periods" size="small">与基期对比</el-checkbox>
          <el-date-picker v-if="cp.periods" v-model="cp.base" type="daterange" size="small" value-format="YYYY-MM-DD" style="width: 240px" />
          <el-button size="small" type="primary" :loading="busy.compare" :disabled="!cp.objects.length" @click="run('compare')">对比</el-button>
        </div>
        <template v-if="res.compare">
          <el-table :data="res.compare.rows" size="small">
            <el-table-column prop="object_name" label="对象" width="140" />
            <el-table-column label="指标" width="160"><template #default="{ row }">{{ row.label }} <span class="muted">{{ row.unit }}</span></template></el-table-column>
            <template v-if="res.compare.mode === 'objects'">
              <el-table-column prop="value" label="值" width="100" />
              <el-table-column label="较均值" width="100"><template #default="{ row }">{{ signed(row.vs_mean_pct) }}%</template></el-table-column>
              <el-table-column label="排名" width="80"><template #default="{ row }">{{ row.rank }}/{{ row.of }}</template></el-table-column>
            </template>
            <template v-else>
              <el-table-column prop="current" label="本期" width="90" />
              <el-table-column prop="base" label="基期" width="90" />
              <el-table-column label="变化" width="140"><template #default="{ row }">{{ signed(row.diff) }}（{{ signed(row.diff_pct) }}%）</template></el-table-column>
              <el-table-column label="显著性" width="160"><template #default="{ row }"><el-tag size="small" :type="row.significant ? 'success' : 'info'">{{ row.significant ? '显著' : '不显著' }}</el-tag> p={{ row.p_value }}</template></el-table-column>
              <el-table-column label="天数" width="80"><template #default="{ row }">{{ row.n_days?.join(' / ') }}</template></el-table-column>
            </template>
          </el-table>
          <div class="muted gap">{{ res.compare.method }}</div>
        </template>
        <EmptyState v-else :title="busy.compare ? '正在计算…' : '还没有结果'" :hint="busy.compare ? '' : '调整条件后点“对比”。'" />
      </el-tab-pane>

      <!-- ============ 投诉预测 ============ -->
      <el-tab-pane v-if="hasAi" label="投诉预测" name="complaints">
        <div class="toolbar">
          <ScopePick v-model="pc.scope" />
          <el-select v-model="pc.horizon" size="small" style="width: 110px"><el-option v-for="h in [24, 48, 72]" :key="h" :value="h" :label="`未来 ${h} 小时`" /></el-select>
          <el-button size="small" type="primary" :loading="busy.complaints" @click="run('complaints')">预测</el-button>
        </div>
        <template v-if="res.complaints">
          <el-alert v-for="(a, k) in res.complaints.assumptions" :key="k" :title="a" type="warning" :closable="false" class="mb" />
          <div class="grid2">
            <EChart :option="pcOpt" height="260px" />
            <div class="facts">
              <div>预计投诉 <b>{{ res.complaints.expected_complaints_total }}</b> 件（置信度 {{ res.complaints.confidence }}）</div>
              <div class="sub-title gap">高风险楼栋</div>
              <div v-for="b in res.complaints.buildings_at_risk.slice(0, 6)" :key="b.building_id">{{ b.name }}：{{ b.expected_complaints }} 件，偏冷 {{ b.households_cold }}/{{ b.households }} 户</div>
            </div>
          </div>
          <el-table :data="res.complaints.stations.filter((s: any) => s.expected_complaints > 0 || s.hours_below_18 > 0)" size="small">
            <el-table-column prop="name" label="站" width="120" />
            <el-table-column prop="tin_now" label="当前室温" width="90" />
            <el-table-column prop="tin_min_pred" label="预测最低" width="90" />
            <el-table-column prop="hours_below_18" label="低于18℃h" width="100" />
            <el-table-column label="偏冷户" width="100"><template #default="{ row }">{{ row.households_cold }}/{{ row.households }}</template></el-table-column>
            <el-table-column prop="expected_complaints" label="预计投诉" width="90" />
            <el-table-column prop="history_cold_workorders" label="历史偏冷工单" width="110" />
          </el-table>
        </template>
        <EmptyState v-else :title="busy.complaints ? '正在计算…' : '还没有结果'" :hint="busy.complaints ? '' : '调整条件后点“预测”。'" />
      </el-tab-pane>

      <!-- ============ 情景推演 ============ -->
      <el-tab-pane v-if="hasAi" label="情景推演" name="whatif">
        <el-form inline size="small" class="toolbar">
          <el-form-item label="范围"><ScopePick v-model="wi.scope" /></el-form-item>
          <el-form-item label="室外温度变化"><el-input-number v-model="wi.tout_delta" :step="1" :min="-15" :max="15" /> ℃</el-form-item>
          <el-form-item label="调整站"><StationPick v-model="wi.sid" clearable /></el-form-item>
          <el-form-item v-if="wi.sid" label="二次供温设定"><el-input-number v-model="wi.ts2_sp" :min="30" :max="75" /></el-form-item>
          <el-form-item><el-button type="primary" :loading="busy.whatif" @click="run('whatif')">推演</el-button></el-form-item>
        </el-form>
        <template v-if="res.whatif">
          <Findings :items="res.whatif.findings" :method="res.whatif.method" />
          <div class="facts">室外 {{ res.whatif.tout.base }} → <b>{{ res.whatif.tout.scenario }}</b> ℃</div>
          <el-table :data="res.whatif.sources" size="small" class="gap">
            <el-table-column prop="name" label="热源" width="160" />
            <el-table-column label="供热 MW" width="160"><template #default="{ row }">{{ row.heat_base_mw }} → <b>{{ row.heat_scenario_mw }}</b></template></el-table-column>
            <el-table-column label="负荷率" width="100"><template #default="{ row }">{{ row.load_pct_scenario }}%</template></el-table-column>
            <el-table-column label="" width="80"><template #default="{ row }"><el-tag v-if="row.overload" type="danger" size="small">超出能力</el-tag></template></el-table-column>
          </el-table>
          <el-table :data="res.whatif.stations" size="small" class="gap">
            <el-table-column label="站" width="140"><template #default="{ row }">{{ row.name }} <el-tag v-if="row.changed" size="small">已调整</el-tag></template></el-table-column>
            <el-table-column v-for="m in WI_COLS" :key="m.k" :label="m.l" width="170">
              <template #default="{ row }">{{ row[m.k].base }} → <b :class="m.k === 'tin' && row.tin.scenario < 18 ? 'bad' : ''">{{ row[m.k].scenario }}</b></template>
            </el-table-column>
          </el-table>
        </template>
        <EmptyState v-else title="设定情景后点“推演”"
                    hint="默认按室外温度下降 3℃ 推演；也可以再指定一个站的二次供温设定，查看各站室温和热源负荷的变化。" />
      </el-tab-pane>

      <!-- ============ 管网仿真 ============ -->
      <el-tab-pane v-if="hasAi" label="管网仿真" name="hydsim">
        <el-form inline size="small" class="toolbar">
          <el-form-item label="热源"><SourcePick v-model="hs.source_id" @update:model-value="hs.valves = {}" /></el-form-item>
          <el-form-item label="循环泵转速"><el-slider v-model="hs.pump" :min="60" :max="110" style="width: 160px" /> <span class="muted">&nbsp;{{ hs.pump }}%</span></el-form-item>
          <el-form-item label="一次供温变化"><el-input-number v-model="hs.ts1_delta" :min="-15" :max="15" /> ℃</el-form-item>
          <el-form-item><el-button type="primary" :loading="busy.hydsim" @click="run('hydsim')">仿真</el-button></el-form-item>
        </el-form>
        <div class="valves">
          <div v-for="s in stationsOf(hs.source_id)" :key="s.id" class="valve">
            <span>{{ s.name }}</span>
            <el-input-number v-model="hs.valves[s.id]" :min="0" :max="100" size="small" placeholder="不调" controls-position="right" />
          </div>
          <span class="muted">填阀位 % 表示调整该站一次侧阀门，留空表示保持现状</span>
        </div>
        <template v-if="res.hydsim">
          <Findings :items="res.hydsim.findings" :method="res.hydsim.method" />
          <div class="facts">总流量 {{ res.hydsim.network.flow_tph.base }} → <b>{{ res.hydsim.network.flow_tph.scenario }}</b> t/h；
            泵扬程 {{ res.hydsim.network.head_mpa.base }} → <b>{{ res.hydsim.network.head_mpa.scenario }}</b> MPa；标定误差 {{ res.hydsim.calibration_error_pct }}%</div>
          <el-table :data="res.hydsim.stations" size="small" class="gap">
            <el-table-column prop="name" label="站" width="120" />
            <el-table-column label="阀位%" width="110"><template #default="{ row }">{{ row.valve.base }} → {{ row.valve.scenario }}</template></el-table-column>
            <el-table-column label="流量 t/h" width="170"><template #default="{ row }">{{ row.g1_tph.base }} → <b>{{ row.g1_tph.scenario }}</b>（{{ signed(row.g1_tph.delta_pct) }}%）</template></el-table-column>
            <el-table-column label="资用压差 MPa" width="140"><template #default="{ row }">{{ row.dp_mpa.base }} → {{ row.dp_mpa.scenario }}</template></el-table-column>
            <el-table-column label="换热 MW" width="120"><template #default="{ row }">{{ row.heat_mw.base }} → {{ row.heat_mw.scenario }}</template></el-table-column>
            <el-table-column label="稳态室温" width="130"><template #default="{ row }">{{ row.tin_steady.base }} → <b :class="row.tin_steady.scenario < 18 ? 'bad' : ''">{{ row.tin_steady.scenario }}</b></template></el-table-column>
          </el-table>
        </template>
        <EmptyState v-else title="调整条件后点“仿真”"
                    hint="可改循环泵转速、一次供温，或给个别站指定阀位，查看全网流量分配和室温的变化。" />
      </el-tab-pane>

      <!-- ============ 调度优化 ============ -->
      <el-tab-pane v-if="hasAi" label="调度优化" name="optimize">
        <div class="toolbar">
          <SourcePick v-model="op.source_id" />
          <el-select v-model="op.horizon" size="small" style="width: 110px"><el-option v-for="h in [12, 24, 48, 72]" :key="h" :value="h" :label="`未来 ${h} 小时`" /></el-select>
          <el-button size="small" type="primary" :loading="busy.optimize" @click="run('optimize')">优化</el-button>
        </div>
        <template v-if="res.optimize">
          <el-alert v-if="!res.optimize.optimized" :title="res.optimize.reason" type="info" :closable="false" show-icon />
          <template v-else-if="res.optimize.model === 'chp'">
            <el-alert type="warning" :closable="false" show-icon class="mb"
                      :title="`机组热电特性为模拟数据（${res.optimize.data_basis === 'simulated' ? '假设值' : res.optimize.data_basis}），结果只说明方法与方向`"
                      :description="res.optimize.assumptions.join('；')" />
            <div class="kpi-row">
              <KpiCard label="以热定电 净收益" :value="fmtYuan(-res.optimize.cost.baseline.net_cost_yuan)" unit="元" />
              <KpiCard label="协同优化 净收益" :value="fmtYuan(-res.optimize.cost.optimized.net_cost_yuan)" unit="元" />
              <KpiCard label="增加净收益" :value="fmtYuan(res.optimize.cost.saving_yuan)" unit="元" tone="ok"
                       :sub="`基准燃料成本的 ${res.optimize.cost.saving_pct_of_fuel}%`" />
            </div>
            <Findings :items="res.optimize.findings" :method="res.optimize.method" />
            <EChart :option="chpOpt" height="340px" :not-merge="true" />
            <div class="grid2 gap">
              <el-table :data="chpCostRows" size="small">
                <el-table-column prop="k" label="" width="110" />
                <el-table-column prop="base" label="以热定电" />
                <el-table-column prop="opt" label="协同优化" />
              </el-table>
              <el-table :data="res.optimize.baseline_sensitivity" size="small">
                <el-table-column label="基准电出力位置" width="120"><template #default="{ row }">{{ row.power_position * 100 }}%</template></el-table-column>
                <el-table-column label="节省（元）"><template #default="{ row }">{{ fmtYuan(row.saving_yuan) }}</template></el-table-column>
              </el-table>
            </div>
            <div class="muted gap">机组：<span v-for="u in res.optimize.units" :key="u.id">{{ u.name }}（供热 {{ u.q_range_mw.join('–') }} MW，发电 {{ u.p_range_mw.join('–') }} MW<template v-if="u.commitment">；运行 {{ u.run_hours_opt }}/{{ res.optimize.horizon_h }}h，启动 {{ u.starts_opt }} 次</template>）；</span></div>
            <div class="muted">配置文件：<code>{{ res.optimize.config_file }}</code>。优化结果是建议计划，不下发。</div>
          </template>
          <template v-else>
            <el-alert v-if="res.optimize.assumptions" type="warning" :closable="false" show-icon class="mb"
                      :title="`设备特性为${res.optimize.data_basis === 'simulated' ? '模拟的假设值' : res.optimize.data_basis}，结果只说明方法与方向`"
                      :description="res.optimize.assumptions.join('；')" />
            <div class="kpi-row">
              <KpiCard label="现行规则" :value="fmtYuan(res.optimize.cost.baseline_yuan)" unit="元" />
              <KpiCard label="优化后" :value="fmtYuan(res.optimize.cost.optimized_yuan)" unit="元" />
              <KpiCard label="节省" :value="fmtYuan(res.optimize.cost.saving_yuan)" unit="元" tone="ok" :sub="`节省率 ${res.optimize.cost.saving_pct ?? '-'}%`" />
              <KpiCard v-if="res.optimize.starts" label="启动次数" :value="`${res.optimize.starts.baseline} → ${res.optimize.starts.optimized}`" unit="次" sub="现行规则 → 优化后" />
            </div>
            <Findings v-if="res.optimize.findings" :items="res.optimize.findings" :method="res.optimize.method" />
            <EChart :option="opOpt" height="320px" :not-merge="true" />
            <template v-if="res.optimize.units">
              <div class="muted gap">逐台启停计划（色块为运行负荷率，灰色为停机或无出力）</div>
              <EChart :option="ganttOpt" :height="`${70 + 34 * res.optimize.units.length}px`" :not-merge="true" />
              <el-table :data="res.optimize.units" size="small" class="gap">
                <el-table-column prop="name" label="机组" min-width="120" />
                <el-table-column label="容量 / 最小负荷" min-width="120"><template #default="{ row }">{{ row.cap_mw }} MW / {{ row.min_load_pct }}%</template></el-table-column>
                <el-table-column label="启动成本" width="90"><template #default="{ row }">{{ row.commit ? `${row.start_cost_yuan} 元` : '—' }}</template></el-table-column>
                <el-table-column label="最短运行/停机" width="110"><template #default="{ row }">{{ row.commit ? `${row.min_up_h}h / ${row.min_down_h}h` : '连续调节' }}</template></el-table-column>
                <el-table-column label="当前" width="70"><template #default="{ row }">{{ row.init_on ? '运行' : '停机' }}</template></el-table-column>
                <el-table-column label="运行小时 规则→优化" min-width="130"><template #default="{ row }">{{ row.run_hours_rule }} → {{ row.run_hours_opt }}</template></el-table-column>
                <el-table-column label="启动 规则→优化" min-width="110"><template #default="{ row }">{{ row.commit ? `${row.starts_rule} → ${row.starts_opt}` : '—' }}</template></el-table-column>
              </el-table>
            </template>
            <div v-else class="muted">{{ res.optimize.method }}</div>
            <div v-if="res.optimize.config_file" class="muted gap">配置文件：<code>{{ res.optimize.config_file }}</code></div>
            <div class="muted">优化结果是建议计划，执行仍需按“调控与审计”流程下发并审批。</div>
          </template>
        </template>
        <EmptyState v-else :title="busy.optimize ? '正在计算…' : '还没有结果'" :hint="busy.optimize ? '' : '调整条件后点“优化”。'" />
      </el-tab-pane>

      <!-- ============ 指标查询 ============ -->
      <el-tab-pane v-if="hasAn" label="指标查询" name="query">
        <div class="toolbar">
          <el-select v-model="qy.objects" multiple filterable collapse-tags size="small" placeholder="对象" style="width: 240px">
            <el-option v-for="o in allObjects" :key="o.id" :value="o.id" :label="`${o.id} ${o.name}`" />
          </el-select>
          <el-select v-model="qy.metrics" multiple filterable size="small" style="width: 240px" placeholder="指标">
            <el-option v-for="(v, k) in Q_METRICS" :key="k" :value="k" :label="v" />
          </el-select>
          <el-select v-model="qy.days" size="small" style="width: 100px"><el-option v-for="d in [1, 3, 7, 30, 90]" :key="d" :value="d" :label="`近 ${d} 天`" /></el-select>
          <el-radio-group v-model="qy.grain" size="small"><el-radio-button value="hour">小时</el-radio-button><el-radio-button value="day">日</el-radio-button></el-radio-group>
          <el-button size="small" type="primary" :loading="busy.query" :disabled="!qy.objects.length || !qy.metrics.length" @click="run('query')">查询</el-button>
          <el-button size="small" :disabled="!res.query" @click="saveViz">生成可视化</el-button>
        </div>
        <template v-if="res.query">
          <EChart :option="qyOpt" height="340px" :not-merge="true" />
          <div class="muted">data_ref：<code>{{ queryRef }}</code>（智能体 data_query_metrics 返回同样的引用，可直接交给 viz_render）</div>
        </template>
        <EmptyState v-else title="选择对象和指标后点“查询”"
                    hint="结果会画成趋势图，之后可以点“生成可视化”固定到工作台。" />
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup lang="ts">
import KpiCard from '@/components/KpiCard.vue'
import EmptyState from '@/components/EmptyState.vue'
import { computed, defineComponent, h, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElOption, ElSelect } from 'element-plus'
import type { EChartsOption } from 'echarts'
import EChart from '@/components/EChart.vue'
import { api, getData, qs } from '@/api/http'
import { useAuth } from '@/stores/auth'
import { useRealtime } from '@/stores/realtime'

const route = useRoute()
const router = useRouter()
const auth = useAuth()
const rt = useRealtime()
const hasAi = computed(() => auth.has('ai:read'))
const hasAn = computed(() => auth.has('analytics:read'))
const tab = ref(String(route.query.tab || (auth.has('ai:read') ? 'hydraulic' : 'compliance')))

const sources = computed(() => rt.meta?.sources ?? [])
const stations = computed(() => rt.meta?.stations ?? [])
const allObjects = computed(() => [...sources.value, ...stations.value].map((o) => ({ id: o.id, name: o.name })))
const stationsOf = (sid: string) => stations.value.filter((s) => s.source_id === sid)

/* ---------- 小组件：对象选择 ---------- */
const pick = (opts: () => { value: string; label: string }[], width = '190px') =>
  defineComponent({
    props: { modelValue: { type: String, default: '' }, clearable: Boolean },
    emits: ['update:modelValue'],
    setup(props, { emit }) {
      return () => h(ElSelect, { modelValue: props.modelValue, size: 'small', filterable: true, clearable: props.clearable, style: { width },
        'onUpdate:modelValue': (v: string) => emit('update:modelValue', v ?? '') },
      () => opts().map((o) => h(ElOption, { key: o.value, value: o.value, label: o.label })))
    },
  })
const SourcePick = pick(() => sources.value.map((s) => ({ value: s.id, label: `${s.id} ${s.name}` })))
const StationPick = pick(() => stations.value.map((s) => ({ value: s.id, label: `${s.id} ${s.name}` })))
const ScopePick = pick(() => [
  ...(auth.me?.scope.global ? [{ value: 'NET', label: '全网' }] : []),
  ...sources.value.map((s) => ({ value: s.id, label: `${s.name}片区` })),
])
const Findings = defineComponent({
  props: { items: { type: Array as () => string[], default: () => [] }, method: { type: String, default: '' } },
  setup(props) {
    return () => h('div', { class: 'findings' }, [
      ...props.items.map((t) => h('div', { class: 'finding' }, '• ' + t)),
      props.method ? h('div', { class: 'muted method' }, '方法：' + props.method) : null,
    ])
  },
})

/* ---------- 常量 ---------- */
const SYMPTOMS: Record<string, string> = { auto: '自动识别', tin_low: '室温偏低', tin_high: '室温偏高', makeup_high: '补水量异常', heat_imbalance: '热量不平衡' }
const CUR_LABEL: Record<string, string> = { tin: '室温', tout: '室外', ts1: '一次供温', ts2: '二次供温', ts2_set: '供温目标', tr2: '二次回温', valve: '阀位%', makeup_tph: '补水t/h', q1_mw: '一次热量MW', q2_mw: '二次热量MW' }
const CMP_METRICS: Record<string, string> = { norm_heat: '修正单耗', tin: '室温', compliance: '达标率', heat_gj: '供热量', elec_kwh: '电耗', water_t: '补水量' }
const Q_METRICS: Record<string, string> = {
  tin: '室温', tout: '室外温度', ts1: '一次供温', tr1: '一次回温', g1: '一次流量', ts2: '二次供温', tr2: '二次回温', g2: '二次流量',
  p1s: '一次供压', p1r: '一次回压', valve: '阀位', pump_freq: '泵频率', heat_mw: '热功率', heat_gj: '供热量', elec_kwh: '电耗', water_t: '补水量',
}
const WI_COLS = [{ k: 'tin', l: '稳态室温 ℃' }, { k: 'ts2', l: '二次供温 ℃' }, { k: 'heat_mw', l: '热负荷 MW' }, { k: 'valve', l: '阀位 %' }]
const xClass = (x: number) => (x < 0.85 ? 'bad' : x > 1.15 ? 'mid' : 'ok')
const signed = (v: number | null | undefined) => (v == null ? '-' : v > 0 ? `+${v}` : `${v}`)
const pct = (v: number | null | undefined) => (v == null ? '-' : `${Math.round(v * 1000) / 10}%`)

/* ---------- 表单状态 ---------- */
const hy = reactive({ source_id: 'HS02', hours: 24 })
const he = reactive({ scope: 'NET', days: 14 })
const rc = reactive({ sid: 'ST07', symptom: 'auto' })
const co = reactive({ scope: 'NET', days: 7 })
const cp = reactive({ objects: ['ST01', 'ST02', 'ST10'] as string[], metrics: ['norm_heat', 'tin', 'compliance'] as string[], days: 7, periods: false, base: null as [string, string] | null })
const pc = reactive({ scope: 'NET', horizon: 24 })
const wi = reactive({ scope: 'NET', tout_delta: -3, sid: '', ts2_sp: 55 })
const hs = reactive({ source_id: 'HS02', pump: 100, ts1_delta: 0, valves: {} as Record<string, number | undefined> })
const op = reactive({ source_id: 'HS03', horizon: 24 })
const qy = reactive({ objects: ['ST01', 'ST10'] as string[], metrics: ['tin'] as string[], days: 7, grain: 'hour' })

type Key = 'hydraulic' | 'health' | 'root' | 'compliance' | 'compare' | 'complaints' | 'whatif' | 'hydsim' | 'optimize' | 'query'
const res = reactive<Record<Key, any>>({ hydraulic: null, health: null, root: null, compliance: null, compare: null, complaints: null, whatif: null, hydsim: null, optimize: null, query: null })
const busy = reactive<Record<Key, boolean>>({ hydraulic: false, health: false, root: false, compliance: false, compare: false, complaints: false, whatif: false, hydsim: false, optimize: false, query: false })
const queryRef = computed(() => `/api/data/query${qs({ objects: qy.objects.join(','), metrics: qy.metrics.join(','), days: qy.days, grain: qy.grain })}`)

async function call(k: Key) {
  switch (k) {
    case 'hydraulic': return getData(`/api/analysis/hydraulic${qs({ source_id: hy.source_id, hours: hy.hours })}`)
    case 'health': return getData(`/api/analysis/health${qs({ scope: he.scope, days: he.days })}`)
    case 'root': return getData(`/api/analysis/root-cause/${rc.sid}${qs({ symptom: rc.symptom })}`)
    case 'compliance': return getData(`/api/analysis/compliance${qs({ scope: co.scope, days: co.days })}`)
    case 'compare': {
      if (cp.periods && !cp.base) throw new Error('请选择基期日期范围')
      return getData(`/api/analysis/compare${qs({ objects: cp.objects.join(','), metrics: cp.metrics.join(','), days: cp.days,
        base_start: cp.periods ? cp.base?.[0] : undefined, base_end: cp.periods ? cp.base?.[1] : undefined })}`)
    }
    case 'complaints': return getData(`/api/predict/complaints${qs({ scope: pc.scope, horizon: pc.horizon })}`)
    case 'whatif': return (await api.post('/api/sim/whatif', { scope: wi.scope, tout_delta: wi.tout_delta,
      stations: wi.sid ? { [wi.sid]: { ts2_sp: wi.ts2_sp } } : {} })).data
    case 'hydsim': {
      const valves = Object.fromEntries(Object.entries(hs.valves).filter(([, v]) => v != null)) as Record<string, number>
      return (await api.post('/api/sim/hydraulic', { source_id: hs.source_id, valves, pump_speed_pct: hs.pump, ts1_delta: hs.ts1_delta })).data
    }
    case 'optimize': return getData(`/api/optimize/dispatch${qs({ source_id: op.source_id, horizon: op.horizon })}`)
    case 'query': return getData(queryRef.value)
  }
}
async function run(k: Key) {
  busy[k] = true
  try {
    res[k] = await call(k)
  } catch (e: any) {
    ElMessage.error(e.message)
  } finally {
    busy[k] = false
  }
}
function toRootCause(sid: string) {
  rc.sid = sid
  rc.symptom = 'auto'
  tab.value = 'root'
  run('root')
}
async function saveViz() {
  const fields = res.query.series.map((s: any) => ({ data_ref: queryRef.value, field: `${s.object_id}.${s.metric}`, name: `${s.object_name} ${s.label}` }))
  try {
    const r = await api.post<any>('/api/viz', { mode: 'chart', title: `${qy.metrics.map((m) => Q_METRICS[m] ?? m).join('、')}（近 ${qy.days} 天）`,
      spec: { type: 'line', series: fields } })
    ElMessage.success(r.summary)
    router.push(`/viz/${r.data.viz_id}`)
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}

/* ---------- 图表 ---------- */
const hyOpt = computed<EChartsOption>(() => {
  const st = [...(res.hydraulic?.stations ?? [])].sort((a: any, b: any) => a.distance_km - b.distance_km)
  return {
    tooltip: { trigger: 'axis' },
    xAxis: { type: 'category', data: st.map((s: any) => `${s.name}\n${s.distance_km}km`) },
    yAxis: { type: 'value', name: '失调度 x', min: 0.6, max: 1.4 },
    series: [{ type: 'bar', data: st.map((s: any) => ({ value: s.x, itemStyle: { color: s.x < 0.85 ? '#ff6b4a' : s.x > 1.15 ? '#f5a524' : '#22c55e' } })),
      markLine: { symbol: 'none', silent: true, label: { position: 'insideEndTop', color: '#8797b3', fontSize: 11 },
        data: [{ yAxis: 0.85, label: { formatter: '欠流 0.85' } }, { yAxis: 1.15, label: { formatter: '过流 1.15' } }], lineStyle: { type: 'dashed', color: '#8797b3' } } }],
  }
})
const coOpt = computed<EChartsOption>(() => ({
  xAxis: { type: 'category', data: (res.compliance?.daily ?? []).map((d: any) => d.date) },
  yAxis: { type: 'value', name: '达标率 %', max: 100 },
  series: [{ name: '日达标率', type: 'line', smooth: true, areaStyle: { opacity: 0.15 }, data: (res.compliance?.daily ?? []).map((d: any) => d.compliance) }],
}))
const pcOpt = computed<EChartsOption>(() => {
  const s = res.complaints?.series ?? { ts: [], tout: [], tin_area_weighted: [] }
  return {
    xAxis: { type: 'category', data: s.ts },
    yAxis: [{ type: 'value', name: '室外 ℃' }, { type: 'value', name: '面积加权室温 ℃', scale: true }],
    series: [{ name: '室外温度预测', type: 'line', showSymbol: false, data: s.tout },
      { name: '面积加权室温', type: 'line', showSymbol: false, yAxisIndex: 1, data: s.tin_area_weighted,
        markLine: { symbol: 'none', data: [{ yAxis: 18 }], lineStyle: { color: '#ff6b4a', type: 'dashed' } } }],
  }
})
const fmtYuan = (v: number | null | undefined) => (v == null ? '-' : Math.round(v).toLocaleString('zh-CN'))
const chpCostRows = computed(() => {
  const c = res.optimize?.cost
  if (!c?.baseline) return []
  const f = (k: string, label: string, unit = '') => ({ k: label, base: `${fmtYuan(c.baseline[k])}${unit}`, opt: `${fmtYuan(c.optimized[k])}${unit}` })
  return [f('coal_t', '标煤', ' t'), f('coal_yuan', '燃煤成本', ' 元'), f('gas_yuan', '尖峰燃气', ' 元'), f('power_mwh', '上网电量', ' MWh'),
    f('revenue_yuan', '售电收入', ' 元'), { k: '净收益', base: `${fmtYuan(-c.baseline.net_cost_yuan)} 元`, opt: `${fmtYuan(-c.optimized.net_cost_yuan)} 元` }]
})
const chpOpt = computed<EChartsOption>(() => {
  const r = res.optimize
  if (!r?.units) return {}
  const s = r.schedule
  return {
    tooltip: { trigger: 'axis' },
    xAxis: { type: 'category', data: s.map((x: any) => x.t) },
    yAxis: [{ type: 'value', name: 'MW' }, { type: 'value', name: '上网电价 元/kWh', min: 0 }],
    series: [
      ...r.units.map((u: any) => ({ name: `${u.id} 供热`, type: 'bar' as const, stack: 'q', data: s.map((x: any) => x[`${u.id}_q`]) })),
      { name: '尖峰锅炉', type: 'bar', stack: 'q', data: s.map((x: any) => x.peak_mw) },
      { name: '发电（优化）', type: 'line', showSymbol: false, lineStyle: { width: 2.5 }, data: s.map((x: any) => x.power_mw) },
      { name: '发电（以热定电）', type: 'line', showSymbol: false, lineStyle: { type: 'dashed' }, data: s.map((x: any) => x.power_rule_mw) },
      { name: '上网电价', type: 'line', step: 'end', yAxisIndex: 1, showSymbol: false, data: s.map((x: any) => x.price) },
    ],
  }
})
const opOpt = computed<EChartsOption>(() => {
  const s = res.optimize?.schedule ?? []
  const keys = [['hp_mw', '热泵'], ['eb_mw', '电极锅炉'], ['discharge_mw', '蓄热放热']].filter(([k]) => s.some((r: any) => r[k] != null))
  const boilers = s.some((r: any) => r.boilers_opt != null)
  const units: any[] = res.optimize?.units ?? []
  if (boilers) {
    return {
      tooltip: { trigger: 'axis' },
      legend: { top: 0 },
      grid: { top: 40 },
      xAxis: { type: 'category', data: s.map((r: any) => r.t) },
      yAxis: [{ type: 'value', name: 'MW' }, { type: 'value', name: '运行台数', minInterval: 1 }],
      series: [
        ...units.map((u) => ({ name: `${u.id} 出力`, type: 'bar' as const, stack: 'q', data: s.map((r: any) => r[`${u.id}_q`]) })),
        { name: '负荷', type: 'line', showSymbol: false, data: s.map((r: any) => r.demand_mw) },
        { name: '优化台数', type: 'line', step: 'end', yAxisIndex: 1, data: s.map((r: any) => r.boilers_opt) },
        { name: '现行规则台数', type: 'line', step: 'end', yAxisIndex: 1, lineStyle: { type: 'dashed' }, data: s.map((r: any) => r.boilers_rule) },
      ],
    }
  }
  const hasCop = s.some((r: any) => r.cop_full != null)
  return {
    tooltip: { trigger: 'axis' },
    legend: { top: 0 },
    grid: { top: 40, right: hasCop ? 90 : 60 },
    xAxis: { type: 'category', data: s.map((r: any) => r.t) },
    yAxis: [{ type: 'value', name: 'MW' }, { type: 'value', name: '电价 元/kWh' },
      ...(hasCop ? [{ type: 'value' as const, name: 'COP', offset: 48, min: 1, splitLine: { show: false } }] : [])],
    series: [
      ...keys.map(([k, n]) => ({ name: n, type: 'bar' as const, stack: 'p', data: s.map((r: any) => r[k]) })),
      { name: '负荷', type: 'line', showSymbol: false, data: s.map((r: any) => r.demand_mw) },
      ...(s.some((r: any) => r.price != null) ? [{ name: '电价', type: 'line' as const, step: 'end' as const, yAxisIndex: 1, showSymbol: false, data: s.map((r: any) => r.price) }] : []),
      ...(hasCop ? [{ name: '热泵满负荷 COP', type: 'line' as const, yAxisIndex: 2, showSymbol: false, lineStyle: { type: 'dotted' as const }, data: s.map((r: any) => r.cop_full) }] : []),
    ],
  }
})
const ganttOpt = computed<EChartsOption>(() => {
  const r = res.optimize
  const units: any[] = r?.units ?? []
  const s: any[] = r?.schedule ?? []
  if (!units.length || !s.length) return {}
  const data: [number, number, number][] = []
  units.forEach((u, yi) => s.forEach((row, xi) => {
    const q = row[`${u.id}_q`] ?? 0
    data.push([xi, yi, row[`${u.id}_on`] && q > 0.005 ? Math.max(1, Math.round((q / u.cap_mw) * 100)) : -1])
  }))
  return {
    tooltip: { formatter: (p: any) => `${units[p.value[1]].name}<br/>${s[p.value[0]].t}：${p.value[2] < 0 ? '停机 / 无出力' : `运行，负荷率 ${p.value[2]}%`}` },
    grid: { top: 10, bottom: 50, left: 110, right: 20 },
    xAxis: { type: 'category', data: s.map((x) => x.t), splitArea: { show: true } },
    yAxis: { type: 'category', data: units.map((u) => u.name), inverse: true },
    visualMap: { type: 'piecewise', orient: 'horizontal', left: 'center', bottom: 0, itemWidth: 14, itemHeight: 10,
      textStyle: { color: '#8a94a6' },
      pieces: [{ max: -0.5, label: '停机 / 无出力', color: '#8a929c' }, { min: 0, max: 49.5, label: '<50%', color: '#9ec5f0' },
        { min: 49.5, max: 79.5, label: '50–80%', color: '#4a90d9' }, { min: 79.5, label: '≥80%', color: '#1d5fa8' }] },
    series: [{ type: 'heatmap', data, itemStyle: { borderColor: 'rgba(128,128,128,0.35)', borderWidth: 1 } }],
  }
})
const qyOpt = computed<EChartsOption>(() => {
  const q = res.query
  if (!q) return {}
  const units = [...new Set(q.series.map((s: any) => s.unit))] as string[]
  return {
    tooltip: { trigger: 'axis' },
    xAxis: { type: 'category', data: q.x },
    yAxis: units.slice(0, 2).map((u) => ({ type: 'value' as const, name: u, scale: true })),
    series: q.series.map((s: any) => ({ name: `${s.object_name} ${s.label}`, type: 'line', showSymbol: false,
      yAxisIndex: Math.min(units.indexOf(s.unit), 1), data: s.values })),
  }
})

watch(tab, (t) => {
  router.replace({ query: { ...route.query, tab: t } })
  const k = (t === 'root' ? 'root' : t) as Key
  if (k in res && !res[k] && k !== 'query' && k !== 'whatif' && k !== 'hydsim') run(k)
})
onMounted(async () => {
  await rt.loadMeta()
  if (!auth.me?.scope.global) {
    const first = sources.value[0]?.id ?? ''
    for (const f of [he, co, pc, wi]) f.scope = first
    hy.source_id = hs.source_id = op.source_id = first
    const st = stationsOf(first)
    rc.sid = st[0]?.id ?? ''
    cp.objects = st.slice(0, 3).map((s) => s.id)
    qy.objects = st.slice(0, 2).map((s) => s.id)
  }
  if (route.query.station) rc.sid = String(route.query.station)
  const k = tab.value as Key
  if (k in res && k !== 'query' && k !== 'whatif' && k !== 'hydsim') run(k)
})
</script>

<style scoped>
.toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 10px; }
.toolbar :deep(.el-form-item) { margin-bottom: 4px; margin-right: 12px; }
.grid2 { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; align-items: center; margin-bottom: 8px; }
@media (max-width: 900px) { .grid2 { grid-template-columns: 1fr; } }
.facts { line-height: 2; font-size: 13px; }
.muted { color: var(--el-text-color-secondary); font-size: 12px; }
.ok { color: #22c55e; } .mid { color: #f5a524; } .bad { color: #ff6b4a; }
.gap { margin-top: 10px; }
.mb { margin-bottom: 6px; }
.sub-title { font-size: 13px; font-weight: 600; }
.case { font-size: 13px; line-height: 1.8; }
.cur { display: flex; flex-wrap: wrap; gap: 14px; margin: 10px 0; font-size: 13px; }
:deep(.findings) { margin-bottom: 10px; font-size: 13px; line-height: 1.8; }
:deep(.method) { margin-top: 2px; }
.valves { display: flex; flex-wrap: wrap; gap: 10px 18px; align-items: center; margin-bottom: 10px; }
.valve { display: flex; gap: 6px; align-items: center; font-size: 13px; }
.valve :deep(.el-input-number) { width: 100px; }
</style>
