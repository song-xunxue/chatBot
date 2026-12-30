/**
 * 对话控制页共用的主动发送与回执提示。
 * 2026-12-30 区分四种投递状态，发送期间拦截重复操作。
 */
import { ref, type Ref } from 'vue'
import type { MessageApi } from 'naive-ui'
import { sendTakeover } from '@/api'

export function useTakeoverSend(oid: Ref<string>, message: Pick<MessageApi, 'success' | 'warning' | 'error'>) {
  const proactiveText = ref('')
  const sending = ref(false)

  async function sendProactive() {
    if (sending.value) return
    const target = oid.value
    const draft = proactiveText.value
    if (!draft.trim()) {
      message.warning('请输入要发送的内容')
      return
    }
    sending.value = true
    try {
      const result = await sendTakeover(target, draft.trim())
      const status = result.status ?? (result.delivered === true ? 'sent' : 'unknown')
      if (status === 'sent') {
        message.success('QQ 已确认发送')
        if (oid.value === target && proactiveText.value === draft) proactiveText.value = ''
      } else if (status === 'partial') {
        message.warning('仅部分内容确认发送，请在 QQ 核对，避免整条重发')
      } else if (status === 'failed') {
        message.error('发送失败，草稿已保留')
      } else {
        message.warning('未收到发送确认，请先在 QQ 核对')
      }
    } catch {
      message.warning('未取得发送结果，请先在 QQ 核对')
    } finally {
      sending.value = false
    }
  }

  return { proactiveText, sending, sendProactive }
}
