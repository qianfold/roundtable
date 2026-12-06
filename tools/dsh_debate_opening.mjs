// 仅由圆桌的辩论首答 headless 进程加载。每个模型步骤可以包含一批工具调用。
export const name = 'roundtable-debate-opening'
export const inject = ['headlessStartup']

export function apply(ctx, { budgetSeconds, webFirst = false }) {
  if (budgetSeconds !== null && (!Number.isFinite(budgetSeconds) || budgetSeconds < 0)) {
    throw new TypeError('budgetSeconds must be null or a non-negative duration')
  }
  const deadline = budgetSeconds === null ? Infinity : performance.now() + budgetSeconds * 1000
  let owner, turn, timer, restoreTools, removeReminder, restoreFirstBatch
  let steps = 0, started = false

  function endFirstBatch() {
    restoreFirstBatch?.()
    restoreFirstBatch = undefined
  }

  function wrapUp() {
    if (turn === undefined || restoreTools) return
    endFirstBatch()
    restoreTools = owner.ctx.tools.restrict({ allow: [] })
    removeReminder = owner.ctx.systemPrompt.context({
      name: 'roundtable-debate-opening-wrap-up', order: 1000, required: true,
      text: '本次首轮查证已结束。请依据已有材料直接给出本轮最终答复，保留尚未核实的事项，并遵循原任务的输出格式。'
    })
  }

  function finish() {
    clearTimeout(timer)
    turn = undefined
    endFirstBatch()
    removeReminder?.()
    restoreTools?.()
    removeReminder = restoreTools = undefined
  }

  ctx.on('agent/created', async ({ agent }) => {
    const requested = ctx.headlessStartup.sessionId
    if (!owner && agent.session.header.origin !== 'subagent' && (!requested || agent.id === requested)) {
      owner = agent
      if (!webFirst) return
      // agent/created is awaited before the first tool snapshot, including resumed sessions.
      const web = agent.ctx.get('web')
      if (!web) return
      const provider = agent.model?.current()?.provider
      const ready = []
      for (const [tool, check] of [['web_search', 'searchReady'], ['web_fetch', 'fetchReady']]) {
        if (!agent.ctx.tools.get(tool, agent) || !web[check]) continue
        try {
          if (await web[check](provider)) ready.push(tool)
        } catch {
          // An unavailable provider leaves the other web tool or the normal local fallback available.
        }
      }
      if (ready.length) restoreFirstBatch = agent.ctx.tools.restrict({ allow: ready })
    }
  })
  ctx.on('session/event', (session, event) => {
    if (!owner || session !== owner.session) return
    if (event.type === 'turn/start' && !started) {
      started = true
      turn = event.data.turn
      if (Number.isFinite(deadline)) {
        const remaining = deadline - performance.now()
        if (remaining <= 0) wrapUp()
        else {
          timer = setTimeout(wrapUp, remaining)
          timer.unref()
        }
      }
    } else if ((event.type === 'step/end' || event.type === 'turn/end') && event.data.turn === turn) {
      if (event.type === 'turn/end') finish()
      // DSH 在 pre-step 之前已取得工具快照。上一批工具结算后收起，下一步才会看到空列表。
      else {
        endFirstBatch()
        if (++steps >= 3 || performance.now() >= deadline) wrapUp()
      }
    }
  })
  ctx.on('dispose', finish)
}
