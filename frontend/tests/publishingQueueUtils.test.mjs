import assert from 'node:assert/strict';
import test from 'node:test';

const {
  canCancelQueueItem,
  filterQueueItems,
  isQueueCancelled,
  isQueueInProgress,
  isQueuePublishingInFlight,
} = await import('../src/publishingQueueUtils.ts');

const sampleItems = [
  {
    id: 101,
    post_id: 55,
    account_id: 1,
    status: 'QUEUED',
    current_step: 'Pending Queue Slot',
    post: { id: 55, caption: 'Summer Launch Drop', filename: 'summer.jpg', media_type: 'IMAGE' },
    account: { id: 1, instagram_username: 'acme_main', business_name: 'Acme Studio', group_name: 'Core' },
  },
  {
    id: 102,
    post_id: 55,
    account_id: 2,
    status: 'PUBLISHING',
    current_step: 'Publishing',
    post: { id: 55, caption: 'Summer Launch Drop', filename: 'summer.jpg', media_type: 'IMAGE' },
    account: { id: 2, instagram_username: 'beta_reels', business_name: 'Beta Media', group_name: 'Growth' },
  },
  {
    id: 103,
    post_id: 88,
    account_id: 3,
    status: 'WAITING_CONTAINER',
    current_step: 'Waiting Container',
    post: { id: 88, caption: 'Product Teaser', filename: 'teaser.mp4', media_type: 'REELS' },
    account: { id: 3, instagram_username: 'gamma_brand', business_name: 'Gamma Co', group_name: 'Core' },
  },
];

test('filterQueueItems matches username, business name, post/campaign details without mutating state', () => {
  const snapshot = JSON.stringify(sampleItems);

  assert.deepEqual(filterQueueItems(sampleItems, '').map((i) => i.id), [101, 102, 103]);
  assert.deepEqual(filterQueueItems(sampleItems, '@beta_reels').map((i) => i.id), [102]);
  assert.deepEqual(filterQueueItems(sampleItems, 'gamma co').map((i) => i.id), [103]);
  assert.deepEqual(filterQueueItems(sampleItems, 'product teaser').map((i) => i.id), [103]);
  assert.deepEqual(filterQueueItems(sampleItems, 'post:88').map((i) => i.id), [103]);
  assert.deepEqual(filterQueueItems(sampleItems, '#101').map((i) => i.id), [101]);
  assert.deepEqual(filterQueueItems(sampleItems, 'summer.jpg').map((i) => i.id), [101, 102]);
  assert.deepEqual(filterQueueItems(sampleItems, 'growth').map((i) => i.id), [102]);
  assert.deepEqual(filterQueueItems(sampleItems, 'nonexistent').map((i) => i.id), []);

  // State must remain completely unchanged after filtering
  assert.equal(JSON.stringify(sampleItems), snapshot);
});

test('status and cancel eligibility helpers distinguish pre-publish, in-flight, and terminal states', () => {
  assert.equal(isQueueInProgress('QUEUED'), true);
  assert.equal(isQueueInProgress('Waiting'), true);
  assert.equal(isQueueInProgress('WAITING_CONTAINER'), true);
  assert.equal(isQueueInProgress('PUBLISHING'), true);
  assert.equal(isQueueInProgress('Cancelled'), false);
  assert.equal(isQueueInProgress('SUCCESS'), false);
  assert.equal(isQueueInProgress('FAILED'), false);

  assert.equal(canCancelQueueItem('QUEUED'), true);
  assert.equal(canCancelQueueItem('Waiting'), true);
  assert.equal(canCancelQueueItem('DOWNLOADING'), true);
  assert.equal(canCancelQueueItem('WAITING_CONTAINER'), true);
  assert.equal(canCancelQueueItem('PUBLISHING'), false);
  assert.equal(canCancelQueueItem('Cancelled'), false);
  assert.equal(canCancelQueueItem('SUCCESS'), false);

  assert.equal(isQueuePublishingInFlight('PUBLISHING'), true);
  assert.equal(isQueueCancelled('Cancelled'), true);
});
