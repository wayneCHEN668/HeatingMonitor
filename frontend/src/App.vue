<template>
  <router-view v-if="route.meta.public" />
  <el-container v-else class="layout">
    <el-aside :width="collapsed ? '64px' : '196px'" class="aside">
      <div class="logo" @click="collapsed = !collapsed">
        <svg viewBox="0 0 32 32" width="28" height="28">
          <path d="M16 3c4 6 8 9 8 15a8 8 0 0 1-16 0c0-3 1.5-5 3-7 0 3 1.5 5 3.5 5-1-4 0-9 1.5-13z" fill="#ff6b4a" />
          <path d="M16 18c2 2 3 3.5 3 5.5a3 3 0 0 1-6 0c0-2 1.5-3.5 3-5.5z" fill="#ffd166" />
        </svg>
        <span v-if="!collapsed">智慧热网</span>
      </div>
      <el-menu :default-active="active" :collapse="collapsed" router background-color="transparent"
               text-color="#8797b3" active-text-color="#ffffff" class="menu">
        <el-menu-item v-for="m in visibleMenus" :key="m.path" :index="m.path">
          <el-icon><component :is="icons[m.icon]" /></el-icon>
          <template #title>
            {{ m.title }}
            <el-badge v-if="m.path === '/alarms' && rt.alarmCount" :value="rt.alarmCount" class="menu-badge" />
            <el-badge v-if="m.path === '/commands' && rt.snap?.pending_approvals" :value="rt.snap.pending_approvals" type="warning" class="menu-badge" />
          </template>
        </el-menu-item>
      </el-menu>
    </el-aside>
    <el-container>
      <el-header class="header" height="52px">
        <div class="title"><span class="sys">城市集中供热热网监控系统 <span class="muted">/</span></span><span class="page-name">{{ route.meta.title }}</span>
          <el-tag v-if="rt.meta?.scope && !rt.meta.scope.global" size="small" type="warning" effect="plain" class="scope-tag">
            数据范围：{{ rt.meta.scope.name }}</el-tag>
        </div>
        <div class="stats" v-if="rt.snap">
          <span>室外 <b class="num">{{ fmt(rt.snap.tout) }}</b>℃</span>
          <span>热负荷 <b class="num supply">{{ fmt(rt.snap.network.heat_mw) }}</b> MW</span>
          <span class="minor">平均室温 <b class="num">{{ fmt(rt.snap.network.tin_avg) }}</b>℃</span>
          <span class="minor">站点在线 <b class="num">{{ rt.snap.network.online }}/{{ rt.snap.network.total }}</b></span>
          <router-link to="/alarms" class="alarm-link">
            <el-badge :value="rt.alarmCount" :hidden="!rt.alarmCount" type="danger">
              <el-icon :size="18"><Bell /></el-icon>
            </el-badge>
          </router-link>
          <el-tooltip :content="rt.snap.source_mode === 'scada' ? '数据来自 SCADA 采集网关' : '数据来自内置仿真器（演示）'">
            <el-tag size="small" :type="rt.snap.source_mode === 'scada' ? 'success' : 'info'" effect="plain">
              {{ rt.snap.source_mode === 'scada' ? 'SCADA' : '仿真' }}</el-tag>
          </el-tooltip>
          <span class="conn"><i class="dot" :class="rt.connected ? 'on' : 'off'" />{{ rt.connected ? '实时' : '轮询' }}</span>
          <span class="num muted clock">{{ rt.snap.ts.replace('T', ' ') }}</span>
        </div>
        <el-dropdown v-if="auth.me" trigger="click" @command="(t: string) => router.push(`/guide/${t}`)" @visible-change="loadGuides">
          <el-icon :size="18" class="help"><QuestionFilled /></el-icon>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item disabled>操作引导</el-dropdown-item>
              <el-dropdown-item v-for="g in guides" :key="g.task" :command="g.task" :disabled="!g.allowed">{{ g.title }}</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-dropdown v-if="auth.me" trigger="click" @command="onUser">
          <span class="user">
            <el-icon><UserFilled /></el-icon>{{ auth.me.name }}<span class="muted role">{{ auth.me.role_name }}</span>
          </span>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item disabled>{{ auth.me.username }} · {{ auth.me.scope.global ? '全网' : rt.meta?.scope?.name }}</el-dropdown-item>
              <el-dropdown-item v-if="auth.has('agent:delegate')" command="agents">智能体授权</el-dropdown-item>
              <el-dropdown-item v-if="auth.me.kind === 'human'" command="password">修改密码</el-dropdown-item>
              <el-dropdown-item command="logout" divided>退出登录</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </el-header>
      <el-main class="main">
        <div v-if="!rt.snap" class="loading" v-loading="true" element-loading-text="正在连接热网数据服务…" />
        <router-view v-else v-slot="{ Component }">
          <keep-alive :include="['Overview', 'StationList', 'SourceList']">
            <component :is="Component" />
          </keep-alive>
        </router-view>
      </el-main>
    </el-container>
    <GuideTour />
    <el-dialog v-model="pwOpen" title="修改密码" width="380px">
      <el-form label-width="72px" size="small">
        <el-form-item label="原密码"><el-input v-model="pw.old" type="password" show-password /></el-form-item>
        <el-form-item label="新密码"><el-input v-model="pw.new1" type="password" show-password placeholder="至少 8 位" /></el-form-item>
        <el-form-item label="确认"><el-input v-model="pw.new2" type="password" show-password /></el-form-item>
      </el-form>
      <template #footer><el-button @click="pwOpen = false">取消</el-button><el-button type="primary" @click="changePw">确定</el-button></template>
    </el-dialog>
  </el-container>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Bell, Connection, DataAnalysis, DataBoard, Document, Grid, Headset, Key, MagicStick, Odometer, OfficeBuilding, Operation, QuestionFilled, Reading, SetUp, Sunny, TrendCharts, User, UserFilled } from '@element-plus/icons-vue'
