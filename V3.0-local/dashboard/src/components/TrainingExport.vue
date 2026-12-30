<script setup lang="ts">
/** 2026-12-31 双端训练快照导出，分开显示训练、留出、主动消息与回放位置。 */
import { ref, watch } from 'vue'
import { NButton, NCard, NInputNumber, NSpace, NTag, useMessage } from 'naive-ui'
import { exportTraining } from '@/api'

interface Split {
  sft: number
  dpo: number
  by_source: Record<string, number>
}
interface Snapshot extends Split {
  files: string[]
  test?: Split
  manifest?: string
  proactive?: number
  skipped?: Record<string, number>
}
const props = defineProps<{ oid: string, mobile?: boolean }>()
const message = useMessage()
const minScore = ref<number | null>(85)
const loading = ref(false)
const result = ref<Snapshot | null>(null)
const sources = { pos: 'AI', manual: '手动', correction: '纠正', roleplay: '剧本' }
const reasons: Record<string, string> = {
  delivery: '投递不完整', unmatched: '回合错位', duplicate: '重复', low_score: '低分或未评分',
  low_dimension: '分项未过关', empty: '空白或占位', error: '错误文本', inactive: '删除或撤回',
  unanswered: '没有回复', unsupported: '其他消息', proactive: '主动消息',
}
watch(() => props.oid, () => { result.value = null })

async function runExport() {
  const oid = props.oid
  if (loading.value) return
  if (!oid || oid === 'default') {
    message.warning('请先绑定会话')
    return
  }
  loading.value = true
  result.value = null
  try {
    const snapshot = await exportTraining(oid, { min_score: minScore.value ?? 85 })
    if (oid !== props.oid) return
    result.value = snapshot
    message.success(`训练集已导出，SFT ${snapshot.sft} 条，DPO ${snapshot.dpo} 对`)
  } catch {
    message.error('导出失败，请检查服务状态和存储空间')
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <n-card title="训练数据与离线回放">
    <n-space vertical size="medium">
      <n-space align="center">
        <span>最低分</span>
        <n-input-number v-model:value="minScore" :min="0" :max="100"
                        :size="mobile ? 'large' : 'small'" style="width:110px" />
        <n-button type="primary" :size="mobile ? 'large' : 'small'" :loading="loading" @click="runExport">
          导出快照
        </n-button>
      </n-space>
      <div class="hint">最低分用于 AI 和剧本。各来源按两成估算测试量，整段隔离优先。快照含私聊和人设，请仅在本机保管。</div>
      <template v-if="result">
        <n-space align="center" :size="6">
          <b>训练集</b>
          <n-tag type="success" size="small">SFT {{ result.sft }} 条</n-tag>
          <n-tag type="info" size="small">DPO {{ result.dpo }} 对</n-tag>
        </n-space>
        <n-space :size="10">
          <span v-for="(label, key) in sources" :key="key">{{ label }} {{ result.by_source[key] }}</span>
        </n-space>
        <template v-if="result.test">
          <div>测试集 · SFT {{ result.test.sft }} 条 · DPO {{ result.test.dpo }} 对</div>
          <div v-if="!result.test.sft" class="hint">独立组不足，当前没有可回放的测试样本。</div>
          <div class="hint">主动消息 {{ result.proactive }} 条，已单独记录编号。</div>
          <details v-if="result.skipped && Object.keys(result.skipped).length">
            <summary>查看排除原因</summary>
            <div v-for="(count, key) in result.skipped" :key="key">{{ reasons[key] || key }} · {{ count }}</div>
          </details>
        </template>
        <div class="hint">训练文件</div>
        <code v-for="path in result.files" :key="path">{{ path }}</code>
        <template v-if="result.manifest">
          <div class="hint">在本栈 server 目录离线校验与回放</div>
          <code>python app/training/replay.py "{{ result.manifest }}"</code>
        </template>
      </template>
    </n-space>
  </n-card>
</template>

<style scoped>
.hint { color: var(--text-dim); font-size: 12px; line-height: 1.6; }
code { display: block; font-size: 12px; overflow-wrap: anywhere; user-select: all; }
summary { cursor: pointer; }
</style>
