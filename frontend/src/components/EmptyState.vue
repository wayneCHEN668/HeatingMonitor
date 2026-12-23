<!-- 统一的空状态：小图标 + 现状 + 下一步。图标样式在 styles/main.css，表格空态共用 -->
<template>
  <div class="empty-state" :class="{ compact }">
    <i class="empty-icon" aria-hidden="true" />
    <div class="empty-title">{{ title }}</div>
    <div v-if="hint" class="empty-hint">{{ hint }}</div>
    <div v-if="$slots.default" class="empty-action"><slot /></div>
  </div>
</template>

<script setup lang="ts">
defineProps<{ title: string; hint?: string; compact?: boolean }>()
</script>

<style scoped>
.empty-state { display: flex; flex-direction: column; align-items: center; text-align: center; gap: 4px; padding: 32px 16px; }
.empty-state.compact { padding: 16px 12px; }
.empty-title { font-size: 14px; color: var(--text); }
.empty-hint { font-size: 12px; color: var(--muted); max-width: 52em; line-height: 1.7; }
.empty-action { margin-top: 8px; }
</style>
