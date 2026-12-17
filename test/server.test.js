import { test } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { WebSocket } from 'ws';
import { createMeetingServer } from '../server/app.js';
import { relayTestEnv } from './relay-fixture.mjs';

const password = '12345678', agentKey = 'test-machine-key-only-32-characters-long';
async function fixture(t, options = {}) {
  const server = createMeetingServer({ ...relayTestEnv, BOOTSTRAP_ADMIN_PASSWORD: password, USERS_FILE: ':memory:', HOST_AGENT_KEY: agentKey, ALLOWED_ORIGINS: '', ...options });
  server.listen(0, '127.0.0.1'); await once(server, 'listening'); t.after(() => server.shutdown());
  const url = `http://127.0.0.1:${server.address().port}`;
  const request = (path, method = 'GET', data, cookie = '', origin = url) => fetch(`${url}/api/${path}`, { method, headers: { Origin: origin, Cookie: cookie, 'Content-Type': 'application/json' }, ...(data === undefined ? {} : { body: JSON.stringify(data) }) });
  const login = (username = 'admin', secret = password) => request('login', 'POST', { username, password: secret });
  async function client({ agent = false, media = false, cookie = '', ticket, key = agentKey, origin = url } = {}) {
    const ws = new WebSocket(url.replace('http:', 'ws:') + (media ? agent ? '/agent-media' : '/media' : agent ? '/agent' : '/ws'), { origin, headers: agent ? { Authorization: `Bearer ${key}` } : { Cookie: cookie } });
    const inbox = [], waiters = [];
    ws.on('message', (raw, binary) => { const m = binary ? { type: 'binary', raw } : JSON.parse(raw); const i = waiters.findIndex(w => w.type === m.type); if (i >= 0) { const [w] = waiters.splice(i, 1); clearTimeout(w.timer); w.resolve(m); } else inbox.push(m); });
    const next = type => { const i = inbox.findIndex(m => m.type === type); if (i >= 0) return Promise.resolve(inbox.splice(i, 1)[0]); return new Promise((resolve, reject) => { waiters.push({ type, resolve, timer: setTimeout(() => reject(new Error(`Missing ${type}`)), 2500) }); }); };
    await once(ws, 'open');
    const send = m => ws.send(JSON.stringify(m)); if (ticket) send({ type: 'join', ticket });
    return { ws, next, send, inbox };
  }
  const reserve = cookie => request('connect', 'POST', undefined, cookie);
  return { server, url, request, login, client, reserve };
}
const cookieOf = response => response.headers.get('set-cookie').split(';')[0];

test('machine health exposes registration only to the authenticated host without browser origins', async t => {
  const f = await fixture(t);
  const url = f.url + '/api/agent/status';
  assert.equal((await fetch(url)).status, 401);
  assert.equal((await fetch(url, { headers: { Authorization: 'Bearer ' + agentKey, Origin: f.url } })).status, 401);
  const headers = { Authorization: 'Bearer ' + agentKey };
  assert.deepEqual(await (await fetch(url, { headers })).json(), { online: false, hostId: null, state: 'offline', participants: 0 });
  const host = await f.client({ agent: true }); const joined = await host.next('joined');
  const status = await (await fetch(url, { headers })).json();
  assert.equal(status.online, true); assert.equal(status.hostId, joined.self.id);
  assert.equal(JSON.stringify(status).includes(agentKey), false);
  assert.equal((await fetch(url, { method: 'POST', headers })).status, 405);
});

