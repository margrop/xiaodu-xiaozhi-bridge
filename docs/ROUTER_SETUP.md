# 路由器接管配置

## 前提

- 路由器运行 ImmortalWrt / OpenWrt，使用 `nftables`（`inet fw4` 链）。
- 路由器可通过 SSH 以 root 登录。
- 网关主机运行 `scripts/du_gateway.py`，监听 `8544`。
- 示例地址使用 RFC 5737 TEST-NET-1，请替换为实际地址：
  - 网关主机：`192.0.2.10`
  - 路由器 LAN 地址：`192.0.2.1`
  - 音箱：`192.0.2.76`、`192.0.2.75`

## 关闭 flow offload

DNAT 到用户态网关前需关闭 flow offload：

```sh
uci set firewall.@defaults[0].flow_offloading=0
uci commit firewall
/etc/init.d/firewall restart
```

## 应用幂等规则

```sh
PROXY_IP=192.0.2.10 \
ROUTER_IP=192.0.2.1 \
DEVICES="192.0.2.76 192.0.2.75" \
LAN_IF=br-lan \
ssh root@192.0.2.1 'sh -s' < scripts/router_rules.sh
```

规则作用：

- 对每个 `DEVICE`，把来自 `LAN_IF` 的 TCP 443 DNAT 到 `PROXY_IP:8544`。
- 对 `DEVICE → PROXY_IP:8544` 的流量 SNAT 为 `ROUTER_IP`，保证回程对称。
- 规则注释以 `xiaodu-` 开头；脚本每次执行先删除旧规则，再重新插入。

## 分流逻辑

网关监听 `:8544` 并嗅探 ClientHello SNI：

- 有 SNI（`xiaodu.baidu.com`、`ota.baidu.com` 等）→ 原始 TCP 透传到真实百度。
- 无 SNI → 用本地 Let's Encrypt 证书终止 TLS，作为 DCS 假网关。

端口 80 不做拦截，设备 `/generate_204` 与 `/saiya/log` 继续直连百度。

## 验证

```sh
# 路由器上查看规则
nft list chain inet fw4 dstnat | grep xiaodu
nft list chain inet fw4 srcnat | grep xiaodu

# 网关日志
tail -f captures/gateway/du_gateway.log
```
