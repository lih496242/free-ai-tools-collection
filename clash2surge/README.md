# clash2surge

把 Clash（Meta）YAML 配置里的 `proxies:` 节点转换成 Surge 配置。
本地文件转换，不联网、不拉取订阅链接。

Convert the `proxies:` section of a Clash (Meta) YAML config into a Surge
configuration. Local file in, local file out; no network access, no
subscription fetching.

## 为什么需要它 / Why

很多机场只给 Clash 订阅。把节点手工抄进 Surge 既慢又容易抄错，
而且有个硬限制必须先知道：

**Surge 不支持 VLESS。** Surge 官方支持 Trojan、Shadowsocks、AnyTLS、
VMess、Hysteria2、TUIC、WireGuard 等协议，但没有 VLESS 实现。
订阅里如果全是 VLESS 节点，任何转换工具都变不出能在 Surge 里用的
配置——只能让服务商提供其他协议的节点。本工具对 VLESS 节点的处理是
**明确报错并跳过**（见下），绝不静默丢弃、也绝不把 VLESS 伪装成
其他协议写出去。

## 支持的协议矩阵 / Protocol support

| Clash `type` | Surge 输出 | 说明 |
|---|---|---|
| `trojan` | `trojan` | 含 `sni`、`skip-cert-verify`、ws 传输、`udp-relay` |
| `ss` / `shadowsocks` | `ss` | 含 `encrypt-method`；支持 `obfs` 插件（`obfs`/`obfs-host`），其他插件（如 `v2ray-plugin`）报错跳过 |
| `anytls` | `anytls` | 含 `sni`、`skip-cert-verify`、`udp-relay` |
| `vmess` | `vmess` | 含 `tls`、`sni`、ws 传输（`ws-path`/`ws-headers`）、`vmess-aead=true`；grpc/h2 传输报错跳过 |
| `hysteria2` / `hy2` | `hysteria2` | `download-bandwidth` 取 Clash 的 `down` 值，缺省 100 |
| **`vless`** | **不支持，报错跳过** | Surge 无 VLESS 实现，见下 |
| 其他（`snell`、`tuic`、`wireguard` 等） | 本工具未转换，报错跳过 | Surge 本身支持 TUIC/WireGuard，但本工具暂未实现其字段映射 |

## VLESS 如何处理

- 每个 VLESS 节点都会在 stderr 打印警告并计数，例如：

  ```
  Converted 5 node(s).
  WARNING: skipped 1 VLESS node(s) -- Surge does not support VLESS: Example VLESS (skipped)
  ```

- 如果一个节点都转不出来（例如订阅全是 VLESS），工具以退出码 `1`
  结束、不写输出文件，并说明原因，避免生成一份看似正常、实际为空的
  配置。
- 其他无法转换的节点（缺 `password`、不支持的插件/传输等）同样逐条
  警告并写明原因，不会生成残缺的代理行。

另外，名字里带「剩余流量 / 到期 / 官网」等字样的账号信息伪节点默认
过滤（`--keep-info` 可保留）；重名节点自动加 `-2`、`-3` 后缀；
名字中的逗号/等号会被替换（Surge 语法不允许）。

## 用法 / Usage

需要 Python 3.9+。装了 PyYAML 时用它解析（支持 flow 风格
`- {name: ..., type: ...}`）；没装则自动用内置的简易解析器处理常见
的块式 `proxies:` 布局，零依赖也能跑。

```bash
# 基本用法：输入 Clash YAML，输出完整 Surge 配置
python3 clash2surge.py clash.yaml surge.conf

# 只输出 [Proxy] 段，自己拼进现有配置
python3 clash2surge.py clash.yaml surge.conf --proxy-only

# 输出到 stdout / 从 stdin 读入
python3 clash2surge.py clash.yaml -
cat clash.yaml | python3 clash2surge.py - surge.conf

# 保留账号信息伪节点、自定义策略组名
python3 clash2surge.py clash.yaml surge.conf --keep-info --group-name MyProxy
```

退出码：`0` 成功（可能带跳过警告）；`1` 没有可转换的节点；
`2` 输入读不了或没有 `proxies:` 段。转换统计与警告走 stderr，
所以输出到 stdout 时配置本身是干净的。

生成的完整配置包含 `[General]`（基础 DNS/跳过代理设置）、`[Proxy]`、
一个 `select` 策略组和 `[Rule]`（`GEOIP,CN,DIRECT` + `FINAL`）。
规则只是最小可用骨架，按自己的需求改。

## 样例 / Example

输入（节选自 [`examples/clash-sample.yaml`](examples/clash-sample.yaml)，
全部为虚构节点）：

```yaml
proxies:
  - name: "Example Trojan"
    type: trojan
    server: trojan.example.com
    port: 443
    password: "example-trojan-password"
    sni: trojan.example.com
    udp: true
  - name: "Example VLESS (skipped)"
    type: vless
    server: vless.example.com
    port: 443
    uuid: 00000000-1111-2222-3333-555555555555
```

输出（完整版见 [`examples/surge-sample.conf`](examples/surge-sample.conf)，
由本工具对样例输入实际生成）：

```ini
[Proxy]
DIRECT = direct
Example Trojan = trojan, trojan.example.com, 443, password=example-trojan-password, sni=trojan.example.com, udp-relay=true
```

同时 stderr 报告：`Converted 5 node(s).`、跳过 1 个 VLESS、
过滤 1 个账号信息伪节点。

## 测试 / Tests

```bash
python3 -m unittest discover -s tests -v
```

21 个用例，全部用虚构节点 mock，不联网：五种协议的字段映射、
VLESS 跳过与计数、全 VLESS 时退出码为 1、无 PyYAML 的回退解析、
伪节点过滤、重名去重、缺字段不生成残缺行等。

## 限制 / Limitations

- 不拉取订阅 URL、不做节点测速/筛选，只做格式转换；输入必须是已经
  拿到的 Clash YAML 文件。
- TUIC、WireGuard 本工具未实现（Surge 本身支持），遇到会报错跳过。
- VMess/Trojan 只支持 tcp 与 ws 传输；grpc、h2 等报错跳过。
- Shadowsocks 只支持 `obfs` 插件；`v2ray-plugin` 等报错跳过。
- Hysteria2 的端口跳跃（`ports` 字段）未映射，只用单个 `port`。
- `[General]` 与 `[Rule]` 是最小骨架，不含分流规则集、MITM、脚本等
  个人配置；已有 Surge 配置的用户建议用 `--proxy-only` 只取节点段。
- 无 PyYAML 时的回退解析器只处理块式布局，不支持 flow 风格条目；
  需要时 `pip install pyyaml`。

## 安全提醒

Clash YAML 和生成的 Surge 配置里都含有节点密码/UUID，等同于账号
凭证：不要把真实订阅文件、转换结果提交到公开仓库或发给他人。
本仓库的样例与测试全部使用虚构节点。
