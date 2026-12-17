import assert from 'node:assert/strict';
import { chromium } from 'playwright';
import { localStack, mediaLaunchOptions, remotePage, connectRemote } from './browser-fixture.mjs';

const stack = await localStack(), browser = await chromium.launch(mediaLaunchOptions);
const ownMic = '#participants [data-audio-kind=microphone] [role=meter]';
const otherMic = '#participants [data-role=remote]:not(:has([data-audio-kind=microphone])) [role=meter]';
const hostMic = '#participants [data-role=host] [role=meter]';
const waitForMeter = (page, selector, state) => page.waitForFunction(({ selector, state }) => {
  const meter = document.querySelector(selector);
  return state ? meter?.getAttribute('aria-valuetext') === state : Number(meter?.getAttribute('aria-valuenow')) > 0;
}, { selector, state });

try {
  const first = await remotePage(browser, stack.errors), second = await remotePage(browser, stack.errors);
  await connectRemote(first, stack.url, stack.password);
  await connectRemote(second, stack.url, stack.password);
  assert.equal(await first.locator('#remote-audio-monitor [data-audio-kind=microphone]').count(), 0);
  await waitForMeter(first, ownMic, '未开启');
  await waitForMeter(first, otherMic, '未开启');
  await waitForMeter(first, hostMic, '未开启');
  await first.locator('[data-audio-action=microphone]').click();
  await waitForMeter(first, ownMic);
  await waitForMeter(second, otherMic, '未开启');
  await first.locator('#microphone-toggle').click();
  await waitForMeter(first, ownMic);
  await waitForMeter(second, otherMic);
  await first.locator('#host-microphone-toggle').click();
  await waitForMeter(first, hostMic);
  await first.locator('#microphone-toggle').click();
  await waitForMeter(second, otherMic, '未开启');
  assert.deepEqual(stack.errors, []);
  console.log('PASS: participant microphone readings for both remotes and the host; preview stays local.');
} finally { await browser.close(); await stack.close(); }
