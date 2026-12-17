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
const waitForTwoTalkers = page => page.waitForFunction(async () => {
  const connected = window.testPeers.filter(peer => peer.connectionState === 'connected');
  const received = await Promise.all(connected.map(async peer => [...(await peer.getStats()).values()].some(report => report.type === 'inbound-rtp' && report.kind === 'audio' && report.totalAudioEnergy > 0)));
  const players = [...document.querySelectorAll('#remote-audio audio')];
  return received.filter(Boolean).length === 2 && players.length === 2 && players.every(player => !player.paused && !player.muted);
});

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
  await second.locator('#microphone-toggle').click();
  await Promise.all([first, second, stack.host].map(waitForTwoTalkers));
  for (const page of [first, second]) {
    const routing = await page.evaluate(async () => {
      const peerAudio = window.testPeers.find(peer => peer.connectionState === 'connected' && peer.getTransceivers().length === 1 && peer.getTransceivers()[0].receiver.track.kind === 'audio');
      const stats = await peerAudio.getStats();
      const transport = [...stats.values()].find(report => report.type === 'transport' && report.selectedCandidatePairId);
      const pair = stats.get(transport.selectedCandidatePairId);
      return { send: peerAudio.getSenders().map(sender => sender.track?.kind), local: stats.get(pair.localCandidateId).candidateType, remote: stats.get(pair.remoteCandidateId).candidateType };
    });
    assert.deepEqual(routing, { send: ['audio'], local: 'relay', remote: 'relay' });
  }
  await first.evaluate(() => window.testSockets.find(socket => socket.readyState === 1).close());
  await first.waitForFunction(() => window.testSockets.length >= 2 && window.controlDiagnostics().connected);
  await Promise.all([first, second, stack.host].map(waitForTwoTalkers));
  await first.locator('#microphone-toggle').click();
  await waitForMeter(second, otherMic, '未开启');
  await first.waitForFunction(() => window.testPeers.filter(peer => peer.connectionState === 'connected').every(peer => !peer.getSenders().some(sender => sender.track?.kind === 'audio')));
  await second.locator('#leave').click();
  await second.waitForFunction(() => !window.controlDiagnostics().connected);
  await first.waitForFunction(() => document.querySelectorAll('#participants [data-role=remote]').length === 1 && !document.querySelector('#remote-audio audio[data-role=remote]'));
  await first.waitForFunction(() => !document.querySelector('#remote-audio audio[data-role=host]')?.paused && !!document.querySelector('#remote-audio audio[data-role=host]')?.srcObject);
  assert.deepEqual(stack.errors, []);
  console.log('PASS: three-way audio, TURN-only remote voice, reconnect, microphone meters and local-only preview.');
} finally { await browser.close(); await stack.close(); }
