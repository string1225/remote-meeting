"""Native capture and a single shared H264/Opus encoder; JSON signaling only."""
import asyncio
import importlib.util
import json
import math
import pathlib
import queue
import sys
import threading
import time
from fractions import Fraction

import av
import cv2
import numpy as np
from aiortc import RTCBundlePolicy, RTCConfiguration, RTCPeerConnection, RTCRtpSender, RTCSessionDescription, MediaStreamTrack
from aiortc.sdp import candidate_from_sdp, SessionDescription
from audio_capture import Microphone, OpusPackets, microphones
from relay import enforce_relay, ice_servers
from udp_ice import UdpIceMux
from rtc_flow import SINGLE_VIDEO_BITRATE, MAX_FRAME_AGE, UdpVideoRate, video_budget, video_framerate, pace_peer, capture_ntp

spec = importlib.util.spec_from_file_location('capture', pathlib.Path(__file__).with_name('virtual-camera.py'))
capture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture)
output_lock = threading.Lock()
VIDEO_BITRATE = SINGLE_VIDEO_BITRATE

def emit(**data):
    with output_lock:
        print(json.dumps(data), flush=True)


class Subscription(MediaStreamTrack):
    def __init__(self, source):
        super().__init__()
        self.kind, self.source = source.kind, source
        self.queue = asyncio.Queue(maxsize=8 if self.kind == 'video' else 3)
        self.capture_ntp = None
        self.send_monotonic = None
        self.dropped = 0
        self.pacer = None
        self.sending_keyframe = False
        self.waiting_keyframe = self.kind == 'video'
        source.listeners.add(self)
        if self.waiting_keyframe: source.keyframe()

    def deliver(self, value):
        if self.kind == 'video':
            if self.queue.full():
                self.dropped += self.queue.qsize()
                while not self.queue.empty(): self.queue.get_nowait()
                self.waiting_keyframe = True
            if self.waiting_keyframe:
                if not value[4]:
                    self.dropped += 1
                    if not self.pacer: self.source.keyframe()
                    return
                self.waiting_keyframe = False
        elif self.queue.full(): self.queue.get_nowait()
        self.queue.put_nowait(value)

    async def recv(self):
        while True:
            data, pts, base, created, keyframe, buffered = await self.queue.get()
            sent_at = created if buffered else float(pts * base)
            if self.kind != 'video' or (time.monotonic() - created <= MAX_FRAME_AGE and
                    (not self.pacer or self.pacer.can_start(len(data), sent_at, keyframe))): break
            self.discard_video()
        packet = av.Packet(data)
        packet.pts = packet.dts = pts
        packet.time_base = base
        self.capture_ntp = capture_ntp(pts, base)
        self.send_monotonic = sent_at
        self.sending_keyframe = keyframe
        return packet

    def discard_video(self):
        if self.kind != 'video': return
        self.dropped += 1 + self.queue.qsize()
        while not self.queue.empty(): self.queue.get_nowait()
        self.waiting_keyframe = True
        if not self.pacer: self.source.keyframe()

    def stop(self):
        super().stop()
        self.source.listeners.discard(self)


class Broadcast:
    def __init__(self, kind, loop, keyframe=lambda: None):
        self.kind, self.loop = kind, loop
        self.keyframe = keyframe
        self.listeners = set()

    def publish(self, packet, buffered=False):
        value = (bytes(packet), packet.pts, packet.time_base, time.monotonic(), packet.is_keyframe, buffered)
        def deliver():
            for listener in tuple(self.listeners):
                listener.deliver(value)
        self.loop.call_soon_threadsafe(deliver)


