# open-redirect-guard — 登录成功，却被送去假网站

在线演示：https://tech-demos-17b.pages.dev/#redirect

## 问题

登录页带了个 `next` 参数：`/login?next=/orders`，登录成功跳回去。
攻击者把链接换成 `/login?next=https://evil.example` 发给受害者——
受害者在真站输完账号密码，登录真的成功，然后被送到一个像素级
复制的假站，假站说「会话过期，请重新登录」，密码就交出去了。
这叫 open redirect（开放重定向）。

最常见的防法是查字符串前缀：`target.startswith('/')`，以为
以 `/` 开头就是站内路径。浏览器不这么想，下面这些全都以 `/`
开头、全都会离开本站：

- `//evil.example`：协议相对 URL，`//` 后面就是主机名。
- `/\evil.example`：浏览器把反斜杠当斜杠读，等价于 `//evil`。
- `/%2fevil.example`、`/%5cevil.example`、`/%252fevil.example`：
  编码（甚至双重编码）的斜杠/反斜杠，下游一解码就成 `//evil`。
- `//trusted.example@evil.example`：`@` 前面是装饰用的
  userinfo，真实主机是 `@` 后面的 evil。
- `/<Tab>/evil.example`：浏览器解析 URL 前会默默删掉所有
  Tab/换行，检查时看到的和跳转时执行的不是同一个字符串。
- `/／evil.example`：全角斜杠，某些环节做 NFKC 规范化后
  就变成真斜杠。

不以 `/` 开头的还有 `https://trusted.example@evil.example`
（看着像自家域名，真实主机是 evil）、`\\evil.example`、
`javascript:` / `data:` / `vbscript:` 伪协议。

## 守卫

1. **只放行两种形状**：站内根路径（`/dashboard`、
   `/orders?id=7`、`?tab=billing`、`#top`），或主机在
   `allowed_hosts` 白名单里的绝对 `http(s)://` 地址。白名单
   精确匹配主机；子域名必须显式写 `*.example.com` 才放行
   （且不含主域名本身）；没写端口的条目只放行默认端口。
   其余一律回落到安全默认页，连不安全的 `default` 本身
   也会被换成 `/`。
2. **先解包再判断**：百分号编码（含双重编码）、反斜杠、
   首尾空白、嵌入的 Tab/换行/控制字符、`@` 混淆、全角
   斜杠仿冒，先按浏览器/下游的实际解析方式还原，再决定
   去向。拦截原因带稳定错误码，按攻击类别区分
   （`protocol_relative` / `backslash_redirect` /
   `percent_encoded_slash` / `double_percent_encoding` /
   `userinfo_confusion` / `control_char_smuggling` /
   `unicode_lookalike` / `dangerous_scheme` …），
   并指出真实落点主机。
3. **干净路径不误伤**：`/a/../b` 规范化成 `/b` 照常放行；
   查询参数里编码的斜杠（`/search?q=%2Fhelp`）是数据不是
   主机名，照常放行。只管「主机名位置」，不管路径内容。
4. **先审计再改造**：`--audit` 扫一遍日志里记录过的
   `next` 值，逐条定位哪些会把人送出站、用的哪一招；
   有不安全目标退出码 1，挂 CI/cron。

接入登录处理就是一行：

```python
from redirect_guard import safe_next
return redirect(safe_next(request.args.get("next"),
                          allowed_hosts=("app.example.com",)))
```

## 实测

12 组坏跳转（协议相对、反斜杠、编码斜杠、编码反斜杠、
双重编码、两种 `@` 混淆、明文外站、UNC 式反斜杠、
Tab 夹带、`javascript:`、全角斜杠）：朴素
`startswith('/')` 前缀检查放行 8/12，守卫 12/12 全拦
并逐条定位原因。8 组站内干净路径（普通路径、带查询、
`/a/../b`、带锚点、纯查询、纯锚点、白名单绝对地址、
查询里带编码斜杠）：前缀检查误拦 3/8，守卫 8/8 放行
零误拦。20 个测试全过，含白名单通配/端口、审计与
`--check` 退出码。

## 跑

```bash
python3 redirect_guard.py --demo
python3 redirect_guard.py --audit examples/targets-bad.json    # 退出码 1
python3 redirect_guard.py --audit examples/targets-clean.json  # 退出码 0
python3 redirect_guard.py --check '/%2fevil.example'           # 退出码 1
python3 redirect_guard.py --check 'https://trusted.example/dashboard' \
    --allowed-host trusted.example
python3 -m unittest discover -s tests
```

## 边界

守卫不知道「本站是哪个主机」：不传 `allowed_hosts` 时，
连自家域名的绝对地址也会被拦（宁可回落默认页）；
同站跳转请用根路径，跨子域跳转把目标主机写进白名单。
协议相对 URL（`//host/...`）即使主机在白名单里也拦，
请写显式 `https://`，避免降级到 http；白名单里的
`http://` 地址会原样放行，要强制 https 请在调用方
只生成 https 链接。裸相对路径（`dashboard`，不带
开头 `/`）会被拦并回落默认页——传根路径即可。
同形异义字域名（如西里尔字母仿冒）不在白名单里，
会被当作外站拦下；守卫不做域名信誉判断，白名单里
写了什么就信什么。
