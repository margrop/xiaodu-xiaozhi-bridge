# XiaoDu XiaoZhi Bridge

小度音箱本地 DCS 网关与 XiaoZhi 语音桥：在局域网内接管小度音箱的 DCS 长连接，将语音查询转发到本地 XiaoZhiServer，并用 XiaoZhi TTS 播报回答。

## 功能

- 无 SNI 的 DCS TLS 连接终止（设备信任 Let's Encrypt 证书）
- 有 SNI 的请求透明透传到真实百度服务
- RTOS DCS 自定义二进制帧解析与响应
- 20 ms Opus 语音包 → XiaoZhiServer 60 ms Opus 输入
- XiaoZhi 按句流式 TTS → MP3 → DCS `Speak` 指令下发
- 本地音量/静音意图：`SetVolume` / `AdjustVolume` / `SetMute`
- 能量 VAD 语音结束检测
- ImmortalWrt/OpenWrt `nftables` 幂等 DNAT/SNAT 规则

## 架构

```mermaid
flowchart LR
    Speaker[小度音箱] -->|TLS 443, 无 SNI DCS| Router[路由器 DNAT/SNAT]
    Speaker -->|TLS 443, SNI=xiaodu.baidu.com| Router
    Router --> Gateway[du_gateway.py :8544]
    Router -->|SNI 透传| Baidu[真实百度服务]
    Gateway -->|Opus 20ms -> 60ms| XiaoZhi[XiaoZhiServer ws /xiaozhi/v1/]
    XiaoZhi -->|TTS Opus| Gateway
    Gateway -->|Speak / 音量 directive| Speaker
```

## 目录

```text
.
├── scripts/
│   ├── du_gateway.py       # 本地 DCS 假网关 + XiaoZhi 桥接
│   ├── xiaozhi_bridge.py   # XiaoZhi WebSocket 客户端与音频转码
│   ├── du_intents.py       # 本地音量/静音意图解析
│   └── router_rules.sh     # 路由器幂等 nftables 规则
├── docs/
│   ├── PROTOCOL.md         # RTOS DCS 协议笔记
│   ├── ROUTER_SETUP.md     # 路由器接管配置
│   └── DESIGN_NOTES.md     # 实现要点与问题排查记录
└── certs/
    └── README.md           # TLS 证书放置说明
```

## 依赖

- Python 3.10+
- `websockets`
- `ffmpeg`（含 `libopus`、`libmp3lame`）
- 路由器：ImmortalWrt/OpenWrt（`nftables`）
- 一个可签发 Let's Encrypt 证书的域名（DNS-01 或 HTTP-01）

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## TLS 证书

设备会校验 DCS 主连接的证书，并且信任 ISRG Root X1。将证书放到：

```text
certs/fullchain.pem
certs/privkey.pem
```

也可通过环境变量覆盖：

```sh
export TLS_CERT=/path/to/fullchain.pem
export TLS_KEY=/path/to/privkey.pem
```

证书域名无需与设备请求的 SNI 匹配（DCS 主连接无 SNI）。可用 acme.sh 等方式签发，例如：

```sh
acme.sh --issue --dns dns_cf -d example.com
acme.sh --install-cert -d example.com \
  --fullchain-file "$PWD/certs/fullchain.pem" \
  --key-file "$PWD/certs/privkey.pem"
```

## 配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `TLS_CERT` | `certs/fullchain.pem` | TLS 证书链 |
| `TLS_KEY` | `certs/privkey.pem` | TLS 私钥 |
| `XIAOZHI_HOST` | `127.0.0.1` | XiaoZhiServer 地址 |
| `XIAOZHI_PORT` | `8000` | XiaoZhiServer 端口 |
| `XIAOZHI_DEVICE_ID` | `xiaodu-speaker` | 传给 XiaoZhiServer 的设备标识 |

网关监听端口固定为 `8544`。

## 路由器接管

在路由器上关闭 flow offload，并把目标音箱的 TCP 443 DNAT 到运行网关的主机：

```sh
PROXY_IP=192.0.2.10 \
ROUTER_IP=192.0.2.1 \
DEVICES="192.0.2.76 192.0.2.75" \
LAN_IF=br-lan \
ssh root@192.0.2.1 'sh -s' < scripts/router_rules.sh
```

示例 IP 使用 RFC 5737 TEST-NET-1，请替换为实际地址。详见 [docs/ROUTER_SETUP.md](docs/ROUTER_SETUP.md)。

## 运行

```sh
.venv/bin/python scripts/du_gateway.py
```

启动后：

1. 路由器把音箱 443 流量 DNAT 到网关主机 `:8544`。
2. 网关根据 ClientHello SNI 分流：
   - 有 SNI：原始 TCP 透传到真实百度。
   - 无 SNI：使用本地证书终止 TLS，作为 DCS 假网关。
3. 对音箱说「小度小度，今天天气怎么样」，语音经 XiaoZhiServer 处理后由音箱播报。

## 调试

- 网关日志：`captures/gateway/du_gateway.log`
- 最近一次 TTS 样本：`captures/gateway/tts_last.mp3`
- 网关启动前请确认 `ffmpeg` 可用。

## 已知限制

- 依赖设备信任 Let's Encrypt 证书；设备固件更新后可能需要重新验证。
- 路由器重启后需重新应用 `router_rules.sh`。
- 仅处理 DCS 语音查询与音量/静音意图；其他 DCS 指令返回空响应或 204。
- XiaoZhiServer 偶发空响应时，网关会重试一次。

## 许可

MIT，见 [LICENSE](LICENSE)。
