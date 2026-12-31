#!/usr/bin/env python3
"""小度音箱本地 DCS 假网关 + XiaoZhi 语音桥接。

- 监听 8544 (路由器 DNAT 音箱:443 -> 本机 8544)
- 嗅探 ClientHello: 有 SNI (xiaodu.baidu.com 等) -> 原始 TCP 透传到真实百度
- 无 SNI (DCS 主连接) -> 用 Let's Encrypt 证书终止 TLS，解析 RTOS DCS 自定义帧
- 语音查询音频: Opus 20ms 160B -> Ogg -> ffmpeg -> Opus 60ms -> XiaoZhiServer
- XiaoZhi TTS: Opus -> MP3 -> DCS Speak 指令 (multipart) 下发设备
"""
import asyncio, ssl, time, json, uuid, base64, struct, subprocess, os, sys, socket, traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import xiaozhi_bridge as xb
import du_intents

CERT = Path(os.environ.get('TLS_CERT') or ROOT / 'certs' / 'fullchain.pem')
KEY = Path(os.environ.get('TLS_KEY') or ROOT / 'certs' / 'privkey.pem')
CAPDIR = ROOT / 'captures' / 'gateway'
CAPDIR.mkdir(parents=True, exist_ok=True)
LOGFILE = CAPDIR / 'du_gateway.log'
PORT = 8544
BOUNDARY = '___dueros_dcs_v1_boundary___'
DCS_MAGIC = b'dcs\x00\x00\x00\x00\x00'
XIAOZHI_DEVICE_ID = os.environ.get('XIAOZHI_DEVICE_ID', 'xiaodu-speaker')
AUDIO_CHECK_INTERVAL = 0.15
AUDIO_SPEECH_THRESHOLD = 25
AUDIO_SILENCE_FRAMES = 20  # 0.4s

def log(msg):
    line = f'{time.strftime("%H:%M:%S")} {msg}'
    print(line, flush=True)
    with open(LOGFILE, 'a') as f:
        f.write(line + '\n')

# ---------- SNI ----------
def parse_sni(data: bytes):
    try:
        if len(data) < 5 or data[0] != 0x16:
            return None
        p = 5 + 4 + 34
        sid_len = data[p]; p += 1 + sid_len
        cs_len = int.from_bytes(data[p:p+2], 'big'); p += 2 + cs_len
        cm_len = data[p]; p += 1 + cm_len
        ext_len = int.from_bytes(data[p:p+2], 'big'); p += 2
        end = min(len(data), p + ext_len)
        while p + 4 <= end:
            et = int.from_bytes(data[p:p+2], 'big')
            el = int.from_bytes(data[p+2:p+4], 'big')
            p += 4
            if et == 0x0000:
                q = p + 2
                while q + 3 <= p + el:
                    nt = data[q]; nl = int.from_bytes(data[q+1:q+3], 'big')
                    if nt == 0:
                        return data[q+3:q+3+nl].decode('ascii', 'replace')
                    q += 3 + nl
            p += el
    except Exception:
        return None
    return None

# ---------- TLS (MemoryBIO) ----------
class TLSConn:
    def __init__(self, ctx, reader, writer, initial):
        self.reader = reader
        self.writer = writer
        self.inbio = ssl.MemoryBIO()
        self.outbio = ssl.MemoryBIO()
        self.ssl = ctx.wrap_bio(self.inbio, self.outbio, server_side=True)
        self.inbio.write(initial)

    async def _flush(self):
        out = self.outbio.read()
        if out:
            self.writer.write(out)
            await self.writer.drain()

    async def handshake(self):
        while True:
            try:
                self.ssl.do_handshake()
                await self._flush()
                return
            except ssl.SSLWantReadError:
                await self._flush()
                data = await self.reader.read(65536)
                if not data:
                    raise ConnectionError('EOF during handshake')
                self.inbio.write(data)
            except ssl.SSLWantWriteError:
                await self._flush()

    async def read(self):
        while True:
            try:
                data = self.ssl.read(65536)
                await self._flush()
                if data:
                    return data
                if self.ssl.eof():
                    return b''
            except ssl.SSLWantReadError:
                await self._flush()
            except ssl.SSLWantWriteError:
                await self._flush()
                continue
            data = await self.reader.read(65536)
            if not data:
                return b''
            self.inbio.write(data)

    async def write(self, data: bytes):
        self.ssl.write(data)
        await self._flush()

