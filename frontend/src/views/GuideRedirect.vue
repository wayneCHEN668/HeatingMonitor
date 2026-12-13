<template>
  <div class="page" v-loading="true" element-loading-text="正在打开操作引导…" style="min-height: 200px" />
</template>

<script setup lang="ts">
// /guide/:task —— 智能体 guide_show_steps 返回的链接：跳到对应页面并启动引导
import { onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { getData } from '@/api/http'

const route = useRoute()
const router = useRouter()
onMounted(async () => {
  try {
    const g = await getData<any>(`/api/guides/${route.params.task}`)
    const [path, qs] = String(g.route).split('?')
    const query: Record<string, string> = Object.fromEntries(new URLSearchParams(qs || ''))
    router.replace({ path, query: { ...query, guide: String(route.params.task) } })
  } catch (e: any) {
    ElMessage.error(e.message)
    router.replace('/overview')
  }
})
</script>
