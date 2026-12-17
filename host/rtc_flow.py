"""Bound latency on the pinned aiortc/aioice TURN-over-TCP transport."""
import asyncio
import socket
import time

SINGLE_VIDEO_BITRATE = 1_500_000
ONE_WAY_VIDEO_BITRATE = 2_200_000
# Keep two viewers plus reverse video/audio inside the recorded 3 Mbps egress.
SHARED_VIDEO_BITRATE = 900_000
MIN_VIDEO_BITRATE = 250_000
MAX_FRAME_AGE = 0.25
MAX_VIDEO_SEND_DELAY = 0.25
MAX_KEYFRAME_SEND_DELAY = 0.45


class UdpVideoRate:
    """Probe per viewer; a low estimate alone may just reflect our own sends."""
    def __init__(self):
        self.rate = 1_800_000
        self.bad = self.good = self.silent = 0

    def update(self, ceiling, loss=None, estimate=None):
        self.rate = min(self.rate, ceiling)
        self.silent = self.silent + 1 if loss is None else 0
        if loss is None and self.bad and self.silent < 3:
            # Browser reports are slower than the controller tick. A missing
            # tick is not evidence that congestion has cleared.
            return self.rate
        if loss is not None and loss >= 2:
            self.good = 0
            self.bad += 1
            if self.bad >= 2 or loss >= 10:
                lower = int(self.rate * 0.78)
                # The estimate can corroborate a reduction, but do not jump
                # straight to an estimate measured during our own stall.
                if estimate and estimate < lower:
                    lower = max(int(self.rate * 0.65), int(estimate * 0.9))
                self.rate = max(MIN_VIDEO_BITRATE, lower)
        else:
            self.bad = 0
            self.good += 1
            if self.good >= (3 if loss is None else 2):
                self.rate = min(ceiling, self.rate + max(170_000, int(self.rate * 0.20)))
                self.good = 0
        return self.rate


def capture_ntp(pts, time_base):
    age = time.monotonic() - float(pts * time_base)
    return int((time.time() - age + 2208988800) * (1 << 32))


def video_budget(peers, estimates=(), remote_video=True, bandwidth_mbps=None):
    # Unknown remote media keeps the duplex allowance until explicitly off.
    ceiling = SHARED_VIDEO_BITRATE if peers > 1 else SINGLE_VIDEO_BITRATE if remote_video else ONE_WAY_VIDEO_BITRATE
    if bandwidth_mbps:
        # Budget the shared FRP allowance across viewers, including RTP/UDP/IP
        # overhead and Opus. Reverse media retains the existing TURN route.
        ceiling = max(MIN_VIDEO_BITRATE, int(bandwidth_mbps * 1_000_000 * 0.72 / max(1, peers)))
    estimates = [int(value * 0.85) for value in estimates if value and 0 < value < ceiling]
    return max(MIN_VIDEO_BITRATE, min([ceiling, *estimates]))


def video_framerate(requested, current, drops):
    return max(5, int(current * 0.75)) if drops else min(requested, current + 1)


class TransportPacer:
    def __init__(self, transport, bitrate, audio_ssrcs=(), burst_seconds=0):
        self.transport, self.bitrate = transport, bitrate
        self.audio_ssrcs = set(audio_ssrcs)
        self.lock = asyncio.Lock()
        self.deadline = 0
        self.configured = set()
        self.expired = set()
        self.dropped_frames = 0
        self.burst_seconds = burst_seconds

    def buffers(self):
        # aiortc/aioice versions are pinned in rtc-requirements.txt. The public
        # datagram facade hides the TCP stream, so inspect the nominated relay.
        connection = self.transport.transport.iceGatherer._connection
        streams = []
        for pair in connection._nominated.values():
            inner = getattr(pair.protocol.transport, '_TurnTransport__inner_protocol', None)
            stream = getattr(inner, 'transport', None)
            if stream and hasattr(stream, 'get_write_buffer_size'):
                if stream not in self.configured:
                    sock = stream.get_extra_info('socket')
                    if sock:
                        try: sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
                        except OSError: pass
                    self.configured.add(stream)
                streams.append(stream)
        return streams

    def queued_bytes(self):
        return sum(stream.get_write_buffer_size() for stream in self.buffers())

    def can_start(self, size, created, keyframe):
        now = time.monotonic()
        rate = self.bitrate() * 1.2 + 64_000
        # Allow time for RTP headers, Windows timer granularity and keyframes,
        # without increasing the long-term sending rate or building a backlog.
        finish = max(now, self.deadline) + (size * 1.07 + 64) * 8 / rate
        limit = MAX_KEYFRAME_SEND_DELAY if keyframe else MAX_VIDEO_SEND_DELAY
        return finish + 0.015 <= created + limit

    async def send(self, data, original, captured_at=None, discard=None, keyframe=False):
        # Audio and RTCP bypass the video pacer; a large video access unit must
        # never leave a 20 ms Opus packet waiting behind all its fragments.
        if len(data) < 12 or 192 <= data[1] <= 223 or int.from_bytes(data[8:12], 'big') in self.audio_ssrcs:
            await original(data)
            return True
        key = (int.from_bytes(data[8:12], 'big'), int.from_bytes(data[4:8], 'big'))
        if key in self.expired: return False
        expires = (captured_at if captured_at is not None else time.monotonic()) + (MAX_KEYFRAME_SEND_DELAY if keyframe else MAX_VIDEO_SEND_DELAY)
        def stale():
            if time.monotonic() < expires: return False
            if key not in self.expired:
                if len(self.expired) >= 128: self.expired.clear()
                self.expired.add(key); self.dropped_frames += 1
                if discard: discard()
            return True
        # Leave room for RTP/TURN/TLS overhead and audio. Spread access units
        # over time instead of dumping every I-frame into TCP in one burst.
        async with self.lock:
            if stale(): return False
            rate = self.bitrate() * 1.2 + 64_000
            while self.queued_bytes() > max(8192, rate * 0.06 / 8):
                if stale(): return False
                await asyncio.sleep(0.01)
            now = time.monotonic()
            if self.burst_seconds:
                # Windows timers cannot reliably sleep for each ~1 ms RTP
                # packet. Accumulate a small UDP burst and retain the virtual
                # deadline across timer overshoot instead of slowing every
                # packet down to the timer resolution.
                self.deadline = max(self.deadline, now - self.burst_seconds)
                delay = self.deadline - now
                if delay > self.burst_seconds: await asyncio.sleep(delay)
            else:
                await asyncio.sleep(max(0, self.deadline - now))
            if stale(): return False
            self.deadline = (self.deadline if self.burst_seconds else max(self.deadline, time.monotonic())) + len(data) * 8 / rate
            await original(data)
            return True


