import type { OperatorApi } from './api';

type Permissions = { revision: number; chat: boolean; gift: boolean };
export type GiftReviewReceipt = {
  token: string;
  reference: string;
  name: string;
  unit: number;
  quantity: number;
  total: number;
  day: string;
  delivery: 'unknown' | 'pending';
};

export type GiftReviewOptions = {
  gift_review_required?: boolean;
  receipt_in_flight?: boolean;
  review_receipt?: GiftReviewReceipt | null;
};

export function giftReviewGate(outputs: GiftReviewOptions | undefined):
  { kind: 'ready' | 'pending' | 'unavailable' } | { kind: 'receipt'; receipt: GiftReviewReceipt } {
  // A live send has no final receipt to acknowledge, even if an older item exists.
  if (outputs?.receipt_in_flight) return { kind: 'pending' };
  const receipt = outputs?.review_receipt;
  if (receipt != null) {
    if (typeof receipt.token === 'string' && receipt.token.length > 0
        && typeof receipt.reference === 'string' && /^[A-F0-9]{12}$/.test(receipt.reference)
        && typeof receipt.name === 'string' && receipt.name.length > 0
        && typeof receipt.day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(receipt.day)
        && (receipt.delivery === 'unknown' || receipt.delivery === 'pending')
        && [receipt.unit, receipt.quantity, receipt.total].every(n => Number.isSafeInteger(n) && n > 0)
        && receipt.total === receipt.unit * receipt.quantity) {
      return { kind: 'receipt', receipt };
    }
    return { kind: 'unavailable' };
  }
  return { kind: outputs?.gift_review_required ? 'unavailable' : 'ready' };
}

export function acknowledgeDeliveryReceipt(
  api: Pick<OperatorApi, 'post'>, id: string, revision: number, receipt: GiftReviewReceipt,
) {
  return api.post('/v1/watch/gift-review/ack', { id, revision, review_token: receipt.token });
}

export function changeDeliveryPermission(
  api: Pick<OperatorApi, 'post'>, id: string, current: Permissions, channel: 'chat' | 'gift',
) {
  // Revoking must never replay a stale value for the other switch (or require a fresh revision).
  if (current[channel]) return api.post('/v1/watch/permissions/revoke', { id, [channel]: false });
  return api.post('/v1/watch/permissions', {
    id, revision: current.revision, chat: channel === 'chat' || current.chat, gift: channel === 'gift' || current.gift,
  });
}