# ---------- DCS frames ----------
def encode_frame(magic: int, sid: bytes, seq: int, typ: int, payload: bytes) -> bytes:
    return bytes([magic]) + sid + seq.to_bytes(2, 'big') + bytes([typ]) + len(payload).to_bytes(2, 'big') + payload

def fa_message(content: bytes) -> bytes:
    """type 0xfa 独立消息: [declared(len+8) LE][dcs magic][content]"""
    return (len(content) + 8).to_bytes(4, 'little') + DCS_MAGIC + content

def opus_packets_from_audio_frame(pl: bytes):
    """type 0x4 payload 内含若干 168B 包: 8B header + 160B Opus packet"""
    out = []
    j = 0
    hdr = b'\x00\x00\x00\xa0\x00\x00\x00\xa0'
    while j + 8 <= len(pl):
        if pl[j:j+8] == hdr and j + 168 <= len(pl):
            out.append(pl[j+8:j+168])
            j += 168
        else:
            j += 1
    return out

def build_ogg_opus_20ms(packets):
    serial = uuid.uuid4().int & 0xFFFFFFFF
    opus_head = b'OpusHead' + bytes([1, 1]) + struct.pack('<H', 0) + struct.pack('<I', 48000) + struct.pack('<h', 0) + bytes([0])
    vendor = b'xiaodu-gateway'
    opus_tags = b'OpusTags' + struct.pack('<I', len(vendor)) + vendor + struct.pack('<I', 0)
    pages = [xb._ogg_page(0x02, 0, serial, 0, [opus_head]), xb._ogg_page(0x00, 0, serial, 1, [opus_tags])]
    gran = 0
    seq = 2
    for i, p in enumerate(packets):
        gran += 960  # 20 ms @ 48 kHz
        htype = 0x04 if i == len(packets) - 1 else 0x00
        pages.append(xb._ogg_page(htype, gran, serial, seq, [p]))
        seq += 1
    return b''.join(pages)

