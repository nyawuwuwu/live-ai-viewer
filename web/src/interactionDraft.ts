export type InteractionChannel = 'chat' | 'gift'
const DRAFT_TTL_MS = 5 * 60_000

type Budget = { once: number; daily: number; used: number; day: string }
type DraftOutputs = Budget & {
  chat: boolean
  gift: boolean
  revision: number
  budget_unavailable?: boolean
  gift_history?: { delivery: string }[]
}
export type DraftWatch = {
  id: string
  room: string
  source: string
  status: string
  exact_room: boolean
  delivery_room_epoch?: number
  logged_in?: boolean
  allowed: boolean
  can_write: boolean
  runner?: { phase: string }
  owner_message?: { run: string; available?: boolean }
  outputs: DraftOutputs
}
type Mark = {
  revision: number
  epoch: number | undefined
  verified: boolean
  loggedIn: boolean | null
  run: string
  live: boolean
}
export type InteractionDraft = {
  room: string
  id: string
  chat: boolean
  gift: boolean
  expiresAt: number
  budgetKey: string
  mark: Mark | null
}
export type DraftContext = {
  room: string
  watch?: DraftWatch
  startedId: string
  starting: boolean
  blocked: boolean
}

const endStates = new Set(['closed', 'error', 'denied', 'cleanup_unknown', 'offline', 'verify', 'login', 'stopping'])
const budgetKey = (output: DraftOutputs) =>
  JSON.stringify([output.once, output.daily, output.used, output.day, Boolean(output.budget_unavailable)])
const markFor = (watch: DraftWatch): Mark => ({
  revision: watch.outputs.revision,
  epoch: watch.delivery_room_epoch,
  verified: watch.exact_room,
  loggedIn: watch.exact_room && typeof watch.logged_in === 'boolean' ? watch.logged_in : null,
  run: watch.owner_message?.run ?? '',
  live: Boolean(watch.owner_message?.available && watch.runner?.phase === 'running'),
})

export function currentInteractionDraft(
  draft: InteractionDraft | null, ctx: DraftContext, now: number,
): InteractionDraft | null {
  if (!draft || ctx.blocked || ctx.room !== draft.room || now >= draft.expiresAt || !ctx.watch) return null
  const w = ctx.watch
  if (draft.budgetKey !== budgetKey(w.outputs)) return null
  if (!w.id) return draft.id ? null : draft
  if (w.source !== 'page' || w.room !== draft.room || endStates.has(w.status)) return null
  if (!draft.id) {
    // The only idle draft we bind is one observed after this UI's own start ACK.
    if (ctx.startedId !== w.id) return ctx.starting ? draft : null
    return { ...draft, id: w.id, mark: markFor(w) }
  }
  if (draft.id !== w.id || !draft.mark) return null
  const prior = draft.mark
  const next = markFor(w)
  const firstProof = !prior.verified && next.verified &&
    prior.epoch !== undefined && next.epoch === prior.epoch + 1
  if (prior.revision !== next.revision || (prior.epoch !== next.epoch && !firstProof) ||
      (prior.verified && !next.verified) || (prior.loggedIn !== null && prior.loggedIn !== next.loggedIn) ||
      (prior.run && prior.run !== next.run) || (prior.live && !next.live)) return null
  if (prior.epoch === next.epoch && prior.verified === next.verified && prior.loggedIn === next.loggedIn &&
      prior.run === next.run && prior.live === next.live) return draft
  return { ...draft, mark: next }
}

export function toggleInteractionDraft(
  draft: InteractionDraft | null, ctx: DraftContext, channel: InteractionChannel, now: number,
): InteractionDraft | null {
  const w = ctx.watch
  if (!w || ctx.blocked || !ctx.room ||
      (w.id && (w.source !== 'page' || w.room !== ctx.room || endStates.has(w.status)))) return null
  const current = currentInteractionDraft(draft, ctx, now) ?? {
    room: ctx.room, id: w.id, chat: false, gift: false,
    expiresAt: now + DRAFT_TTL_MS, budgetKey: budgetKey(w.outputs), mark: w.id ? markFor(w) : null,
  }
  const next = { ...current, [channel]: !current[channel] }
  return next.chat || next.gift ? next : null
}

export function confirmedInteractionRequest(draft: InteractionDraft | null, ctx: DraftContext, now: number) {
  const current = currentInteractionDraft(draft, ctx, now)
  const w = ctx.watch
  if (!current?.id || !w?.owner_message?.run || !w.owner_message.available || w.runner?.phase !== 'running' ||
      !w.can_write || !w.allowed || !w.exact_room || w.logged_in !== true || ctx.starting ||
      w.delivery_room_epoch === undefined) return null
  const o = w.outputs
  const gift = current.gift && !o.gift
  if (gift && (o.budget_unavailable || o.once <= 0 || o.daily <= o.used || !o.day ||
    o.gift_history?.at(-1)?.delivery === 'unknown')) return null
  if ((!current.chat || o.chat) && !gift) return null
  return {
    id: w.id, revision: o.revision, chat: o.chat || current.chat, gift: o.gift || current.gift,
    confirmation: {
      room: w.room, run: w.owner_message.run, room_epoch: w.delivery_room_epoch,
      budget: gift ? { once: o.once, daily: o.daily, used: o.used, day: o.day } : null,
    },
  }
}
