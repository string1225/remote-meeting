import { test } from 'node:test';
import assert from 'node:assert/strict';
import { videoRecovery } from '../public/rtc.js';

test('only a persistently late viewer requests a keyframe and reconnects with a cooldown', () => {
  const slow = {}, healthy = {};
  assert.equal(videoRecovery(slow, 0, true, true), undefined);
  assert.equal(videoRecovery(slow, 5000, true, true), 'keyframe');
  assert.equal(videoRecovery(slow, 8000, true, false), undefined);
  assert.equal(videoRecovery(slow, 11000, true, true), undefined);
  assert.equal(videoRecovery(slow, 16000, true, true), 'keyframe');
  assert.equal(videoRecovery(healthy, 18000, true, false), undefined);
  assert.equal(videoRecovery(slow, 24000, true, true), 'restart');
  assert.equal(videoRecovery(slow, 30000, true, true), undefined);
  assert.equal(videoRecovery(slow, 56000, false, true), undefined);
  assert.equal(videoRecovery(slow, 60000, true, true), undefined);
  assert.equal(videoRecovery(slow, 65000, true, true), 'keyframe');
});