test('password authentication, no anonymous admission, host machine key and origin validation', async t => {
  const f = await fixture(t);
  assert.equal((await f.login('admin', 'wrong')).status, 401);
  assert.equal((await f.request('connect', 'POST')).status, 401);
  assert.equal((await f.request('host-status')).status, 401);
  const cookie = cookieOf(await f.login());
  assert.equal((await f.reserve(cookie)).status, 503);
  await assert.rejects(f.client({ agent: true, key: 'wrong' }), /401/);
  await assert.rejects(f.client(), /401/);
  await assert.rejects(f.client({ cookie, origin: 'https://attacker.example' }), /401/);
  const host = await f.client({ agent: true }); assert.equal((await host.next('joined')).self.role, 'host');
  await assert.rejects(f.client({ agent: true }), /409/);
  assert.equal((await f.request('connect', 'POST', undefined, cookie, 'https://attacker.example')).status, 403);
  const page = await fetch(f.url); assert.match(page.headers.get('content-security-policy'), /frame-ancestors 'none'/);
  assert.equal((await fetch(`${f.url}/.env`)).status, 404);
  assert.equal((await f.request('rooms', 'POST', undefined, cookie)).status, 410);
});

test('two authenticated control panels, isolated tickets and validated camera commands', async t => {
  const f = await fixture(t); const host = await f.client({ agent: true }); const hj = await host.next('joined');
  const aCookie = cookieOf(await f.login()), bCookie = cookieOf(await f.login()), cCookie = cookieOf(await f.login());
  const a = await (await f.reserve(aCookie)).json(), b = await (await f.reserve(bCookie)).json();
  assert.equal((await f.reserve(cCookie)).status, 409);
  const wrong = await f.client({ cookie: bCookie, ticket: a.ticket }); assert.equal((await wrong.next('error')).code, 'AUTH');
  const ar = await f.client({ cookie: aCookie, ticket: a.ticket }); const aj = await ar.next('joined');
  assert.equal(aj.peers.length, 1); assert.equal(aj.peers[0].role, 'host'); assert.equal(JSON.stringify(aj).includes(agentKey), false);
  const br = await f.client({ cookie: bCookie, ticket: b.ticket }); const bj = await br.next('joined'); assert.equal(bj.peers.length, 2);
  const duplicate = await f.client({ cookie: aCookie, ticket: a.ticket }); assert.equal((await duplicate.next('error')).code, 'FULL');
  ar.send({ type: 'control', data: { type: 'viewport', camera: 0, zoom: 2, x: 0, y: 1, media: 'ignored' } });
  const command = await host.next('control'); assert.equal(command.from, aj.self.id);
  assert.deepEqual(command.data, { type: 'viewport', camera: 0, zoom: 2, x: 0.25, y: 0.75 });
  assert.equal(aj.mediaTransport, 'relay');
  assert.equal(aj.iceTransportPolicy, 'relay');
  assert.equal(JSON.stringify(aj).includes(relayTestEnv.TURN_SECRET), false);
  assert.equal((await (await f.request('health')).json()).transport, 'relay');
  host.send({ type: 'host-state', state: 'capturing', cameras: [{ width: 3840, height: 2160, label: 'Camera 1' }] });
  assert.equal((await ar.next('host-state')).cameras[0].width, 3840);
  ar.send({ type: 'host-state', state: 'error', message: 'spoofed' });
  assert.equal((await (await f.request('host-status', 'GET', undefined, aCookie)).json()).state, 'capturing');
  ar.send({ type: 'leave' }); await host.next('peer-left');
  assert.equal((await f.reserve(cCookie)).status, 201);
  br.send({ type: 'control', data: { type: 'camera-stop', media: 'ignored' } });
  const stop = await host.next('control'); assert.equal(stop.from, bj.self.id); assert.deepEqual(stop.data, { type: 'camera-stop' });
});

test('remote reconnect and host reconnect keep the persistent access model', async t => {
  const f = await fixture(t); let host = await f.client({ agent: true }); await host.next('joined');
  const cookie = cookieOf(await f.login()); const { ticket } = await (await f.reserve(cookie)).json();
  let remote = await f.client({ cookie, ticket }); const before = await remote.next('joined');
  remote.ws.terminate(); await host.next('peer-left');
  remote = await f.client({ cookie, ticket }); assert.equal((await remote.next('joined')).self.id, before.self.id);
  host.ws.terminate(); await remote.next('peer-left'); assert.equal((await remote.next('host-state')).state, 'offline');
  host = await f.client({ agent: true }); assert.equal((await host.next('joined')).peers.length, 1);
  assert.equal((await remote.next('peer-joined')).peer.role, 'host');
});

