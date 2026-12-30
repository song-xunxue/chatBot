<script setup lang="ts">
/** 2026-12-31 分开展示原回复的分项评价与人工反馈，未知值保持空缺。 */
import { computed } from 'vue'

interface Evaluation {
  persona: number | null
  relevance: number | null
  factuality: number | null
  naturalness: number | null
  human: { score: number | null }
  memory: Record<string, number>
}
const props = defineProps<{ value: Evaluation }>()
const labels = { persona: '人设', relevance: '相关', factuality: '事实', naturalness: '自然' } as const
const summary = computed(() => {
  const item = props.value
  const parts: string[] = []
  for (const key of Object.keys(labels) as (keyof typeof labels)[]) {
    if (item[key] != null) parts.push(`${labels[key]} ${item[key]}`)
  }
  const votes = Object.values(item.memory)
  if (votes.length) {
    const count = (sign: number) => votes.filter(v => v === sign).length
    parts.push(`记忆 有帮助 ${count(1)} / 误用 ${count(-1)} / 未用 ${count(0)}`)
  }
  if (item.human.score != null) parts.push(`人工 ${item.human.score}`)
  return parts.join(' · ')
})
</script>

<template>
  <div v-if="summary" class="evaluation">{{ summary }}</div>
</template>

<style scoped>
.evaluation { margin-top: 3px; font-size: 12px; color: var(--text-dim); line-height: 1.5; }
</style>
