const REVIEW_PAGE_SIZE = 20;
type ReviewPersistence = 'process_only' | 'private_local_audit';

export type Unknown = {
  execution_id: string;
  proposal_type: 'send_gift' | 'send_message' | 'silence';
  status: 'UNKNOWN_TIMEOUT';
  created_at: number;
  reserved_amount_cents: number;
  currency: string | null;
  manual_review_required: true;
  retry_allowed: false;
  seen_locally_at: number | null;
};

type ReviewSnapshot = {
  records: Unknown[];
  persistence: ReviewPersistence;
  has_more_unreviewed: boolean | null;
};

export function validSeenTime(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 253402300799;
}

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function reviewRow(row: unknown): row is Unknown {
  return object(row) && typeof row.execution_id === 'string' && !!row.execution_id
    && (row.proposal_type === 'send_gift' || row.proposal_type === 'send_message' || row.proposal_type === 'silence')
    && row.status === 'UNKNOWN_TIMEOUT' && row.manual_review_required === true && row.retry_allowed === false
    && validSeenTime(row.created_at) && typeof row.reserved_amount_cents === 'number'
    && Number.isInteger(row.reserved_amount_cents) && row.reserved_amount_cents >= 0
    && (row.currency === null || typeof row.currency === 'string')
    && (row.seen_locally_at === null || validSeenTime(row.seen_locally_at));
}

export function decodeReviewSnapshot(value: unknown): ReviewSnapshot {
  if (!object(value) || !Array.isArray(value.records) || value.records.length > REVIEW_PAGE_SIZE
    || !value.records.every(reviewRow)
    || new Set(value.records.map(row => row.execution_id)).size !== value.records.length
    || (value.persistence !== 'process_only' && value.persistence !== 'private_local_audit'))
    throw new Error('Unconfirmed review snapshot');
  let more: boolean | null = null; // Older servers do not report overflow.
  if (Object.hasOwn(value, 'has_more_unreviewed')) {
    const flag = value.has_more_unreviewed;
    if (typeof flag !== 'boolean' || (flag && (value.records.length !== REVIEW_PAGE_SIZE
      || value.records.some(row => row.seen_locally_at !== null))))
      throw new Error('Unconfirmed review overflow');
    more = flag;
  }
  return { records: value.records, persistence: value.persistence, has_more_unreviewed: more };
}