import GuideTour from './components/GuideTour.vue'
import { api, getData } from './api/http'
import { menus } from './router'
import { useAuth } from './stores/auth'
import { useRealtime } from './stores/realtime'
import { fmt } from './utils/format'

const icons: Record<string, any> = { DataAnalysis, Connection, User, DataBoard, Grid, Sunny, OfficeBuilding, TrendCharts, MagicStick, Operation, Bell, SetUp, Headset, Document, Key, Reading, Odometer }
const rt = useRealtime()
const auth = useAuth()
const route = useRoute()
const router = useRouter()
const collapsed = ref(window.innerWidth < 900)
const active = computed(() => '/' + (route.path.split('/')[1] || 'overview'))
const visibleMenus = computed(() => menus.filter((m) => auth.hasAny(...m.perm)))

// 登录后启动实时数据；退出或令牌失效时清空并回到登录页
watch(
  () => auth.me?.username,
  (u) => {
    rt.stop()
    if (u) rt.start()
  },
  { immediate: true },
)
watch(
  () => auth.expiredMsg,
  (m) => {
    if (m) {
      ElMessage.warning(m)
      router.replace({ path: '/login', query: { redirect: route.fullPath } })
    }
  },
)

const guides = ref<any[]>([])
async function loadGuides(v: boolean) {
  if (v && !guides.value.length) guides.value = await getData<any[]>('/api/guides')
}
const pwOpen = ref(false)
const pw = ref({ old: '', new1: '', new2: '' })
async function changePw() {
  if (pw.value.new1 !== pw.value.new2) return ElMessage.warning('两次输入的新密码不一致')
  try {
    ElMessage.success((await api.post<any>('/api/auth/password', { old_password: pw.value.old, new_password: pw.value.new1 })).summary)
    pwOpen.value = false
    pw.value = { old: '', new1: '', new2: '' }
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}

async function onUser(cmd: string) {
  if (cmd === 'agents') router.push('/agents')
  if (cmd === 'password') pwOpen.value = true
  if (cmd === 'logout') {
    await auth.logout()
    router.replace('/login')
  }
}
</script>

<style scoped>
.layout { height: 100vh; }
.aside { background: #0c1528; border-right: 1px solid var(--border); transition: width .2s; overflow: hidden; }
.logo { height: 52px; display: flex; align-items: center; gap: 10px; padding: 0 18px; font-weight: 700; font-size: 16px; cursor: pointer; white-space: nowrap; border-bottom: 1px solid var(--border); }
.menu { border-right: 0; }
.menu :deep(.el-menu-item.is-active) { background: linear-gradient(90deg, #1d3a6b, transparent); border-left: 3px solid var(--accent); }
.menu-badge { display: inline-flex; margin-left: 8px; vertical-align: middle; }
.header { display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid var(--border); background: #0c1528; gap: 12px; }
.title { font-size: 16px; font-weight: 600; white-space: nowrap; display: flex; align-items: center; gap: 8px; min-width: 0; overflow: hidden; }
.scope-tag { font-weight: 400; }
.user { display: flex; align-items: center; gap: 6px; cursor: pointer; color: var(--text); white-space: nowrap; outline: none; }
.user .role { font-size: 12px; }
.help { cursor: pointer; color: var(--muted); outline: none; }
/* 指标和时间不允许被挤压截断；窄屏时按优先级隐藏（系统名 → 角色名 → 次要指标） */
.stats { display: flex; flex-shrink: 0; align-items: center; gap: 16px; font-size: 13px; color: var(--muted); white-space: nowrap; }
.stats b { color: var(--text); font-size: 15px; margin: 0 2px; }
.stats b.supply { color: var(--supply); }
.alarm-link { color: var(--text); display: flex; padding-top: 6px; }
.conn { display: flex; align-items: center; }
.main { padding: 0; overflow-y: auto; }
.loading { height: 60vh; }
@media (max-width: 1650px) { .title .sys { display: none; } }
@media (max-width: 1320px) { .user .role { display: none; } .stats { gap: 12px; } }
@media (max-width: 1200px) { .stats .minor, .stats .conn { display: none; } }
@media (max-width: 800px) { .stats { display: none; } }
</style>
