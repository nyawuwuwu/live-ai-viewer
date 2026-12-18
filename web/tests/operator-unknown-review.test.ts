import assert from 'node:assert/strict';
import { test } from 'node:test';
import { decodeReviewSnapshot } from '../src/operatorUnknownReview.ts';

function row(n: number, seen = false) {
  return {
    execution_id: `fixture-${n}`, proposal_type: 'send_gift', status: 'UNKNOWN_TIMEOUT',
    created_at: 21, reserved_amount_cents: 4, currency: 'CNY',
    manual_review_required: true, retry_allowed: false, seen_locally_at: seen ? 22 : null,
  };
}
const initial = {
  persistence: 'private_local_audit',
  records: Array.from({ length: 20 }, (_, n) => row(n)),
};

test('bounded overflow is a distinct server hint, not an inference from a full page', () => {
  assert.equal(decodeReviewSnapshot({ ...initial, has_more_unreviewed: true }).has_more_unreviewed, true);
  assert.equal(decodeReviewSnapshot({ ...initial, has_more_unreviewed: false }).has_more_unreviewed, false);
  assert.equal(decodeReviewSnapshot(initial).has_more_unreviewed, null);
  const viewed = row(1, true);
  const decoded = decodeReviewSnapshot({ ...initial, records: [viewed], has_more_unreviewed: false });
  assert.deepEqual(decoded.records, [viewed]);
  assert.equal(decoded.records[0]?.status, 'UNKNOWN_TIMEOUT');
  assert.equal(decoded.records[0]?.manual_review_required, true);
  assert.equal(decoded.records[0]?.retry_allowed, false);
});

test('rejects wrong flag values and shape/authority claims that cannot be a review window', () => {
  for (const value of [null, 'true', 1, {}, []])
    assert.throws(() => decodeReviewSnapshot({ ...initial, has_more_unreviewed: value }));
  for (const records of [
    [], initial.records.slice(0, 19), [...initial.records, row(22)],
    [row(0, true), ...initial.records.slice(1)], [row(1), ...initial.records.slice(1)],
  ]) assert.throws(() => decodeReviewSnapshot({ ...initial, records, has_more_unreviewed: true }));
  for (const invalid of [
    { ...row(14), status: 'CONFIRMED' }, { ...row(14), retry_allowed: true },
    { ...row(14), manual_review_required: false }, { ...row(14), seen_locally_at: '22' },
    { ...row(14), seen_locally_at: Infinity }, { ...row(14), reserved_amount_cents: '4' },
  ]) assert.throws(() => decodeReviewSnapshot({ ...initial, records: [invalid], has_more_unreviewed: false }));
});