def output_dimensions(width, height, settings):
    # Bound the actual primary source, including after a device/PIP swap. Keep
    # its aspect ratio and never enlarge a low-resolution source for encoding.
    limit = (1920, 1080) if settings.get('profile') == '1080p30' else (1280, 720)
    scale = min(1, limit[0] / width, limit[1] / height,
                settings['width'] / width, settings['height'] / height)
    return tuple(max(2, min(int(source) // 2 * 2, int(bound) // 2 * 2, round(source * scale / 2) * 2))
                 for source, bound in [(width, settings['width']), (height, settings['height'])])


def video_encoder(width, height, fps, preferred='auto', bitrate=VIDEO_BITRATE):
    errors = []
    for name in (['h264_qsv', 'h264_mf'] if preferred == 'auto' else [preferred]):
        try:
            codec = av.CodecContext.create(name, 'w')
            codec.width, codec.height, codec.bit_rate = width, height, bitrate
            codec.time_base, codec.framerate = Fraction(1, 90000), Fraction(fps)
            codec.pix_fmt = 'nv12' if name in ('h264_qsv', 'h264_mf') else 'yuv420p'
            codec.thread_count, codec.gop_size, codec.max_b_frames = 2, fps, 0
            if name == 'h264_mf':
                # Require a hardware MFT; never silently select MF software encoding.
                codec.options = {'hw_encoding': '1', 'scenario': 'video_conference',
                                 'rate_control': 'cbr', 'quality': '0'}
            else:
                codec.options = ({'preset': 'veryfast', 'tune': 'zerolatency', 'profile': 'baseline', 'x264-params': f'repeat-headers=1:keyint={fps}:min-keyint={fps}:scenecut=0'}
                                 if name == 'libx264' else {'preset': 'veryfast', 'look_ahead': '0', 'async_depth': '1', 'profile': 'baseline', 'repeat_pps': '1'})
                codec.options.update(maxrate=str(bitrate), bufsize=str(max(round(bitrate / fps * 1.25), bitrate // 8)))
            if name == 'h264_qsv': codec.options.update(low_delay_brc='1', max_frame_size=str(max(4096, round(bitrate / fps / 4))))
            codec.open()
            # Some drivers defer device initialization until the first frame.
            frame = av.VideoFrame(width, height, 'yuv420p')
            frame.pts, frame.time_base = 0, Fraction(1, 90000)
            codec.encode(frame)
            return codec, name
        except Exception as error:
            errors.append(f'{name}: {error}')
    raise RuntimeError('; '.join(errors))


class LiveVideoEncoder:
    def __init__(self, width, height, fps, preferred, bitrate):
        self.width, self.height, self.fps = width, height, fps
        self.codec, self.name = video_encoder(width, height, fps, preferred, bitrate)
        self.reconfigured_at = float('-inf')
        self.last_input = self.last_output = None
        self.waiting_keyframe = self.request_keyframe = True

    def encode(self, frame, bitrate):
        now = time.monotonic()
        changed = abs(self.codec.bit_rate - bitrate) > self.codec.bit_rate * 0.15
        if self.last_input is None or now - self.last_input > 1.5:
            self.last_output = now
        self.last_input = now
        if self.name == 'h264_mf' and changed and now - self.reconfigured_at >= 2:
            self.codec = None
            self.codec, _ = video_encoder(self.width, self.height, self.fps, self.name, bitrate)
            self.reconfigured_at = now
            self.waiting_keyframe = self.request_keyframe = True
        elif self.name != 'h264_mf' and changed:
            self.codec.bit_rate = bitrate
        if self.request_keyframe:
            frame.pict_type = av.video.frame.PictureType.I
            self.request_keyframe = False
        packets = list(self.codec.encode(frame))
        now = time.monotonic()
        fresh = []
        for packet in packets:
            if packet.pts in (None, 0) or packet.time_base is None: continue
            if self.name == 'h264_mf' and now - float(packet.pts * packet.time_base) > 1.5:
                if not self.waiting_keyframe: self.request_keyframe = True
                self.waiting_keyframe = True
                continue
            if self.waiting_keyframe and not packet.is_keyframe: continue
            self.waiting_keyframe = False
            fresh.append(packet)
        if fresh: self.last_output = now
        elif now - self.last_output > 2.5:
            raise RuntimeError(f'{self.name} did not produce usable H.264 frames')
        return fresh


class Devices:
    def __init__(self, config, loop):
        self.config, self.loop = config, loop
        self.force_keyframe = threading.Event()
        self.keyframe_at, self.target_bitrate = 0, VIDEO_BITRATE
        self.video_ceiling = VIDEO_BITRATE
        self.target_fps = self.config['output']['fps']
        self.video, self.audio = Broadcast('video', loop, self.request_keyframe), Broadcast('audio', loop)
        self.camera_stop, self.audio_stop = threading.Event(), threading.Event()
        self.camera_thread = self.audio_thread = None
        self.view = dict(zoom=1, x=0.5, y=0.5)
        self.version = 0

    def request_keyframe(self):
        now = time.monotonic()
        if now - self.keyframe_at >= 0.3:
            self.keyframe_at = now
            self.force_keyframe.set()

    def camera_start(self, reset_view=True):
        if self.camera_thread and self.camera_thread.is_alive(): return
        self.camera_stop.clear()
        self.target_fps = self.config['output']['fps']
        if reset_view: self.view = dict(zoom=1, x=0.5, y=0.5)
        emit(type='camera-state', state='starting')
        self.camera_thread = threading.Thread(target=self.camera_loop, daemon=True)
        self.camera_thread.start()

    def camera_loop(self):
        sources, encoder_errors, encoder_info, encode_times = [], [], [], []
        pending, encoder_ready = queue.Queue(maxsize=1), threading.Event()
        encoded, encoded_bytes, largest_frame, encoder_thread, failure = [0], [0], [0], None, None
        settings = self.config['output']
        width, height, fps = settings['width'], settings['height'], settings['fps']
        def encode():
            try:
                encoder = LiveVideoEncoder(width, height, fps, self.config.get('encoder', 'auto'), self.target_bitrate)
                encoder_info.append((encoder.name, encoder.codec.bit_rate)); encoder_ready.set()
                next_keyframe = 0
                while not self.camera_stop.is_set():
                    try: image, pts = pending.get(timeout=0.1)
                    except queue.Empty: continue
                    start = time.perf_counter()
                    frame = av.VideoFrame.from_ndarray(cv2.cvtColor(image, cv2.COLOR_BGR2YUV_I420), format='yuv420p')
                    frame.pts, frame.time_base = pts, Fraction(1, 90000)
                    if start >= next_keyframe or self.force_keyframe.is_set():
                        next_keyframe = start + 1
                        self.force_keyframe.clear()
                        frame.pict_type = av.video.frame.PictureType.I
                    for packet in encoder.encode(frame, self.target_bitrate):
                        encoded_bytes[0] += len(bytes(packet)); largest_frame[0] = max(largest_frame[0], len(bytes(packet)))
                        self.video.publish(packet, buffered=encoder.name == 'h264_mf')
                    encoded[0] += 1
                    encode_times.append((time.perf_counter() - start) * 1000)
                    if len(encode_times) > 30: del encode_times[0]
            except Exception as error:
                encoder_errors.append(RuntimeError(f'视频编码失败：{error}')); encoder_ready.set()
        try:
            if self.config.get('synthetic'):
                names = ['Synthetic camera 0', 'Synthetic camera 1']
                sources = [capture.SyntheticSource(names.index(name)) for name in self.config.get('cameras') or names]
            else:
                from pygrabber.dshow_graph import FilterGraph
                import comtypes
                comtypes.CoInitialize()
                names = FilterGraph().get_input_devices()
                for i, index in enumerate(capture.select_cameras(names, self.config.get('cameras', []))):
                    if self.camera_stop.is_set(): return
                    sources.append(capture.Source(index, names[index], 1920 if i == 0 else 640, 1080 if i == 0 else 480, fps))
            source_height, source_width = sources[0].latest().shape[:2]
            width, height = output_dimensions(source_width, source_height, settings)
            encoder_thread = threading.Thread(target=encode, daemon=True)
            encoder_thread.start(); encoder_ready.wait()
            if encoder_errors: raise encoder_errors[0]
            encoder, bitrate = encoder_info[0]
            if self.camera_stop.is_set(): return
            emit(type='camera-state', state='ready', cameras=[s.info for s in sources], encoder=encoder,
                 output=dict(width=width, height=height, fps=fps, targetBitrate=bitrate))
            clock, last, count, preview_at, applied, last_encoded, render_ms = time.monotonic(), time.monotonic(), 0, 0, -1, 0, 0
            last_bytes = 0
            while not self.camera_stop.is_set():
                if encoder_errors: raise encoder_errors[0]
                view, version = self.view.copy(), self.version
                render_start = time.perf_counter()
                image = capture.compose(sources[0].latest(), sources[1].latest(), width, height, view,
                                        self.config.get('mirrorMain', False), self.config.get('mirrorSecondary', True))
                render_ms += (time.perf_counter() - render_start) * 1000
                if time.monotonic() >= preview_at:
                    import base64
                    _, jpeg = cv2.imencode('.jpg', cv2.resize(image, (640, 360)), [cv2.IMWRITE_JPEG_QUALITY, 65])
                    emit(type='preview', jpeg=base64.b64encode(jpeg).decode('ascii'))
                    preview_at = time.monotonic() + 0.1
                if self.video.listeners:
                    if pending.full():
                        try: pending.get_nowait()
                        except queue.Empty: pass
                    pending.put_nowait((image, round(time.monotonic() * 90000)))
                if applied != version:
                    emit(type='viewport-applied', **view)
                    applied = version
                count += 1
                current_fps = max(5, min(fps, self.target_fps))
                clock = max(clock + 1 / current_fps, time.monotonic())
                self.camera_stop.wait(max(0, clock - time.monotonic()))
                elapsed = time.monotonic() - last
                if elapsed >= 2:
                    produced, times = encoded[0], encode_times.copy()
                    emit(type='metrics', fps=round((produced-last_encoded)/elapsed, 1), composeFps=round(count/elapsed, 1), encodeMs=round(sum(times)/max(1,len(times)), 1), renderMs=round(render_ms/count, 1), encoder=encoder, videoCeiling=self.video_ceiling, targetBitrate=self.target_bitrate, encodedKbps=round((encoded_bytes[0]-last_bytes)*8/elapsed/1000), largestFrameBytes=largest_frame[0])
                    last_bytes = encoded_bytes[0]; largest_frame[0] = 0
                    last, count, last_encoded, render_ms = time.monotonic(), 0, produced, 0
        except Exception as error:
            failure = error
        finally:
            self.camera_stop.set()
            if encoder_thread: encoder_thread.join()
            for source in sources: source.close()
            emit(type='preview', jpeg='')
            if failure is not None: emit(type='camera-state', state='error', message=str(failure))
            else: emit(type='camera-state', state='stopped')

    async def camera_close(self):
        self.camera_stop.set()
        if self.camera_thread:
            emit(type='camera-state', state='stopping')
            await asyncio.to_thread(self.camera_thread.join)
        self.camera_thread = None
        emit(type='camera-state', state='stopped')

    def microphone_start(self):
        if self.audio_thread and self.audio_thread.is_alive(): return
        self.audio_stop.clear()
        emit(type='microphone-state', state='starting')
        self.audio_thread = threading.Thread(target=self.audio_loop, daemon=True)
        self.audio_thread.start()

    def audio_loop(self):
        source, failed = None, False
        try:
            if self.config.get('synthetic'):
                rate, channels, name = 44100, 2, 'Synthetic 440 Hz'
            else:
                source = Microphone(self.config.get('microphone') or '')
                rate, channels, name = source.rate, source.channels, source.info['name']
                source.start()
            encoder = OpusPackets(rate, channels)
            emit(type='microphone-state', state='ready', device=name, captureRate=rate, captureChannels=channels,
                 encodeRate=48000, rtpClockRate=48000, packetSamples=960, packetDurationMs=20)
            sample, packets, received = round(time.monotonic() * rate), 0, 0
            deadline = last = time.monotonic()
            old_frames, old_packets, latency = 0, 0, 0
            while not self.audio_stop.is_set():
                if source:
                    try: raw, frames, pts, captured_at = source.read()
                    except queue.Empty: continue
                    latency = (time.monotonic() - captured_at) * 1000
                else:
                    frames, pts = rate // 100, sample
                    t = (np.arange(frames) + sample) / rate
                    mono = (np.sin(t * 2 * math.pi * 440) * 4000).astype(np.int16)
                    raw = np.repeat(mono[:, None], channels, axis=1).tobytes()
                    sample += frames; deadline += frames / rate
                    self.audio_stop.wait(max(0, deadline - time.monotonic()))
                received += frames
                for packet in encoder.encode(raw, frames, pts):
                    self.audio.publish(packet); packets += 1
                elapsed = time.monotonic() - last
                if elapsed >= 2:
                    total = source.frames if source else received
                    emit(type='audio-metrics', measuredCaptureRate=round((total-old_frames)/elapsed),
                         packetsPerSecond=round((packets-old_packets)/elapsed, 1), queueDelayMs=round(latency, 1),
                         droppedFrames=source.dropped if source else 0, overflows=source.overflows if source else 0)
                    last, old_frames, old_packets = time.monotonic(), total, packets
        except Exception as error:
            failed = True
            emit(type='microphone-state', state='error', message=str(error))
        finally:
            if source: source.close()
            if not failed: emit(type='microphone-state', state='stopped')

    async def microphone_close(self):
        self.audio_stop.set()
        if self.audio_thread: await asyncio.to_thread(self.audio_thread.join)
        self.audio_thread = None
        emit(type='microphone-state', state='stopped')


def device_catalog(config):
    if config.get('synthetic'):
        return dict(cameras=['Synthetic camera 0', 'Synthetic camera 1'],
                    microphones=[dict(id='synthetic-440', name='Synthetic 440 Hz', sampleRate=44100, channels=2, default=True)],
                    defaultCameras=['Synthetic camera 0', 'Synthetic camera 1'])
    import comtypes
    from pygrabber.dshow_graph import FilterGraph
    comtypes.CoInitialize()
    try:
        names = FilterGraph().get_input_devices()
        eligible = [name for name in names if not capture.re.search(r'\bIR\b|infrared|virtual|obs|unity|remote meeting camera', name, capture.re.I)]
        try: defaults = [names[i] for i in capture.select_cameras(names, [])]
        except ValueError: defaults = []
        return dict(cameras=eligible, microphones=microphones(), defaultCameras=defaults)
    finally: comtypes.CoUninitialize()


async def main():
    config = json.loads(await asyncio.to_thread(sys.stdin.readline))
    cv2.setNumThreads(2)
    devices = Devices(config, asyncio.get_running_loop())
    peers, remote_video, tasks, device_lock = {}, {}, set(), asyncio.Lock()
    udp_rates, receiver_reports = {}, {}
    udp_mux = None
    udp_lock = asyncio.Lock()
    def budget(estimates=()):
        bandwidth = (config.get('hostMedia') or {}).get('bandwidthMbps') if (config.get('hostMedia') or {}).get('transport') == 'udp' else None
        devices.video_ceiling = video_budget(len(peers), remote_video=any(remote_video.get(id, True) for id in peers), bandwidth_mbps=bandwidth)
        if bandwidth:
            # A single encoder serves both viewers. Protect the healthy path;
            # an overloaded path skips complete frames and probes back up.
            return min(devices.video_ceiling, max((r.rate for r in udp_rates.values()), default=1_800_000))
        return video_budget(len(peers), estimates, any(remote_video.get(id, True) for id in peers))
    async def remove(id):
        nonlocal udp_mux
        peer = peers.pop(id, None)
        remote_video.pop(id, None)
        udp_rates.pop(id, None)
        receiver_reports.pop(id, None)
        devices.target_bitrate = budget()
        if peer:
            for sender in peer.getSenders():
                if sender.track: sender.track.stop()
            await peer.close()

    async def handle(message):
        nonlocal udp_mux
        kind, id = message.get('type'), message.get('id')
        try:
            if kind == 'peer-add':
                await remove(id)
                # aiortc 1.15 overwrites the primary media's ICE candidates when
                # MAX_BUNDLE shares a transport before applying Chromium's answer.
                # Gather separately, then let the negotiated BUNDLE consolidate it.
                udp = (config.get('hostMedia') or {}).get('transport') == 'udp'
                if udp:
                    async with udp_lock:
                        if udp_mux is None:
                            media = config['hostMedia']
                            mux = UdpIceMux(media['address'], media['port'])
                            await mux.start(config.get('udpPort', 20000))
                            udp_mux = mux
                            emit(type='udp-listening', port=udp_mux.transport.get_extra_info('sockname')[1])
                pc = RTCPeerConnection(RTCConfiguration(iceServers=[] if udp else ice_servers(config), bundlePolicy=RTCBundlePolicy.BALANCED))
                peers[id] = pc
                if udp: udp_rates[id] = UdpVideoRate()
                devices.target_bitrate = budget()
                for source in [devices.video, devices.audio]:
                    t = pc.addTransceiver(Subscription(source), direction='sendonly')
                    if source.kind == 'video':
                        t.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('video').codecs if c.mimeType == 'video/H264'])
                        t.sender._send_keyframe = devices.request_keyframe
                if udp: udp_mux.configure(pc)
                else: enforce_relay(pc)
                def peer_bitrate():
                    return min(devices.video_ceiling, udp_rates[id].rate) if id in udp_rates else devices.target_bitrate
                pace_peer(pc, peer_bitrate, burst_seconds=0.008 if udp else 0)
                @pc.on('connectionstatechange')
                async def state():
                    emit(type='peer-state', id=id, state=pc.connectionState)
                await pc.setLocalDescription(await pc.createOffer())
                if not udp and not any(line.startswith('a=candidate:') and ' typ relay' in line for line in pc.localDescription.sdp.splitlines()):
                    await remove(id)
                    raise RuntimeError('TURN relay unavailable; direct P2P is disabled')
                if peers.get(id) is pc: emit(type='signal', to=id, channel='host-media', data={'description': {'type': pc.localDescription.type, 'sdp': pc.localDescription.sdp}})
            elif kind == 'ice-config':
                if config.get('hostMedia') != message.get('hostMedia') and udp_mux and not peers:
                    udp_mux.close()
                    udp_mux = None
                config['iceServers'] = message.get('iceServers', [])
                config['hostMedia'] = message.get('hostMedia')
            elif kind == 'peer-remove': await remove(id)
            elif kind == 'receiver-stats' and id in udp_rates:
                data = message['data']
                if data.get('incomingKbps', 0) > 0 and 'lossPercent' in data:
                    receiver_reports[id] = (time.monotonic(), data['lossPercent'])
            elif kind == 'signal' and id in peers:
                data = message['data']
                if data.get('keyframe') is True:
                    devices.request_keyframe()
                elif 'media' in data:
                    remote_video[id] = data['media'].get('video') is not False
                    devices.target_bitrate = budget()
                elif 'description' in data:
                    description = data['description']
                    if (config.get('hostMedia') or {}).get('transport') == 'udp':
                        # Let the browser check the public FRP endpoint. Learn
                        # only its authenticated, forwarded source address:
                        # probing browser candidates here could bypass FRP and
                        # expose the native socket as a direct P2P candidate.
                        answer = SessionDescription.parse(description['sdp'])
                        for media in answer.media:
                            media.ice_candidates = []
                            media.ice_candidates_complete = False
                        description = { **description, 'sdp': str(answer) }
                    await peers[id].setRemoteDescription(RTCSessionDescription(**description))
                elif data.get('candidate') and (config.get('hostMedia') or {}).get('transport') != 'udp':
                    c = data['candidate']
                    candidate = candidate_from_sdp(c['candidate'].removeprefix('candidate:'))
                    candidate.sdpMid, candidate.sdpMLineIndex = c.get('sdpMid'), c.get('sdpMLineIndex')
                    await peers[id].addIceCandidate(candidate)
            elif kind == 'devices-list':
                catalog = await asyncio.to_thread(device_catalog, config)
                emit(type='devices-list', requestId=message['requestId'], devices=catalog)
            elif kind in ('camera-start', 'camera-stop', 'microphone-start', 'microphone-stop', 'devices-config', 'video-config'):
                async with device_lock:
                    if kind == 'camera-start':
                        if devices.camera_thread and devices.camera_stop.is_set():
                            await asyncio.to_thread(devices.camera_thread.join)
                        devices.camera_start()
                    elif kind == 'camera-stop': await devices.camera_close()
                    elif kind == 'microphone-start': devices.microphone_start()
                    elif kind == 'microphone-stop': await devices.microphone_close()
                    elif kind == 'video-config':
                        active = devices.camera_thread and devices.camera_thread.is_alive() and not devices.camera_stop.is_set()
                        if active: await devices.camera_close()
                        devices.config['output'] = message['output']
                        if active: devices.camera_start(reset_view=False)
                        emit(type='video-configured', requestId=message['requestId'])
                    else:
                        next_config = message['config']
                        camera_changed = devices.config.get('cameras') != next_config.get('cameras')
                        audio_changed = devices.config.get('microphone') != next_config.get('microphone')
                        restart_camera = camera_changed and devices.camera_thread and devices.camera_thread.is_alive() and not devices.camera_stop.is_set()
                        restart_audio = audio_changed and devices.audio_thread and devices.audio_thread.is_alive() and not devices.audio_stop.is_set()
                        if camera_changed: await devices.camera_close()
                        if audio_changed: await devices.microphone_close()
                        devices.config.update(next_config)
                        if restart_camera: devices.camera_start()
                        if restart_audio: devices.microphone_start()
                        emit(type='devices-configured', requestId=message['requestId'])
            elif kind == 'viewport': devices.view = capture.normalize(message); devices.version += 1
        except Exception as error: emit(type='worker-error', id=id, requestId=message.get('requestId'), message=str(error))

    async def feedback():
        previous_drops = {}
        while True:
            estimates, drops, active_tracks, pressure = [], 0, set(), []
            for id, pc in list(peers.items()):
                for sender in pc.getSenders():
                    if sender.kind != 'video': continue
                    track = sender.track
                    if track:
                        active_tracks.add(track)
                        if pc.connectionState == 'connected':
                            count = max(0, track.dropped - previous_drops.get(track, track.dropped))
                            drops += count
                            pressure.append(count >= 4)
                        previous_drops[track] = track.dropped
                    measured = getattr(sender, '_meeting_bandwidth', None)
                    now = time.monotonic()
                    estimate = measured[1] if measured and now - measured[0] < 10 else None
                    if id in udp_rates and pc.connectionState == 'connected' and devices.video.listeners:
                        received_at, loss = receiver_reports.pop(id, (0, None))
                        udp_rates[id].update(devices.video_ceiling, loss if now - received_at < 6 else None, estimate)
                    elif estimate is not None: estimates.append(estimate)
            previous_drops = {track: count for track, count in previous_drops.items() if track in active_tracks}
            devices.target_bitrate = budget(estimates)
            requested = devices.config['output']['fps']
            if udp_rates:
                # Do not cut source FPS because one viewer's queue is slow.
                devices.target_fps = (max(15, int(devices.target_fps * .85)) if pressure and all(pressure)
                                      else min(requested, devices.target_fps + 2))
                devices.target_fps = min(requested, devices.target_fps)
            else:
                devices.target_fps = video_framerate(requested, devices.target_fps, drops)
            if config.get('diagnostics'): emit(type='network-metrics', targetFps=devices.target_fps, dropped=drops, totalDropped=sum(track.dropped for track in active_tracks), peerKbps=[round(r.rate / 1000) for r in udp_rates.values()], queued=sum(track.queue.qsize() for track in active_tracks))
            await asyncio.sleep(2)

    task = asyncio.create_task(feedback()); tasks.add(task); task.add_done_callback(tasks.discard)
    emit(type='worker-ready')
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line: break
            message = json.loads(line)
            task = asyncio.create_task(handle(message)); tasks.add(task); task.add_done_callback(tasks.discard)
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await devices.camera_close(); await devices.microphone_close()
        await asyncio.gather(*(remove(id) for id in list(peers)))
        if udp_mux: udp_mux.close()

if __name__ == '__main__':
    asyncio.run(main())