test('microphone readings identify the authenticated sender and do not reuse the host media route', async t => {
  const f = await fixture(t); const host = await f.client({ agent: true }); await host.next('joined');
  const firstCookie = cookieOf(await f.login()), secondCookie = cookieOf(await f.login());
  const { ticket: firstTicket } = await (await f.reserve(firstCookie)).json(), { ticket: secondTicket } = await (await f.reserve(secondCookie)).json();
  const first = await f.client({ cookie: firstCookie, ticket: firstTicket }); const firstJoined = await first.next('joined');
  first.send({ type: 'microphone-reading', enabled: true, level: 0.25 });
  first.send({ type: 'control', data: { type: 'camera-stop' } }); await host.next('control');
  const second = await f.client({ cookie: secondCookie, ticket: secondTicket }); const secondJoined = await second.next('joined');
  assert.deepEqual(secondJoined.peers.find(peer => peer.id === firstJoined.self.id).microphone, { enabled: true, level: 0.25 });

  second.send({ type: 'signal', to: firstJoined.self.id, channel: 'remote-media', data: { media: { audio: true } } });
  second.send({ type: 'microphone-reading', enabled: true, level: 2 });
  second.send({ type: 'microphone-reading', id: firstJoined.self.id, enabled: false, level: 0.25 });
  assert.deepEqual(await first.next('microphone-reading'), { type: 'microphone-reading', id: secondJoined.self.id, microphone: { enabled: false, level: null } });
  assert.equal(first.inbox.some(message => message.type === 'signal'), false);

  first.ws.terminate(); await second.next('peer-left');
  const rejoined = await f.client({ cookie: firstCookie, ticket: firstTicket }); await rejoined.next('joined');
  const returned = await second.next('peer-joined');
  assert.equal(returned.peer.id, firstJoined.self.id);
  assert.equal(returned.peer.microphone, undefined);
});

test('the remote voice channel admits one audio section and only TURN candidates between different remotes', async t => {
  const f = await fixture(t); const host = await f.client({ agent: true }); const hostId = (await host.next('joined')).self.id;
  async function joinRemote() {
    const cookie = cookieOf(await f.login()), { ticket } = await (await f.reserve(cookie)).json();
    const remote = await f.client({ cookie, ticket });
    return { ...remote, id: (await remote.next('joined')).self.id };
  }
  const first = await joinRemote(), second = await joinRemote();
  const [offerer, answerer] = first.id < second.id ? [first, second] : [second, first];
  const signal = (from, to, data) => from.send({ type: 'signal', to, channel: 'peer-audio', data });
  const relay = 'candidate:1 1 UDP 1 203.0.113.1 3478 typ relay', direct = 'candidate:2 1 UDP 1 192.0.2.1 1234 typ host';
  const audioSdp = 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n';
  const offer = { description: { type: 'offer', sdp: `${audioSdp}a=${direct}\r\na=${relay}\r\n` } };
  signal(host, answerer.id, offer);
  signal(offerer, offerer.id, offer);
  signal(offerer, hostId, offer);
  signal(offerer, answerer.id, offer);
  const forwarded = await answerer.next('signal');
  assert.deepEqual(forwarded, { type: 'signal', from: offerer.id, channel: 'peer-audio', data: { description: { type: 'offer', sdp: `${audioSdp}a=${relay}\r\n` } } });
  const answer = { description: { type: 'answer', sdp: audioSdp } };
  signal(answerer, offerer.id, answer);
  assert.deepEqual((await offerer.next('signal')).data, answer);
  const candidate = { candidate: relay, sdpMid: '0', sdpMLineIndex: 0 };
  signal(answerer, offerer.id, { candidate: { ...candidate, candidate: direct } });
  signal(answerer, offerer.id, { candidate: { ...candidate, sdpMLineIndex: 1 } });
  signal(answerer, offerer.id, { candidate });
  assert.deepEqual((await offerer.next('signal')).data, { candidate });
  signal(answerer, offerer.id, { restart: true });
  assert.deepEqual((await offerer.next('signal')).data, { restart: true });
  signal(offerer, answerer.id, { description: { type: 'offer', sdp: audioSdp + 'm=video 9 UDP/TLS/RTP/SAVPF 96\r\n' } });
  assert.equal((await offerer.next('error')).code, 'INVALID');
  assert.equal(host.inbox.some(message => message.type === 'signal'), false);
  assert.equal(answerer.inbox.some(message => message.type === 'signal'), false);
});