def transcode_opus20_to_opus60(packets):
    """把设备上传的 20ms Opus 包转成 XiaoZhi 需要的 60ms Opus 包"""
    if not packets:
        return []
    ogg = build_ogg_opus_20ms(packets)
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'ogg', '-i', 'pipe:0',
           '-ar', '16000', '-ac', '1', '-c:a', 'libopus', '-b:a', '32k', '-frame_duration', '60', '-f', 'ogg', 'pipe:1']
    proc = subprocess.run(cmd, input=ogg, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        log(f'[AUDIO] ffmpeg transcode err: {proc.stderr.decode(errors="replace")[:200]}')
        return []
    out = xb.parse_ogg_packets(proc.stdout)
    return [p for p in out if not p.startswith((b'OpusHead', b'OpusTags'))]


def decode_opus20_rms(packets):
    """Decode Opus 20ms packets to 16k PCM and return per-20ms RMS list."""
    if not packets:
        return []
    ogg = build_ogg_opus_20ms(packets)
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'ogg', '-i', 'pipe:0',
           '-ar', '16000', '-ac', '1', '-f', 's16le', 'pipe:1']
    proc = subprocess.run(cmd, input=ogg, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or not proc.stdout:
        return []
    raw = proc.stdout
    samples = struct.unpack('<%dh' % (len(raw) // 2), raw[:len(raw) // 2 * 2])
    step = 320  # 20ms @ 16kHz
    out = []
    for i in range(0, len(samples), step):
        seg = samples[i:i + step]
        if not seg:
            continue
        out.append((sum(x * x for x in seg) / len(seg)) ** 0.5)
    return out

def check_speech_end(packets, speech_seen):
    """检查最近 ~1s 音频: 返回 (speech_seen, ended)"""
    tail = packets[-60:]
    rms = decode_opus20_rms(tail)
    if not rms:
        return speech_seen, False
    if max(rms) >= AUDIO_SPEECH_THRESHOLD:
        speech_seen = True
    if speech_seen and len(rms) >= AUDIO_SILENCE_FRAMES:
        recent = rms[-AUDIO_SILENCE_FRAMES:]
        if max(recent) < AUDIO_SPEECH_THRESHOLD:
            return speech_seen, True
    return speech_seen, False

def opus_to_mp3_gain(packets, sample_rate=16000, gain=2.5):
    if not packets:
        return b''
    ogg = xb.build_ogg_opus_bytes(packets, sample_rate=sample_rate)
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'ogg', '-i', 'pipe:0',
           '-ar', str(sample_rate), '-ac', '1', '-af', f'volume={gain}',
           '-c:a', 'libmp3lame', '-b:a', '64k', '-write_xing', '0', '-id3v2_version', '0', '-f', 'mp3', 'pipe:1']
    proc = subprocess.run(cmd, input=ogg, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        log(f'[TTS] ffmpeg mp3 err: {proc.stderr.decode(errors="replace")[:200]}')
        return b''
    return proc.stdout

def extract_volume(req_obj):
    try:
        pam = json.loads(req_obj['pam'])
        for c in pam['value'].get('clientContext', []):
            h = c.get('header', {})
            if h.get('namespace') == 'ai.dueros.device_interface.speaker_controller' and h.get('name') == 'VolumeState':
                return int(c.get('payload', {}).get('volume', 60))
    except Exception:
        pass
    return 60

def build_directive_response_parts(dialog_id: str, directive: dict):
    b = BOUNDARY.encode()
    status = b'HTTP/1.1 200 OK\r\nContent-Type: multipart/form-data; boundary=' + b + b'\r\n\r\n'
    meta = json.dumps({'directive': directive}, ensure_ascii=False).encode('utf-8')
    meta_part = b'--' + b + b'\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json; charset=utf-8\r\n\r\n' + meta + b'\r\n\r\n'
    tail_part = b'--' + b + b'\r\nContent-Disposition: form-data; name="empty"\r\n\r\n\r\n--' + b + b'--\r\n'
    return status, meta_part, tail_part

def volume_directive(intent, dialog_id, current):
    if intent['action'] == 'set':
        return {'header': {'namespace': 'ai.dueros.device_interface.speaker_controller', 'name': 'SetVolume', 'messageId': uuid.uuid4().hex, 'dialogRequestId': dialog_id}, 'payload': {'volume': int(intent['value'])}}
    if intent['action'] == 'adjust':
        return {'header': {'namespace': 'ai.dueros.device_interface.speaker_controller', 'name': 'AdjustVolume', 'messageId': uuid.uuid4().hex, 'dialogRequestId': dialog_id}, 'payload': {'volume': int(intent['delta'])}}
    if intent['action'] == 'mute':
        return {'header': {'namespace': 'ai.dueros.device_interface.speaker_controller', 'name': 'SetMute', 'messageId': uuid.uuid4().hex, 'dialogRequestId': dialog_id}, 'payload': {'mute': True}}
    if intent['action'] == 'unmute':
        return {'header': {'namespace': 'ai.dueros.device_interface.speaker_controller', 'name': 'SetMute', 'messageId': uuid.uuid4().hex, 'dialogRequestId': dialog_id}, 'payload': {'mute': False}}
    return None

def make_silence_mp3(duration=0.25, sample_rate=16000):
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
           f'anullsrc=r={sample_rate}:cl=mono', '-t', str(duration), '-c:a', 'libmp3lame', '-b:a', '64k',
           '-write_xing', '0', '-id3v2_version', '0', '-f', 'mp3', 'pipe:1']
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.stdout if proc.returncode == 0 else b''

def make_speak_meta_part(dialog_id: str, cid: str) -> bytes:
    token_obj = {'bot_id': 'xiaozhi', 'result_token': uuid.uuid4().hex, 'bot_token': 'xiaozhi', 'launch_ids': ['xiaozhi']}
    token = base64.b64encode(json.dumps(token_obj).encode()).decode()
    directive = {
        'directive': {
            'header': {
                'name': 'Speak',
                'namespace': 'ai.dueros.device_interface.voice_output',
                'messageId': uuid.uuid4().hex,
                'dialogRequestId': dialog_id,
            },
            'payload': {'format': 'AUDIO_MPEG', 'url': f'cid:{cid}', 'token': token},
        }
    }
    meta = json.dumps(directive, ensure_ascii=False).encode('utf-8')
    b = BOUNDARY.encode()
    return b'--' + b + b'\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json; charset=utf-8\r\n\r\n' + meta + b'\r\n\r\n'

def make_audio_part(cid: str, mp3: bytes, progress: str = 'charOffset=0&msOffset=0') -> bytes:
    b = BOUNDARY.encode()
    return (b'--' + b + b'\r\nContent-Disposition: form-data; name="audio"\r\nContent-Type: application/octet-stream\r\nProgress: ' + progress.encode() + b'\r\nContent-ID: <' + cid.encode() + b'>\r\ntts-version: v2\r\n\r\n' + mp3 + b'\r\n\r\n')

def make_audio_end_part(cid: str) -> bytes:
    b = BOUNDARY.encode()
    return (b'--' + b + b'\r\nContent-Disposition: form-data; name="audio_end"\r\nContent-Type: application/octet-stream\r\nContent-ID: <' + cid.encode() + b'>\r\ntts-version: v2\r\n\r\n\r\n'
            + b'--' + b + b'\r\nContent-Disposition: form-data; name="empty"\r\n\r\n\r\n--' + b + b'--\r\n')

def make_http_status() -> bytes:
    b = BOUNDARY.encode()
    return b'HTTP/1.1 200 OK\r\nContent-Type: multipart/form-data; boundary=' + b + b'\r\n\r\n'

def build_speak_response_parts(dialog_id: str, mp3: bytes):
    cid = uuid.uuid4().hex
    status = make_http_status()
    meta_part = make_speak_meta_part(dialog_id, cid)
    audio_part = make_audio_part(cid, mp3) + make_audio_end_part(cid)
    return status, meta_part, audio_part

class Gateway:
    def __init__(self):
        self.ctx = None
        self.tasks = set()

    def make_ctx(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(CERT), str(KEY))
        ctx.set_ciphers('DEFAULT:@SECLEVEL=0')
        ctx.set_alpn_protocols(['h2', 'http/1.1'])
        return ctx

    async def handle_client(self, reader, writer):
        peer = writer.get_extra_info('peername')
        try:
            first = await asyncio.wait_for(reader.read(4096), timeout=5)
            if not first:
                writer.close(); return
            sni = parse_sni(first)
            if sni:
                log(f'[SNI-PASS] peer={peer} sni={sni}')
                await self.relay_sni(reader, writer, first, sni)
                return
            log(f'[DCS] peer={peer} TLS terminate (no SNI)')
            tls = TLSConn(self.ctx, reader, writer, first)
            try:
                await tls.handshake()
            except Exception as e:
                log(f'[TLS-ERR] peer={peer}: {type(e).__name__}: {e}')
                writer.close(); return
            log(f'[DCS] TLS established peer={peer}')
            await self.handle_dcs(tls, peer)
        except Exception as e:
            log(f'[CONN-ERR] peer={peer}: {type(e).__name__}: {e}')
        finally:
            try: writer.close()
            except Exception: pass

    async def relay_sni(self, reader, writer, first, sni):
        try:
            ip = socket.gethostbyname(sni)
            ur, uw = await asyncio.open_connection(ip, 443)
        except Exception as e:
            log(f'[SNI-PASS] connect {sni} err: {e}')
            writer.close(); return
        uw.write(first); await uw.drain()
        async def pipe(r, w):
            try:
                while True:
                    d = await r.read(65536)
                    if not d: break
                    w.write(d); await w.drain()
            except Exception: pass
            finally:
                try: w.close()
                except Exception: pass
        await asyncio.gather(pipe(reader, uw), pipe(ur, writer))

    async def handle_dcs(self, tls: TLSConn, peer):
        buf = bytearray()
        req8a = {}      # sid -> bytearray
        req3 = {}       # sid -> bytearray
        queries = {}    # sid -> {'req':..., 'packets':[], 'timer': Task, 'dialog':...}
        try:
            while True:
                data = await tls.read()
                if not data:
                    break
                buf += data
                while len(buf) >= 10:
                    if buf[0] != 0xae:
                        log(f'[FRAME] resync bad magic {buf[0]:#x} buf={bytes(buf[:16]).hex()}')
                        del buf[0]
                        continue
                    ln = int.from_bytes(buf[8:10], 'big')
                    if len(buf) < 10 + ln:
                        break
                    frame = bytes(buf[:10 + ln]); del buf[:10 + ln]
                    magic = frame[0]; sid = frame[1:5]; seq = int.from_bytes(frame[5:7], 'big')
                    typ = frame[7]; pl = frame[10:10 + ln]
                    await self.on_frame(tls, sid, seq, typ, pl, req8a, req3, queries)
        except Exception as e:
            log(f'[DCS-ERR] peer={peer}: {type(e).__name__}: {e}')
        finally:
            for q in queries.values():
                t = q.get('watcher')
                if t: t.cancel()
            log(f'[DCS] closed peer={peer}')

    async def send(self, tls, sid, typ, payload=b'', seq=65535):
        await tls.write(encode_frame(0xea, sid, seq, typ, payload))

    async def send_fa_complete(self, tls, sid, content: bytes):
        await self.send(tls, sid, 0xfa, fa_message(content))

    async def send_fa_fragmented(self, tls, sid, content: bytes):
        """对齐真实云端: seq1(12B头+2036B) -> seq2..(2048B) -> 末片 seq65533"""
        declared = len(content) + 8
        first = content[:2036]
        rest = content[2036:]
        await self.send(tls, sid, 0xfa, declared.to_bytes(4, 'little') + DCS_MAGIC + first, seq=1)
        seq = 2
        while len(rest) > 2048:
            chunk = rest[:2048]; rest = rest[2048:]
            await self.send(tls, sid, 0xfa, chunk, seq=seq)
            seq += 1
        if rest:
            await self.send(tls, sid, 0xfa, rest, seq=65533)

    async def on_frame(self, tls, sid, seq, typ, pl, req8a, req3, queries):
        if typ == 0x0:
            await self.send(tls, sid, 0xff, b'')
        elif typ == 0x2:
            log(f'[LOG2] sid={sid.hex()} len={len(pl)}')
            await self.send(tls, sid, 0xfd, b'{"status":0,"msg":"ok","data":[]}')
        elif typ == 0x80:
            log(f'[LOG80] sid={sid.hex()} len={len(pl)}')
            hdr = b'{"data_len":0,"data_type":0,"is_inner_push":0,"logid":1,"msgid":"1","sn":"1"}\n'
            body = (b'HTTP/1.1 200 OK\r\ncontent-type:multipart/form-data; boundary=' + BOUNDARY.encode() +
                    b'\r\n\r\n--' + BOUNDARY.encode() + b'\r\nContent-Disposition: form-data; name="empty"\r\n\r\n\r\n--' + BOUNDARY.encode() + b'--')
            await self.send(tls, sid, 0x81, len(hdr).to_bytes(4, 'big') + hdr + body)
        elif typ == 0x8a:
            if len(pl):
                req8a.setdefault(sid, bytearray()).extend(pl)
        elif typ == 0x8b:
            pass
        elif typ == 0x83:
            req = bytes(req8a.pop(sid, b''))
            first_line = req.split(b'\r\n', 1)[0][:200]
            log(f'[DCS-REQ] sid={sid.hex()} bytes={len(req)} {first_line!r}')
            await self.send(tls, sid, 0x7f, b'HTTP/1.1 204 No Content\r\nContent-Type: multipart/form-data; boundary=' + BOUNDARY.encode() + b'\r\n\r\n')
            await self.send(tls, sid, 0x7f, b'--' + BOUNDARY.encode() + b'\r\nContent-Disposition: form-data; name="empty"\r\n\r\n\r\n--' + BOUNDARY.encode() + b'--')
            await self.send(tls, sid, 0x7c, b'')
        elif typ == 0x3:
            log(f'[REQ3] sid={sid.hex()} seq={seq} len={len(pl)}')
            if len(pl):
                req3.setdefault(sid, bytearray()).extend(pl)
            if len(pl) == 0 and req3.get(sid):
                raw = bytes(req3.pop(sid, b''))
                req_obj = None
                try:
                    req_obj = json.loads(raw.rstrip(b'\x00').decode('utf-8', 'replace'))
                except Exception as e:
                    log(f'[QUERY] request parse err: {e} raw_head={raw[:120]!r}')
                dialog_id = ''
                try:
                    pam = json.loads(req_obj['pam'])
                    dialog_id = pam['value']['event']['header'].get('dialogRequestId', '')
                except Exception:
                    pass
                log(f'[QUERY] start sid={sid.hex()} bytes={len(raw)} dialog={dialog_id}')
                queries[sid] = {'req': req_obj, 'packets': [], 'watcher': None, 'dialog': dialog_id, 'speech_seen': False, 'start': time.time(), 'volume': extract_volume(req_obj)}
                await self.send(tls, sid, 0xf4, b'')
                await self.send(tls, sid, 0xf3, b'{"gather_suspected":false,"gather_suspected_int":0,"gather_type":1,"gather_wake":true,"gather_wake_int":1,"multi_vad_end_mode":1,"suspected_cache":0,"suspected_upload":0,"tts_hold_wake":1,"vad_end_mode":1}\n')
                log(f'[QUERY] request complete, waiting audio')
        elif typ == 0x10:
            log(f'[AUDIO] type0x10 len={len(pl)} sid={sid.hex()}')
            if sid not in queries and req3.get(sid):
                log(f'[QUERY] fallback finalize on type0x10 sid={sid.hex()} bytes={len(req3[sid])}')
                await self.on_frame(tls, sid, 65530, 0x3, b'', req8a, req3, queries)
        elif typ == 0x4:
            q = queries.get(sid)
            if q is None:
                return
            pkts = opus_packets_from_audio_frame(pl)
            if pkts:
                q['packets'].extend(pkts)
                if q.get('watcher') is None:
                    q['watcher'] = asyncio.create_task(self.watch_query(tls, sid, queries))
        elif typ == 0x12:
            pass
        else:
            log(f'[FRAME] sid={sid.hex()} seq={seq} type={typ:#x} len={len(pl)} head={pl[:40]!r}')

    async def watch_query(self, tls, sid, queries):
        try:
            while True:
                await asyncio.sleep(AUDIO_CHECK_INTERVAL)
                q = queries.get(sid)
                if not q:
                    return
                if len(q['packets']) < 10:
                    if time.time() - q['start'] > 12:
                        log(f'[QUERY] no audio timeout sid={sid.hex()}')
                        queries.pop(sid, None)
                        return
                    continue
                speech_seen, ended = await asyncio.to_thread(check_speech_end, list(q['packets']), q['speech_seen'])
                q['speech_seen'] = speech_seen
                if ended:
                    queries.pop(sid, None)
                    log(f'[QUERY] speech end detected packets={len(q["packets"])} elapsed={time.time()-q["start"]:.1f}s')
                    await self.process_query(tls, sid, q)
                    return
                if not speech_seen and time.time() - q['start'] > 15:
                    log(f'[QUERY] no speech timeout sid={sid.hex()} packets={len(q["packets"])}')
                    queries.pop(sid, None)
                    return
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log(f'[QUERY-ERR] {type(e).__name__}: {e}\n{traceback.format_exc()[:500]}')

    async def process_query(self, tls, sid, q):
        packets = q['packets']
        dialog_id = q.get('dialog', '')
        t_query = time.time()
        log(f'[QUERY] audio packets={len(packets)} sid={sid.hex()}')
        if not packets:
            return
        opus60 = await asyncio.to_thread(transcode_opus20_to_opus60, packets)
        log(f'[QUERY] transcoded packets={len(opus60)} transcode={time.time()-t_query:.2f}s')
        if not opus60:
            return
        intent_holder = {}
        stream_state = {'started': False, 'cid': uuid.uuid4().hex, 'chunks': 0, 'stt': '', 'sent_fb': False}

        def stop_pred(text):
            intent = du_intents.parse_volume_command(text)
            if intent:
                intent_holder['intent'] = intent
                return True
            return False

        async def on_stt(s):
            log(f'[XIAOZHI] stt={s!r} elapsed={time.time()-t_query:.2f}s')
            intent = du_intents.parse_volume_command(s)
            if intent:
                intent_holder['intent'] = intent
                return
            stream_state['stt'] = s
            if not stream_state['sent_fb']:
                stream_state['sent_fb'] = True
                asr = {'err_no': 0, 'result': {'word': [s], 'confident': [99]}, 'asr_align_begin': 0, 'asr_align_end': 0, 'raf': 0,
                       'early_return_duration_frame': 0, 'corpus_no': 0, 'sn': uuid.uuid4().hex, 'force_align_result': '',
                       'confidence_status': 0, 'product_id': 1154, 'product_line': 'dumi', 'other_params': '{\"fast_slow_early_return_thresh_ms\":0}\n',
                       'result_type': 'TS_RESULT_TYPE_ONEBSET', 'is_asr_correct_cfd': 1.0, 'sub_err_no': 0}
                await self.send(tls, sid, 0xfb, json.dumps(asr, ensure_ascii=False).encode('utf-8'))

        async def on_sentence_packets(batch, text_seg):
            if intent_holder.get('intent') or not batch:
                return
            mp3 = await asyncio.to_thread(opus_to_mp3_gain, batch, 16000, 2.5)
            if not mp3:
                return
            if not stream_state['started']:
                stream_state['started'] = True
                await self.send_fa_complete(tls, sid, make_http_status())
                await self.send_fa_complete(tls, sid, make_speak_meta_part(dialog_id, stream_state['cid']))
                log(f'[TTS] first sentence mp3={len(mp3)} elapsed={time.time()-t_query:.2f}s')
            stream_state['chunks'] += 1
            part = make_audio_part(stream_state['cid'], mp3, f'charOffset={stream_state["chunks"]}&msOffset=0')
            await self.send_fa_fragmented(tls, sid, part)
            log(f'[TTS] sentence#{stream_state["chunks"]} mp3={len(mp3)} elapsed={time.time()-t_query:.2f}s text={text_seg[:40]!r}')

        client = xb.XiaoZhiClient(XIAOZHI_DEVICE_ID)
        res = None
        for attempt in range(2):
            try:
                res = await client.query_opus_packets(
                    opus60, timeout=45, on_stt=on_stt, stop_predicate=stop_pred,
                    on_sentence_packets=on_sentence_packets,
                )
            except Exception as e:
                log(f'[XIAOZHI] err attempt={attempt+1} {type(e).__name__}: {e}')
                res = None
            if res and (res.get('stt') or res.get('text') or res.get('packets') or stream_state['started']):
                break
            log(f'[XIAOZHI] empty response attempt={attempt+1}, retrying' if attempt == 0 else '[XIAOZHI] empty response attempt=2')
        if not res:
            return

        intent = intent_holder.get('intent')
        if intent:
            directive = volume_directive(intent, dialog_id, q.get('volume', 60))
            if directive:
                log(f'[INTENT] volume action={intent} -> {directive["header"]["name"]} {directive["payload"]}')
                status, meta_part, _ = build_directive_response_parts(dialog_id, directive)
                silence = await asyncio.to_thread(make_silence_mp3, 0.25, 16000)
                _, speak_meta, speak_audio = build_speak_response_parts(dialog_id, silence)
                await self.send_fa_complete(tls, sid, status)
                await self.send_fa_complete(tls, sid, meta_part)
                await self.send_fa_complete(tls, sid, speak_meta)
                await self.send_fa_fragmented(tls, sid, speak_audio)
                asr = {'err_no': 0, 'result': {'word': [res.get('stt', '')], 'confident': [99]}, 'result_type': 'TS_RESULT_TYPE_ONEBSET', 'product_id': 1154, 'product_line': 'dumi', 'sn': uuid.uuid4().hex}
                await self.send(tls, sid, 0xfb, json.dumps(asr, ensure_ascii=False).encode('utf-8'))
                await self.send(tls, sid, 0xf9, b'')
                await self.send(tls, sid, 0xcf, json.dumps({'type': 1, 'logid': 1, 'data': {'err_no': 5010, 'err_msg': 'ERR_TYPE_CLOSE_SESSTION'}}).encode())
                return

        if stream_state['started']:
            await self.send_fa_fragmented(tls, sid, make_audio_end_part(stream_state['cid']))
            await self.send(tls, sid, 0xf9, b'')
            await self.send(tls, sid, 0xcf, json.dumps({'type': 1, 'logid': 1, 'data': {'err_no': 5010, 'err_msg': 'ERR_TYPE_CLOSE_SESSTION'}}).encode())
            log(f'[TTS] streamed response done chunks={stream_state["chunks"]} elapsed={time.time()-t_query:.2f}s')
            return

        log(f'[XIAOZHI] text={res.get("text","")[:200]!r} packets={len(res.get("packets", []))}')
        if not res.get('packets'):
            return
        mp3 = await asyncio.to_thread(opus_to_mp3_gain, res['packets'], 16000, 2.5)
        try:
            (CAPDIR / 'tts_last.mp3').write_bytes(mp3)
        except Exception:
            pass
        log(f'[TTS] mp3 bytes={len(mp3)}')
        stt_text = res.get('stt', '')
        status, meta_part, audio_part = build_speak_response_parts(dialog_id, mp3)
        await self.send_fa_complete(tls, sid, status)
        await self.send_fa_complete(tls, sid, meta_part)
        await self.send_fa_fragmented(tls, sid, audio_part)
        if not stream_state['sent_fb']:
            asr = {'err_no': 0, 'result': {'word': [stt_text], 'confident': [99]}, 'asr_align_begin': 0, 'asr_align_end': 0, 'raf': 0,
                   'early_return_duration_frame': 0, 'corpus_no': 0, 'sn': uuid.uuid4().hex, 'force_align_result': '',
                   'confidence_status': 0, 'product_id': 1154, 'product_line': 'dumi', 'other_params': '{\"fast_slow_early_return_thresh_ms\":0}\n',
                   'result_type': 'TS_RESULT_TYPE_ONEBSET', 'is_asr_correct_cfd': 1.0, 'sub_err_no': 0}
            await self.send(tls, sid, 0xfb, json.dumps(asr, ensure_ascii=False).encode('utf-8'))
        await self.send(tls, sid, 0xf9, b'')
        await self.send(tls, sid, 0xcf, json.dumps({'type': 1, 'logid': 1, 'data': {'err_no': 5010, 'err_msg': 'ERR_TYPE_CLOSE_SESSTION'}}).encode())
        log(f'[TTS] response sent mp3={len(mp3)} elapsed={time.time()-t_query:.2f}s')

    async def run(self):
        self.ctx = self.make_ctx()
        server = await asyncio.start_server(self.handle_client, '0.0.0.0', PORT)
        log(f'du_gateway listening :{PORT}')
        async with server:
            await server.serve_forever()

if __name__ == '__main__':
    asyncio.run(Gateway().run())
