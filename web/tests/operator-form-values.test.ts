import assert from 'node:assert/strict';
import { test } from 'node:test';
import { decimalValue, exactUnits, integerValue, utf8Length } from '../src/operatorFormValues.ts';

test('gift budgets accept only exact nonnegative integer minor units', () => {
  for (const text of ['0', '120', '0005', '9007199254740991']) {
    assert.equal(integerValue(text, '金额'), Number(text));
  }
  for (const text of ['', ' ', '2.0', '1e3', '+2', '1,200', '-1', '9007199254740992', '９']) {
    assert.throws(() => integerValue(text, '金额'), /整数/);
  }
  assert.equal(exactUnits(501), '501');
  assert.equal(exactUnits(2 ** 63), '超出浏览器可精确显示的范围');
});

test('timings and ratios apply the field-specific numeric bounds', () => {
  assert.equal(decimalValue('.06', '变化阈值', 0, 1), 0.06);
  assert.equal(decimalValue('0', '变化阈值', 0, 1), 0);
  assert.equal(decimalValue('4.5', '画面间隔', 0, Infinity, true), 4.5);
  for (const text of ['1.0001', 'Infinity', '0x1', '1e-3', '-0.05']) {
    assert.throws(() => decimalValue(text, '变化阈值', 0, 1), /数字/);
  }
  assert.throws(() => decimalValue('0', '画面间隔', 0, Infinity, true), /大于 0/);
  assert.throws(() => integerValue('0', '窗口', 1), /整数/);
  assert.equal(integerValue('1000', '去重窗口', 1, 1000), 1000);
  assert.throws(() => integerValue('1001', '去重窗口', 1, 1000), /1000/);
});

test('persona limits count UTF-8 bytes, not JavaScript string length', () => {
  assert.equal(utf8Length('中文🧪'), 10);
  assert.equal(utf8Length('中'.repeat(1365)), 4095);
  assert.equal(utf8Length('中'.repeat(1366)), 4098);
});
