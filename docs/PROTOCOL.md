# 小度音箱 RTOS DCS 协议笔记

## 1. 网络行为

- 设备在 LAN 内没有监听端口；主要主动连接云端 443。
- 周期性 UDP 组播 `239.255.0.100:19704`，载荷含 ASCII 设备 ID。
- 周期性 SSDP M-SEARCH `239.255.255.250:1900`。
- 周期性 ARP 扫描局域网设备。
- 端口 80 明文 HTTP：`GET /generate_204`、`POST /saiya/log?`。
- 端口 443：
  - SNI `xiaodu.baidu.com` / `ota.baidu.com` 等：百度 HTTPS API。
  - 无 SNI 长连接：DCS 主连接（百度通配符证书）。
  - TLS ClientHello 为 TLS 1.2，无 ALPN。
  - Python/OpenSSL 默认 `SECLEVEL=2` 可能拒绝该 ClientHello；服务端需 `set_ciphers('DEFAULT:@SECLEVEL=0')`。
  - 设备信任 Let's Encrypt（ISRG Root X1）；无 SNI 连接可用任意 LE 证书终止 TLS。
  - 设备不信任自签证书及部分商业 DV 中间证书链。

## 2. RTOS DCS 自定义帧

帧头 10 字节：

```text
magic(1B) | sid(4B) | seq(2B BE) | type(1B) | length(2B BE) | payload(length)
```

- 设备 → 服务器：magic `0xae`
- 服务器 → 设备：magic `0xea`

### 设备请求类型

| type | 含义 |
|---|---|
| `0x00` | ping/keepalive（len=0），服务器回 `0xff` len=0 |
| `0x02` | 日志/遥测 JSON，服务器回 `0xfd {"status":0,"msg":"ok","data":[]}` |
| `0x80` | 日志/遥测 JSON，服务器回 `0x81`（4B BE 头长度 + JSON 头 + HTTP 200 响应） |
| `0x8a` | HTTP 风格 DCS 请求（`method: POST`、`scheme: https`、`path: /dcs/v1/events...` + multipart body），分片 seq=0..N，末片 seq=0xfffb len=0；随后 `0x8b`、`0x83` |
| `0x03` | 语音查询请求 JSON（`pam` 内含 clientContext + event `ListenStarted`），seq=1..N，末片 seq=0xfffa len=0 |
| `0x10` | 语音查询附属 1200B 数据（可忽略） |
| `0x04` | 音频帧：payload 内含若干 168B 包 = 8B 头 `00 00 00 a0 00 00 00 a0` + 160B Opus packet（48 kHz mono 20 ms，TOC `0xbc`） |
| `0x12` | 空控制帧 |

### 服务器响应类型

| type | 含义 |
|---|---|
| `0x7f` | HTTP 响应文本（`HTTP/1.1 204 No Content...` 或 multipart body），用于 `0x8a` 请求 |
| `0x7c` | HTTP 响应结束（len=0） |
| `0xf4` | 查询响应开始（len=0） |
| `0xf3` | VAD/gather 配置 JSON |
| `0xfa` | DCS 响应消息（HTTP 状态/元数据/音频） |
| `0xfb` | ASR 结果 JSON |
| `0xf9` | 结束（len=0） |
| `0xcf` | 会话关闭 JSON（`ERR_TYPE_CLOSE_SESSTION`） |
| `0xff` | `0x00` ping 应答（len=0） |
| `0xfd` | `0x02` 日志应答 |
| `0x81` | `0x80` 日志应答 |

## 3. `0xfa` 消息格式

`0xfa` payload 结构：

```text
[4B LE declared_len][8B "dcs\0\0\0\0\0"][content]
```

- `declared_len` = `len(content) + 8`（包含 8B `dcs` magic）。
- 单帧发送时 seq=65535；分片发送时 seq=1..N，末片 65533/65534。
- seq 1 首片带 4B 长度 + `dcs` magic；后续分片为原始 content 续片。

## 4. 语音查询响应

元数据 multipart part：

```text
name="metadata"
Content-Type: application/json; charset=utf-8

{"directive":{"header":{"name":"Speak","namespace":"ai.dueros.device_interface.voice_output","messageId":...,"dialogRequestId":...},"payload":{"format":"AUDIO_MPEG","url":"cid:<cid>","token":...}}}
```

音频 multipart part：

```text
name="audio"
Content-Type: application/octet-stream
Progress: charOffset=<n>&msOffset=0
Content-ID: <cid>
tts-version: v2

<MP3 frames>
```

结束 part：`name="audio_end"`、`name="empty"`，最终 boundary `--...--`。

关键点：

- `0xfa` 长度字段必须是 `content_len + 8`。
- 语音查询后需返回 `0xfb` ASR 结果，再 `0xf9` / `0xcf`，设备才能正常结束会话并播放。
- 按句流式下发时，首个音频 part 之前需先发送 HTTP 状态与 `metadata` part。
- 本地音量/静音意图使用 `speaker_controller` 的 `SetVolume` / `AdjustVolume` / `SetMute` directive；发送后附带 0.25 s 静音 Speak 音频，避免设备停留在查询状态。

## 5. 设备身份字段

设备明文请求中包含以下身份字段（不同设备取值不同）：

- `dueros-device-id` / `cuid` / `bdcuid`
- `device_sn`
- `client_id`
- `user-agent`
- `pfm`、`app`、`ver`
- `Authorization: Bearer ...`、Cookie `BDUSS`

## 6. 音频格式

- 设备上传：Opus packet，48 kHz mono 20 ms，固定 160B 填充；TOC `0xbc`。
- 桥接：20 ms Opus → Ogg → ffmpeg → 16 kHz 60 ms Opus → XiaoZhiServer manual 模式。
- 下行 TTS：XiaoZhi Opus 60 ms → Ogg → ffmpeg libmp3lame 16 kHz 64 kbps + `volume=2.5`。
