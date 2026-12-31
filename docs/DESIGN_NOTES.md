# 设计要点与问题排查记录

## 接管思路

1. 设备在 LAN 内无监听端口，语音交互走无 SNI 的 TLS 长连接。
2. 路由器将音箱 TCP 443 DNAT 到网关主机；网关根据 SNI 分流：
   - 有 SNI：透明透传百度 HTTPS API。
   - 无 SNI：用 Let's Encrypt 证书终止 TLS，解析 RTOS DCS 自定义帧。
3. 语音查询帧中的 20 ms Opus 包转码为 60 ms Opus 后送入 XiaoZhiServer。
4. XiaoZhi TTS 转 MP3，通过 DCS `Speak` multipart 响应下发。

## 关键实现

- **TLS**：服务端 `SSLContext.set_ciphers('DEFAULT:@SECLEVEL=0')`，兼容设备 ClientHello。
- **帧解析**：`magic | sid | seq | type | length | payload`，设备 magic `0xae`，服务器 `0xea`。
- **语音结束检测**：查询期间设备持续上传音频（含静音），使用能量 VAD 判断语音结束（0.4 s 静音）。
- **流式 TTS**：XiaoZhi 每生成一句，立即转 MP3 并作为 DCS `audio` multipart part 下发；ASR 结果 `0xfb` 提前发送。
- **响度**：XiaoZhi TTS 比百度 TTS 低约 8.6 dB，MP3 转换加入 `volume=2.5`。

## 问题排查表

| 问题 | 现象 | 排查过程 | 根因 | 修复/结论 |
|---|---|---|---|---|
| 设备无 LAN 端口 | TCP/UDP 扫描无监听 | 全端口扫描 + conntrack/tcpdump | 固件仅出站连接云端 | 路由器 DNAT/SNAT 接管出站 443 |
| TLS 握手失败 | 设备 ClientHello 后服务端立即 FIN | 对比不同 SSLContext 配置 | 默认 SECLEVEL=2 不兼容设备 ClientHello | `set_ciphers('DEFAULT:@SECLEVEL=0')` |
| 证书不被设备接受 | 自签/部分 DV 链握手后设备关闭 | 逐项测试证书链 | 设备信任 ISRG Root X1，不信任其他测试链 | 使用 Let's Encrypt 证书 |
| 音频无法识别 | 160B 包直接发 XiaoZhi 返回空 STT | ffmpeg 解码确认 20 ms Opus；XiaoZhi 需要 60 ms 帧 | 帧长不匹配 | 20 ms Opus → Ogg → ffmpeg → 16 kHz/60 ms Opus |
| 查询后持续收到音频 | 日志持续出现 `0x04`，空闲计时器不触发 | 解码 RMS 发现含静音帧 | 查询期间设备连续上传麦克风音频 | 能量 VAD 检测语音结束 |
| 设备不播放 Speak | 响应发送后无声、设备继续发音频 | 对比真实响应帧 | 1) `0xfa` 长度字段错误；2) 缺 ASR 结果/结束帧 | 长度改为 `content_len + 8`；发送 `0xfb`、`0xf9`、`0xcf` |
| 音量意图后设备卡住 | 音量改变后下一次查询不播报 | 对比有无静音 Speak 音频的响应 | 意图响应只发 directive，设备仍停留在查询状态 | 意图响应附带 0.25 s 静音 Speak 音频 |
| TTS 声音偏小 | 播放声音偏小 | ffmpeg volumedetect 对比 | XiaoZhi TTS 比百度 TTS 低约 8.6 dB | MP3 转换加入 `volume=2.5` |
| 回复延迟高 | 语音结束后约 10 s 才播报 | 分解日志耗时 | 等待完整 LLM/TTS 后才下发 | VAD 提速 + 按句流式 TTS |
| 分片流式卡顿 | 每 10 包分片首音更快但播放卡顿 | 试听 + 分析 MP3 编码器延迟 | 每片独立 MP3 编码产生间隙 | 回退按句流式 |
| XiaoZhi 偶发空响应 | 日志 `text='' packets=0` | 日志确认连接/转码正常 | 服务端偶发空响应 | 网关重试一次 |

## 已知限制

- 依赖设备信任 Let's Encrypt 证书；固件升级后需重新验证。
- 路由器重启后需重新应用 `router_rules.sh`。
- 仅实现语音查询与音量/静音意图；其他 DCS 指令返回空响应或 204。
