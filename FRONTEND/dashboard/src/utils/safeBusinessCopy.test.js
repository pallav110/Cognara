import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  businessAuthorityRows,
  businessMetricFields,
  safeBusinessCopy,
} from './safeBusinessCopy.js';

describe('safeBusinessCopy', () => {
  it('passes through raw text including technical copy', () => {
    assert.equal(
      safeBusinessCopy('orders.customer_id → customers.id'),
      'orders.customer_id → customers.id',
    );
    assert.equal(
      safeBusinessCopy('SUM(orders.amount)'),
      'SUM(orders.amount)',
    );
  });

  it('uses fallback only for empty values', () => {
    assert.equal(safeBusinessCopy('', 'fallback'), 'fallback');
    assert.equal(safeBusinessCopy(null, 'fallback'), 'fallback');
  });
});

describe('businessAuthorityRows', () => {
  it('includes source fact, AI proposal, and approved value', () => {
    const rows = businessAuthorityRows({
      source_fact: 'Verified evidence supports a relationship.',
      ai_proposal: 'Customers relate to orders.',
      approved_value: 'Not approved yet.',
    });
    assert.equal(rows.length, 3);
    assert.equal(rows[1].label, 'AI proposal');
    assert.equal(rows[2].label, 'Approved value');
  });
});

describe('businessMetricFields', () => {
  it('shows only formula (title:summary rendered separately)', () => {
    const rows = businessMetricFields({
      description: 'Revenue',
      business_entity: 'Orders',
      formula_sql: 'SUM(orders.amount)',
    });
    assert.equal(rows.length, 1);
    assert.equal(rows[0].label, 'Formula');
    assert.ok(rows[0].value.includes('SUM'));
  });
});