def pace_peer(pc, bitrate, burst_seconds=0):
    pacers = []
    samples = {}
    captures = {}
    tracks = {t.sender._ssrc: t.sender.track for t in pc.getTransceivers()}
    audio_ssrcs = [t.sender._ssrc for t in pc.getTransceivers() if t.kind == 'audio']
    for transceiver in pc.getTransceivers():
        transport = transceiver.sender.transport
        if any(pacer.transport is transport for pacer in pacers): continue
        pacer = TransportPacer(transport, bitrate, audio_ssrcs, burst_seconds)
        original = transport._send_rtp
        if burst_seconds:
            for t in pc.getTransceivers():
                if t.kind == 'video' and t.sender.transport is transport:
                    t.sender.track.pacer = pacer

        async def send(data, original=original, pacer=pacer):
            sample, track, captured_at, keyframe = None, None, None, False
            if len(data) >= 12 and not 192 <= data[1] <= 223:
                ssrc, timestamp = int.from_bytes(data[8:12], 'big'), int.from_bytes(data[4:8], 'big')
                track = tracks.get(ssrc)
                ntp = getattr(track, 'capture_ntp', None)
                key = (ssrc, timestamp)
                if key not in captures:
                    captures[key] = (ntp, getattr(track, 'send_monotonic', None), getattr(track, 'sending_keyframe', False))
                    while len(captures) > 1024: captures.pop(next(iter(captures)))
                ntp, captured_at, keyframe = captures[key]
                if ntp: sample = ((ssrc, timestamp), ntp)
            sent = await pacer.send(data, original, captured_at, getattr(track, 'discard_video', None), keyframe)
            if sample and sent:
                samples[sample[0]] = sample[1]
                while len(samples) > 128: samples.pop(next(iter(samples)))

        transport._send_rtp = send
        pacers.append(pacer)
    for sender in pc.getSenders():
        receive_rtcp = getattr(sender, '_handle_rtcp_packet', None)
        if receive_rtcp:
            async def receive(packet, sender=sender, original=receive_rtcp):
                from aiortc.rtp import RtcpPsfbPacket, RTCP_PSFB_APP, unpack_remb_fci
                if isinstance(packet, RtcpPsfbPacket) and packet.fmt == RTCP_PSFB_APP:
                    try:
                        estimate, ssrcs = unpack_remb_fci(packet.fci)
                        if sender._ssrc in ssrcs: sender._meeting_bandwidth = (time.monotonic(), estimate)
                    except ValueError: pass
                await original(packet)
            sender._handle_rtcp_packet = receive
        original = sender._send_rtcp

        async def send_rtcp(packets, sender=sender, original=original):
            for packet in packets:
                info = getattr(packet, 'sender_info', None)
                if info:
                    ntp = samples.get((packet.ssrc, info.rtp_timestamp))
                    if ntp:
                        # RTCP maps capture time to RTP time. Mapping it to the
                        # end of a paced send makes Chrome add video delay to
                        # synchronize with audio as packet sizes fluctuate.
                        info.ntp_timestamp = ntp
                        sender._RTCRtpSender__lsr = (ntp >> 16) & 0xffffffff
            await original(packets)

        sender._send_rtcp = send_rtcp
    return pacers