test('account roles and password reset disconnect only that user, preserving the other participant', async t => {
  const f = await fixture(t); const host = await f.client({ agent: true }); const hj = await host.next('joined');
  const login = await f.login(), admin = cookieOf(login), administrator = (await login.json()).user;
  assert.match(login.headers.get('set-cookie'), /HttpOnly; SameSite=Strict/);
  assert.equal((await f.request('users', 'POST', { username: 'bad', password: '12345' }, admin)).status, 400);
  const user = (await (await f.request('users', 'POST', { username: 'operator', password: '654321' }, admin)).json()).user;
  assert.equal(user.hash, undefined);
  const cookie = cookieOf(await f.login('operator', '654321'));
  assert.equal((await f.request('users', 'GET', undefined, cookie)).status, 403);
  const tokenA = await (await f.reserve(cookie)).json(), tokenB = await (await f.reserve(admin)).json();
  const a = await f.client({ cookie, ticket: tokenA.ticket }); await a.next('joined');
  const b = await f.client({ cookie: admin, ticket: tokenB.ticket }); const bj = await b.next('joined');
  assert.equal((await f.request(`users/${administrator.id}`, 'DELETE', undefined, admin)).status, 400);
  assert.equal((await f.request(`users/${administrator.id}`, 'PATCH', { enabled: false }, admin)).status, 400);
  assert.equal((await f.request(`users/${user.id}`, 'PATCH', { password: '987654' }, admin)).status, 200);
  await a.next('ended'); await b.next('peer-left'); assert.equal((await f.reserve(cookie)).status, 401);
  assert.equal((await f.login('operator', '654321')).status, 401);
  const fresh = cookieOf(await f.login('operator', '987654'));
  assert.equal((await f.request(`users/${user.id}`, 'PATCH', { enabled: false }, admin)).status, 200);
  assert.equal((await f.reserve(fresh)).status, 401);
  assert.equal((await f.login('operator', '987654')).status, 401);
  assert.equal((await f.request(`users/${user.id}`, 'DELETE', undefined, admin)).status, 200);
  b.send({ type: 'control', data: { type: 'camera-start' } }); assert.equal((await host.next('control')).from, bj.self.id);
  await f.request('logout', 'POST', undefined, admin); await b.next('ended'); assert.equal((await f.reserve(admin)).status, 401);
});

test('login throttle and secure scoped cookie; relay uses authenticated signaling', async t => {
  const f = await fixture(t, { TRUST_PROXY: 'true', COOKIE_PATH: '/meeting/' });
  const response = await fetch(`${f.url}/api/login`, { method: 'POST', headers: { Origin: f.url, 'Content-Type': 'application/json', 'X-Forwarded-Proto': 'https' }, body: JSON.stringify({ username: 'admin', password }) });
  assert.match(response.headers.get('set-cookie'), /Path=\/meeting\/; HttpOnly; SameSite=Strict; Max-Age=28800; Secure/);
  const host = await f.client({ agent: true }); const joined = await host.next('joined');
  assert.equal(joined.mediaTransport, 'relay');
  for (let i = 0; i < 10; i++) assert.equal((await f.login('admin', 'wrong')).status, 401);
  assert.equal((await f.login()).status, 429);
});

