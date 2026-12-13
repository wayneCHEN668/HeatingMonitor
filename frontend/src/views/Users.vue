<template>
  <div class="page">
    <div class="panel">
      <div class="panel-title">
        <span>用户账号 <span class="sub">账号、角色和数据范围保存在数据库；停用后该用户已登录的会话立即失效</span></span>
        <el-button size="small" type="primary" @click="openCreate">新建账号</el-button>
      </div>
      <el-table :data="rows" size="small" v-loading="!loaded">
        <el-table-column prop="username" label="用户名" width="140" />
        <el-table-column prop="name" label="姓名" width="120" />
        <el-table-column label="角色" width="140"><template #default="{ row }">{{ row.role_name }}</template></el-table-column>
        <el-table-column label="数据范围" min-width="200">
          <template #default="{ row }">{{ row.sources ? row.sources.map(srcName).join('、') + ' 片区' : '全网' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }"><el-tag size="small" :type="row.active ? 'success' : 'info'">{{ row.active ? '启用' : '停用' }}</el-tag></template>
        </el-table-column>
        <el-table-column label="操作" width="230">
          <template #default="{ row }">
            <el-button size="small" link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button size="small" link @click="resetPw(row)">重置密码</el-button>
            <el-button v-if="row.username !== auth.me?.username" size="small" link :type="row.active ? 'danger' : 'success'"
                       @click="toggle(row)">{{ row.active ? '停用' : '启用' }}</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>
    <div class="panel">
      <div class="panel-title">角色与权限</div>
      <el-table :data="roleRows" size="small">
        <el-table-column prop="name" label="角色" width="140" />
        <el-table-column label="权限" min-width="400">
          <template #default="{ row }"><el-tag v-for="p in row.permissions" :key="p" size="small" effect="plain" class="perm">{{ catalog?.permissions[p] ?? p }}</el-tag></template>
        </el-table-column>
      </el-table>
    </div>
    <el-dialog v-model="dlg" :title="form.editing ? `编辑 ${form.username}` : '新建账号'" width="460px">
      <el-form label-width="80px" size="small">
        <el-form-item label="用户名"><el-input v-model="form.username" :disabled="form.editing" placeholder="小写字母开头，3–32 位" /></el-form-item>
        <el-form-item label="姓名"><el-input v-model="form.name" /></el-form-item>
        <el-form-item label="角色">
          <el-select v-model="form.role" style="width: 100%">
            <el-option v-for="(r, k) in catalog?.roles ?? {}" :key="k" :value="k" :label="r.name" />
          </el-select>
        </el-form-item>
        <el-form-item label="数据范围">
          <el-select v-model="form.sources" multiple placeholder="不选表示全网" style="width: 100%">
            <el-option v-for="s in rt.meta?.sources ?? []" :key="s.id" :value="s.id" :label="s.name" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="!form.editing" label="初始密码"><el-input v-model="form.password" type="password" show-password placeholder="至少 8 位" /></el-form-item>
      </el-form>
      <template #footer><el-button @click="dlg = false">取消</el-button><el-button type="primary" @click="save">保存</el-button></template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, getData } from '@/api/http'
import { useAuth } from '@/stores/auth'
import { useRealtime } from '@/stores/realtime'

const auth = useAuth()
const rt = useRealtime()
const rows = ref<any[]>([])
const loaded = ref(false)
const catalog = ref<any>(null)
const roleRows = computed(() => Object.values(catalog.value?.roles ?? {}))
const srcName = (id: string) => rt.meta?.sources.find((s: any) => s.id === id)?.name ?? id
const dlg = ref(false)
const form = reactive({ editing: false, username: '', name: '', role: 'dispatcher', sources: [] as string[], password: '' })

async function load() {
  rows.value = await getData('/api/users')
  loaded.value = true
}
function openCreate() {
  Object.assign(form, { editing: false, username: '', name: '', role: 'dispatcher', sources: [], password: '' })
  dlg.value = true
}
function openEdit(r: any) {
  Object.assign(form, { editing: true, username: r.username, name: r.name, role: r.role, sources: r.sources ?? [], password: '' })
  dlg.value = true
}
async function save() {
  try {
    const sources = form.sources.length ? form.sources : null
    const r = form.editing
      ? await api.patch<any>(`/api/users/${form.username}`, { name: form.name, role: form.role, sources, set_sources: true })
      : await api.post<any>('/api/users', { username: form.username, name: form.name, role: form.role, sources, password: form.password })
    ElMessage.success(r.summary)
    dlg.value = false
    load()
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
async function resetPw(r: any) {
  const { value } = await ElMessageBox.prompt(`为 ${r.username} 设置新密码（至少 8 位）`, '重置密码', { inputType: 'password' })
  try {
    ElMessage.success((await api.post<any>(`/api/users/${r.username}/password`, { new_password: value })).summary)
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
async function toggle(r: any) {
  try {
    ElMessage.success((await api.patch<any>(`/api/users/${r.username}`, { active: !r.active })).summary)
    load()
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
onMounted(async () => {
  catalog.value = await getData('/api/auth/catalog')
  load()
})
</script>

<style scoped>
.perm { margin: 2px 4px 2px 0; }
</style>
