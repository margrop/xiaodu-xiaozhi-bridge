#!/usr/bin/env python3
"""Bridge helpers for XiaoZhiServer (default ws://127.0.0.1:8000/xiaozhi/v1/)."""
import asyncio
import json
import os
import struct
import subprocess
import tempfile
import time
import uuid

import websockets

XIAOZHI_HOST = os.environ.get('XIAOZHI_HOST', '127.0.0.1')
XIAOZHI_PORT = int(os.environ.get('XIAOZHI_PORT', '8000'))


def _ogg_crc_table():
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (r & 0x80000000) else ((r << 1) & 0xFFFFFFFF)
        table.append(r)
    return table


_CRC_TABLE = _ogg_crc_table()


def ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) & 0xFF) ^ b]
    return crc


def _lacing(length: int):
    segs = [255] * (length // 255)
    segs.append(length % 255)
    return segs


def _ogg_page(header_type: int, granule: int, serial: int, seq: int, packets: list[bytes]) -> bytes:
    segs = []
    body = bytearray()
    for p in packets:
        segs.extend(_lacing(len(p)))
        body.extend(p)
    header = bytearray()
    header += b'OggS'
    header.append(0)  # version
    header.append(header_type)
    header += struct.pack('<q', granule)
    header += struct.pack('<I', serial)
    header += struct.pack('<I', seq)
    header += struct.pack('<I', 0)  # crc placeholder
    header.append(len(segs))
    header += bytes(segs)
    page = bytes(header) + bytes(body)
    crc = ogg_crc(page)
    return page[:22] + struct.pack('<I', crc) + page[26:]


def build_ogg_opus_bytes(packets: list[bytes], sample_rate: int = 16000, channels: int = 1) -> bytes:
    serial = uuid.uuid4().int & 0xFFFFFFFF
    opus_head = (
        b'OpusHead'
        + bytes([1, channels])
        + struct.pack('<H', 0)
        + struct.pack('<I', sample_rate)
        + struct.pack('<h', 0)
        + bytes([0])
    )
    vendor = b'xiaozhi-bridge'
    opus_tags = b'OpusTags' + struct.pack('<I', len(vendor)) + vendor + struct.pack('<I', 0)
    pages = [
        _ogg_page(0x02, 0, serial, 0, [opus_head]),
        _ogg_page(0x00, 0, serial, 1, [opus_tags]),
    ]
    granule = 0
    seq = 2
    for i, p in enumerate(packets):
        granule += 2880  # 60 ms at 48 kHz granule clock
        htype = 0x04 if i == len(packets) - 1 else 0x00
        pages.append(_ogg_page(htype, granule, serial, seq, [p]))
        seq += 1
    return b''.join(pages)


def write_ogg_opus(path: str, packets: list[bytes], sample_rate: int = 16000, channels: int = 1):
    with open(path, 'wb') as f:
        f.write(build_ogg_opus_bytes(packets, sample_rate=sample_rate, channels=channels))


def parse_ogg_packets(data: bytes) -> list[bytes]:
    off = 0
    packets = []
    cur = bytearray()
    while off + 27 <= len(data):
        if data[off:off + 4] != b'OggS':
            break
        nseg = data[off + 26]
        if off + 27 + nseg > len(data):
            break
        segs = data[off + 27:off + 27 + nseg]
        body_off = off + 27 + nseg
        body_len = sum(segs)
        body = data[body_off:body_off + body_len]
        pos = 0
        for l in segs:
            cur += body[pos:pos + l]
            pos += l
            if l < 255:
                packets.append(bytes(cur))
                cur = bytearray()
        off = body_off + body_len
    return packets


def opus_packets_from_ogg(path: str) -> list[bytes]:
    with open(path, 'rb') as f:
        data = f.read()
    return [p for p in parse_ogg_packets(data) if not p.startswith(b'OpusHead') and not p.startswith(b'OpusTags')]


def wakeup_skip_seconds(ogg_bytes: bytes, skip_bytes: int) -> float:
    """Convert wakeupWordAudioLength (compressed Ogg/Speex bytes) to seconds."""
    if not skip_bytes or skip_bytes <= 0:
        return 0.0
    packets = parse_ogg_packets(ogg_bytes)
    audio_packets = [p for p in packets if not p.startswith((b'Speex', b'Encoded', b'OpusHead', b'OpusTags'))]
    if not audio_packets:
        return 0.0
    cum = 0
    skipped = 0
    for p in audio_packets:
        cum += len(p)
        skipped += 1
        if cum >= skip_bytes:
            break
    # Tmall Genie Speex frames are 320 samples @ 16 kHz = 20 ms.
    return skipped * 0.02


def has_speech_after_skip(tmp_in: str, skip_seconds: float, sample_rate: int = 16000) -> bool:
    cmd = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error']
    if skip_seconds > 0:
        cmd += ['-ss', f'{skip_seconds:.3f}']
    cmd += ['-i', tmp_in, '-ar', str(sample_rate), '-ac', '1', '-f', 's16le', '-']
    try:
        proc = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError:
        return True
    raw = proc.stdout
    if len(raw) < 2:
        return False
    samples = struct.unpack('<%dh' % (len(raw) // 2), raw[:len(raw) // 2 * 2])
    step = int(sample_rate * 0.02)
    speech_frames = 0
    for i in range(0, len(samples), step):
        seg = samples[i:i + step]
        if not seg:
            continue
        rms = (sum(x * x for x in seg) / len(seg)) ** 0.5
        if rms > 150:
            speech_frames += 1
    return speech_frames * 0.02 >= 0.3


def transcode_ogg_to_opus_packets(
    ogg_bytes: bytes,
    sample_rate: int = 16000,
    skip_bytes: int = 0,
    prompt_skip_seconds: float = 0.0,
) -> list[bytes]:
    """Transcode an Ogg container (Speex/Opus) to raw Opus packets (blocking; run in thread)."""
    if not ogg_bytes:
        return []
    packets = parse_ogg_packets(ogg_bytes)
    audio_packets = [p for p in packets if not p.startswith((b'Speex', b'Encoded', b'OpusHead', b'OpusTags'))]
    total_dur = len(audio_packets) * 0.02
    skip_seconds = wakeup_skip_seconds(ogg_bytes, skip_bytes)
    # Only skip the local "你好主人/我在你说" prompt when the recording is long enough
    # to contain wake-word + prompt + user question. For one-shot utterances
    # ("天猫精灵今天天气怎么样", ~3.5-4.5s), adding 0.8s would cut off the question.
    if skip_bytes and skip_bytes > 0 and prompt_skip_seconds > 0:
        if (total_dur - skip_seconds) >= 2.8:
            skip_seconds += prompt_skip_seconds
    # Never cut so aggressively that < 1.2s remains (unless total audio itself is shorter)
    if total_dur > 1.5 and skip_seconds > total_dur - 1.2:
        skip_seconds = max(0.0, total_dur - 1.5)
    tmp_in = tempfile.NamedTemporaryFile(suffix='.ogg', delete=False)
    tmp_in.write(ogg_bytes)
    tmp_in.close()
    tmp_out = tempfile.NamedTemporaryFile(suffix='.opus', delete=False)
    tmp_out.close()
    try:
        if skip_seconds > 0 and not has_speech_after_skip(tmp_in.name, skip_seconds, sample_rate):
            return []
        cmd = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error']
        if skip_seconds > 0:
            cmd += ['-ss', f'{skip_seconds:.3f}']
        cmd += [
            '-i', tmp_in.name,
            '-ar', str(sample_rate), '-ac', '1',
            '-c:a', 'libopus', '-b:a', '32k', '-frame_duration', '60',
            '-f', 'opus', tmp_out.name,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return opus_packets_from_ogg(tmp_out.name)
    finally:
        for p in (tmp_in.name, tmp_out.name):
            try:
                os.unlink(p)
            except OSError:
                pass


def opus_packets_to_mp3_bytes(packets: list[bytes], sample_rate: int = 16000, bitrate: str = '64k') -> bytes:
    """Convert raw Opus packets directly to raw headerless MP3 frames in memory (blocking; run in thread)."""
    if not packets:
        return b''
    ogg_data = build_ogg_opus_bytes(packets, sample_rate=sample_rate)
    cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error',
        '-f', 'ogg', '-i', 'pipe:0',
        '-ar', str(sample_rate), '-ac', '1',
        '-c:a', 'libmp3lame', '-b:a', bitrate,
        '-write_xing', '0', '-id3v2_version', '0',
        '-f', 'mp3', 'pipe:1',
    ]
    proc = subprocess.run(cmd, input=ogg_data, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.stdout


def opus_packets_to_mp3(packets: list[bytes], mp3_path: str, sample_rate: int = 16000):
    if not packets:
        raise ValueError('no opus packets')
    mp3_bytes = opus_packets_to_mp3_bytes(packets, sample_rate=sample_rate)
    with open(mp3_path, 'wb') as f:
        f.write(mp3_bytes)


class XiaoZhiClient:
    def __init__(self, device_id: str, host: str = XIAOZHI_HOST, port: int = XIAOZHI_PORT):
        self.device_id = device_id or 'tmall-genie'
        self.host = host
        self.port = port
        self.ws = None

    async def connect(self):
        headers = {
            'device-id': self.device_id,
            'client-id': str(uuid.uuid4()),
            'protocol-version': '1',
        }
        self.ws = await websockets.connect(
            f'ws://{self.host}:{self.port}/xiaozhi/v1/',
            additional_headers=headers,
            max_size=10_000_000,
        )
        hello = {
            'type': 'hello',
            'version': 1,
            'transport': 'websocket',
            'audio_params': {'format': 'opus', 'sample_rate': 16000, 'channels': 1, 'frame_duration': 60},
        }
        await self.ws.send(json.dumps(hello))
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                msg = await asyncio.wait_for(self.ws.recv(), max(0.1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            if isinstance(msg, str):
                try:
                    obj = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                if obj.get('type') == 'hello':
                    return
        return

    async def close(self):
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def _collect_response(
        self,
        timeout: float = 30.0,
        stop_predicate=None,
        on_stt=None,
        on_sentence_packets=None,
        stt_timeout: float = 5.0,
        idle_timeout: float = 10.0,
    ):
        """Collect XiaoZhi response, optionally streaming sentence Opus batches via on_sentence_packets."""
        stt = ''
        texts = []
        all_packets = []
        cur_packets = []
        cur_text = ''
        now = time.time()
        deadline = now + timeout
        stt_deadline = now + stt_timeout
        last_activity = now

        async def flush_sentence(partial=False):
            nonlocal cur_packets, cur_text
            if cur_packets and on_sentence_packets is not None:
                batch = cur_packets
                text_seg = cur_text
                cur_packets = []
                if not partial:
                    cur_text = ''
                await on_sentence_packets(batch, text_seg)
            else:
                cur_packets = []
                if not partial:
                    cur_text = ''

        while time.time() < deadline:
            now = time.time()
            if not stt and now >= stt_deadline:
                break
            if stt and (now - last_activity) >= idle_timeout:
                break
            wait_cap = (stt_deadline - now) if not stt else min(deadline - now, idle_timeout - (now - last_activity))
            try:
                msg = await asyncio.wait_for(self.ws.recv(), max(0.05, wait_cap))
            except asyncio.TimeoutError:
                break
            except Exception:
                break
            last_activity = time.time()
            if isinstance(msg, str):
                try:
                    obj = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                mtype = obj.get('type')
                if mtype == 'stt':
                    text = obj.get('text', '')
                    # Keep the first ASR result; XiaoZhi later emits tool-call
                    # results as additional stt messages.
                    if not stt:
                        stt = text
                        if on_stt is not None:
                            r = on_stt(stt)
                            if asyncio.iscoroutine(r):
                                await r
                        if stop_predicate and stop_predicate(stt):
                            return {'stt': stt, 'text': '', 'packets': [], 'early': True}
                elif mtype == 'tts':
                    state = obj.get('state')
                    if state == 'sentence_start':
                        if cur_packets:
                            await flush_sentence()
                        seg = obj.get('text') or ''
                        if seg:
                            texts.append(seg)
                            cur_text = seg
                    elif state == 'sentence_end':
                        if cur_packets:
                            await flush_sentence()
                    elif state == 'stop':
                        if cur_packets:
                            await flush_sentence()
                        break
            else:
                all_packets.append(msg)
                if on_sentence_packets is not None:
                    cur_packets.append(msg)
        if cur_packets:
            await flush_sentence()
        return {'stt': stt, 'text': ''.join(texts), 'packets': all_packets}

    async def query_text(self, text: str, timeout: float = 30.0, on_sentence_packets=None):
        await self.connect()
        try:
            await self.ws.send(json.dumps({'type': 'listen', 'state': 'detect', 'text': text}, ensure_ascii=False))
            return await self._collect_response(timeout, on_sentence_packets=on_sentence_packets)
        finally:
            await self.close()

    async def query_opus_packets(
        self,
        packets: list[bytes],
        timeout: float = 60.0,
        pace: float = 0.0,
        stop_predicate=None,
        on_stt=None,
        on_sentence_packets=None,
    ):
        if not packets:
            return {'stt': '', 'text': '', 'packets': []}
        await self.connect()
        try:
            await self.ws.send(json.dumps({'type': 'listen', 'state': 'start', 'mode': 'manual'}))
            for p in packets:
                await self.ws.send(p)
                if pace > 0:
                    await asyncio.sleep(pace)
            await asyncio.sleep(0.05)
            await self.ws.send(json.dumps({'type': 'listen', 'state': 'stop'}))
            return await self._collect_response(
                timeout,
                stop_predicate=stop_predicate,
                on_stt=on_stt,
                on_sentence_packets=on_sentence_packets,
            )
        finally:
            await self.close()

    async def query_audio(
        self,
        ogg_bytes: bytes,
        timeout: float = 60.0,
        pace: float = 0.0,
        skip_bytes: int = 0,
        prompt_skip_seconds: float = 0.0,
        stop_predicate=None,
        on_stt=None,
        on_sentence_packets=None,
    ):
        # Offload blocking ffmpeg transcoding to a worker thread so asyncio loop never stalls.
        packets = await asyncio.to_thread(
            transcode_ogg_to_opus_packets,
            ogg_bytes,
            16000,
            skip_bytes,
            prompt_skip_seconds,
        )
        if not packets:
            return {'stt': '', 'text': '', 'packets': []}
        await self.connect()
        try:
            # manual mode: do not let XiaoZhi VAD split wake-word audio into a separate utterance.
            await self.ws.send(json.dumps({'type': 'listen', 'state': 'start', 'mode': 'manual'}))
            for p in packets:
                await self.ws.send(p)
                if pace > 0:
                    await asyncio.sleep(pace)
            await asyncio.sleep(0.05)
            await self.ws.send(json.dumps({'type': 'listen', 'state': 'stop'}))
            return await self._collect_response(
                timeout,
                stop_predicate=stop_predicate,
                on_stt=on_stt,
                on_sentence_packets=on_sentence_packets,
            )
        finally:
            await self.close()