test('duplex media permissions and live playback assets', async t => {
  const f = await fixture(t), response = await fetch(f.url);
  assert.equal(response.headers.get('permissions-policy'), 'camera=(self), microphone=(self)');
  assert.match(response.headers.get('content-security-policy'), /media-src 'self' blob:/);
  for (const path of ['rtc.js', 'media.js', 'audio-meter.js', 'playback-controls.js']) assert.equal((await fetch(f.url + '/' + path)).status, 200);
});

test('relay signaling is restricted to the host; camera and microphone commands are independent', async t => {
 const f=await fixture(t), host=await f.client({agent:true}), hj=await host.next('joined');
 const cookie=cookieOf(await f.login()), {ticket}=await(await f.reserve(cookie)).json();
 const remote=await f.client({cookie,ticket}), rj=await remote.next('joined');
 host.send({type:'signal',to:rj.self.id,channel:'host-media',data:{description:{type:'offer',sdp:'v=0'},ignored:'drop'}});
 assert.deepEqual((await remote.next('signal')).data,{description:{type:'offer',sdp:'v=0'}});
 remote.send({type:'signal',to:hj.self.id,channel:'host-media',data:{description:{type:'answer',sdp:'v=0'}}});assert.equal((await host.next('signal')).from,rj.self.id);
 for(const type of ['camera-start','camera-stop','microphone-start','microphone-stop']){remote.send({type:'control',data:{type}});assert.deepEqual((await host.next('control')).data,{type});}
 await assert.rejects(f.client({media:true,cookie}),/401/);
 const secondCookie=cookieOf(await f.login()), token=await(await f.reserve(secondCookie)).json(),other=await f.client({cookie:secondCookie,ticket:token.ticket});const oj=await other.next('joined');
 remote.send({type:'signal',to:oj.self.id,channel:'host-media',data:{description:{type:'answer',sdp:'v=0'}}});
 await new Promise(r=>setTimeout(r,40));assert.equal(other.inbox.some(m=>m.type==='signal'),false);
 remote.send({type:'signal',to:hj.self.id,channel:'host-media',data:{description:{type:'offer',sdp:'v=0'}}});assert.equal((await remote.next('error')).code,'INVALID');
});

test('quality controls are validated and receiver diagnostics contain only bounded numbers', async t => {
  const f = await fixture(t), host = await f.client({ agent: true }), hostJoined = await host.next('joined');
  const cookie = cookieOf(await f.login()), { ticket } = await (await f.reserve(cookie)).json();
  const remote = await f.client({ cookie, ticket }), joined = await remote.next('joined');
  const recovery = { type: 'signal', to: hostJoined.self.id, channel: 'host-media', data: { keyframe: true } };
  remote.send({ ...recovery, channel: 'remote-media' });
  remote.send(recovery);
  assert.deepEqual(await host.next('signal'), { type: 'signal', from: joined.self.id, channel: 'host-media', data: { keyframe: true } });
  remote.send(recovery);
  remote.send({ type: 'control', data: { type: 'video-profile', profile: '1080p60' } });
  remote.send({ type: 'control', data: { type: 'video-profile', profile: '1080p30', ignored: 'drop' } });
  assert.deepEqual((await host.next('control')).data, { type: 'video-profile', profile: '1080p30' });
  remote.send({ type: 'media-stats', data: { incomingKbps: 600, displayFps: 29, rttMs: 40, jitterBufferMs: 30, lossPercent: -1, decodeMs: 'fake', secret: 'drop' } });
  assert.deepEqual(await host.next('media-stats'), { type: 'media-stats', from: joined.self.id, data: { incomingKbps: 600, displayFps: 29, jitterBufferMs: 30, rttMs: 40 } });
  assert.equal(host.inbox.some(message => message.type === 'signal'), false);
});
