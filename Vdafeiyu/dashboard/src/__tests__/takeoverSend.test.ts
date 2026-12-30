/**
 * 2026-12-30 验证双端主动发送提示、草稿保护与并发点击。
 */
import { ref } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import { sendTakeover } from '@/api'
import { useTakeoverSend } from '@/composables/useTakeoverSend'

vi.mock('@/api', () => ({ sendTakeover: vi.fn() }))
const send = vi.mocked(sendTakeover)
const message = { success: vi.fn(), warning: vi.fn(), error: vi.fn() }
beforeEach(() => vi.resetAllMocks())

it.each([
  ['sent', 'success'], ['partial', 'warning'], ['unknown', 'warning'], ['failed', 'error'],
] as const)('按 %s 显示回执，仅成功清空草稿', async (status, level) => {
  const form = useTakeoverSend(ref('1'), message)
  form.proactiveText.value = '测试'
  send.mockResolvedValue({ status })
  await form.sendProactive()
  expect(message[level]).toHaveBeenCalledOnce()
  expect(form.proactiveText.value).toBe(status === 'sent' ? '' : '测试')
  expect(form.sending.value).toBe(false)
})

it('挂起期间屏蔽重复提交，旧请求不清空新草稿', async () => {
  const form = useTakeoverSend(ref('1'), message)
  form.proactiveText.value = '旧稿'
  send.mockResolvedValue({ status: 'sent' })
  const first = form.sendProactive()
  form.proactiveText.value = '新稿'
  await Promise.all([first, form.sendProactive()])
  expect(send).toHaveBeenCalledOnce()
  expect(form.proactiveText.value).toBe('新稿')
})

it('HTTP 超时保留草稿并提示核对', async () => {
  const form = useTakeoverSend(ref('1'), message)
  form.proactiveText.value = '测试'
  send.mockRejectedValue(new Error('timeout'))
  await form.sendProactive()
  expect(message.warning).toHaveBeenCalledOnce()
  expect(message.success).not.toHaveBeenCalled()
  expect(form.proactiveText.value).toBe('测试')
})
