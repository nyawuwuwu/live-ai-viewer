import assert from 'node:assert/strict';
import test from 'node:test';
import { parseBatteryBalance, walletValue } from './battery-balance.mjs';

test('parse exact non-negative battery integers, never currency or prices', () => {
  for (const [raw, expected] of [
    ['0',0], ['128',128], ['1,280',1280], ['0.5万',5000], ['1.2万',12000],
    ['1.0001万',10001], ['0.00010万',1], ['3.000',3], ['电池余额：1,280 电池',1280],
    ['2,147,483,647',2147483647], ['214748.3647万',2147483647],
  ]) assert.equal(parseBatteryBalance(raw), expected, raw);
  for (const bad of ['', false, 12, null, '0.25', '-1', '+1', '0.00001万', '0.00019万',
    '1,20', '1,2345', '1234,567', '2,147,483,648', '214748.3648万', '9'.repeat(200),
    '1e7', 'NaN', '1/2', '单价：5', '100 金币','余量 8', '电池余额：3 / 8',
    '中文12', '１２', '1.2亿']) assert.equal(parseBatteryBalance(bad), null, String(bad));
});
test('missing, conflicting, invalid or excessive wallet candidates are unknown, not zero', () => {
  for (const entries of [undefined, [], ['1','2'], ['4','4.1'], Array(13).fill('4')])
    assert.equal(walletValue(entries), null);
  assert.equal(walletValue(['000','0']), 0);
  assert.equal(walletValue(['10,000','1万']), 10000);
});
