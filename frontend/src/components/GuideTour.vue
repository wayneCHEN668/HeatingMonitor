<template>
  <el-tour v-model="open" @close="close" @finish="close">
    <el-tour-step v-for="(s, i) in steps" :key="i" :target="s.el" :title="s.title" :description="s.text" />
  </el-tour>
</template>

<script setup lang="ts">
// 操作引导（guide_show_steps）：URL 带 ?guide=任务 时，在当前页面上逐步高亮 data-guide 标注的元素
import { nextTick, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { getData } from '@/api/http'

const route = useRoute()
const router = useRouter()
const open = ref(false)
const steps = ref<{ el: HTMLElement; title: string; text: string }[]>([])

async function start(task: string) {
  try {
    const g = await getData<any>(`/api/guides/${task}`)
    if (!g.allowed) ElMessage.warning(`您没有“${g.title}”所需的权限，部分步骤可能不可见`)
    await nextTick()
    await new Promise((r) => setTimeout(r, 900))           // 等页面数据渲染出来
    const found = g.steps
      .map((s: any) => ({ el: document.querySelector<HTMLElement>(`[data-guide="${s.target}"]`), title: s.title, text: s.text }))
      .filter((s: any) => s.el)
    const missing = g.steps.length - found.length
    if (!found.length) {
      ElMessage.info(`${g.title}：当前页面没有可高亮的操作位置。步骤：${g.steps.map((s: any) => s.title).join(' → ')}`)
      return close()
    }
    if (missing) ElMessage.info(`有 ${missing} 个步骤所在的元素当前不可见（可能需要先打开对话框或权限不足），已跳过`)
    steps.value = found
    open.value = true
  } catch (e: any) {
    ElMessage.error(e.message)
  }
}
function close() {
  open.value = false
  if (route.query.guide) {
    const q = { ...route.query }
    delete q.guide
    router.replace({ query: q })
  }
}
watch(() => route.query.guide, (t) => t && start(String(t)), { immediate: true })
</script>
