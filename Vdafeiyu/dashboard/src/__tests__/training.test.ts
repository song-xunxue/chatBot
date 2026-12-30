/** 2026-12-31 验证分项缺失、留出集与回放入口，切换对象后隐藏旧结果。 */
import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { exportTraining } from '@/api'
import TrainingExport from '@/components/TrainingExport.vue'
import ReplyEvaluation from '@/components/ReplyEvaluation.vue'

vi.mock('@/api', () => ({ exportTraining: vi.fn() }))
vi.mock('naive-ui', async (load) => ({
  ...await load<typeof import('naive-ui')>(),
  useMessage: () => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn() }),
}))

it('保留零分并隐藏未评价项及记忆编号', () => {
  const view = mount(ReplyEvaluation, { props: { value: {
    persona: 97, relevance: 0, factuality: null, naturalness: 92,
    human: { score: 12 }, memory: { hidden: 1, other: -1, unused: 0 },
  } } })
  const text = view.text()
  expect(text).toContain('人设 97 · 相关 0 · 自然 92')
  expect(text).toContain('有帮助 1 / 误用 1 / 未用 1')
  expect(text).toContain('人工 12')
  expect(text).not.toMatch(/事实|hidden/)
})

it.each([true, false])('快照按对象隔离，显示回放和训练数量，移动模式 %s', async mobile => {
  vi.mocked(exportTraining).mockResolvedValueOnce({
    sft: 4, dpo: 1, test: { sft: 0, dpo: 0 }, proactive: 2, manifest: 'snapshot/manifest.json',
    files: ['train/sft.jsonl', 'train/dpo.jsonl'], by_source: { pos: 1, manual: 1, correction: 1, roleplay: 1 },
    skipped: { low_score: 3 },
  })
  const view = mount(TrainingExport, { props: { oid: 'case', mobile } })
  await view.get('button.n-button--primary-type').trigger('click')
  await flushPromises()
  expect(exportTraining).toHaveBeenCalledWith('case', { min_score: 85 })
  expect(view.text()).toContain('SFT 4 条')
  expect(view.text()).toContain('主动消息 2 条')
  expect(view.text()).toContain('独立组不足')
  expect(view.text()).toContain('低分或未评分 · 3')
  expect(view.text()).toContain('replay.py "snapshot/manifest.json"')
  await view.setProps({ oid: 'other' })
  expect(view.text()).not.toContain('manifest.json')
  view.unmount()
})
