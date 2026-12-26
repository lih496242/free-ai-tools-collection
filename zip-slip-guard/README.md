# zip-slip-guard — 解压一下，文件跑出去了

在线演示：https://tech-demos-17b.pages.dev/#zipslip

## 问题

用户上传一个压缩包，你解压到 `dest/`。包里有一条叫
`../../etc/cron.d/evil`，拼路径一写，文件落到目标目录外面——
这就是 Zip Slip。只查字符串里有没有 `..` 远远不够，真实攻击
用的是这几招：

- **绝对路径** `/etc/passwd`、**Windows 盘符** `C:\Windows\evil`、
  **UNC** `\\server\share\evil`：路径拼接时绝对路径会把目标目录
  整个丢掉。
- **反斜杠穿越** `..\..\evil`：在 Linux 上是普通文件名，
  同一个包在 Windows 上解压就是穿越。
- **符号链接两步走**：先放一条 `link -> /etc`，再放
  `link/cron.d/evil`。每条单独看都正常，第二条顺着第一条
  写到外面去了。链式 `a -> b`、`b -> /outside`、`a/evil` 同理。
- **目标目录里预埋的符号链接**：包没问题，但 `dest/sub` 早被
  换成指向外面的链接，写 `sub/evil` 一样跑出去。

反过来，`a/../b.txt`（折回目录内）、`..hidden/file.txt`、
中文文件名、指向包内的符号链接都是正常条目，误拦就是事故。

## 守卫

1. **整包按顺序审计**：`audit_entries()` 逐条解析落点，
   后面的条目按前面声明的符号链接展开再判断，问题带稳定
   错误码（`path_traversal` / `backslash_traversal` /
   `absolute_path` / `windows_drive` / `unc_path` /
   `absolute_symlink` / `symlink_escape` /
   `through_symlink_escape`），并定位到条目和越界落点。
2. **整包拒绝**：`safe_extract()` 只要有一条越界，整个包
   不解压（不留一半文件）；从不创建符号链接（包内链接
   跳过并计数）；写每个文件前复核真实父路径，
   挡目标目录里预埋的符号链接；声明解压总大小有上限。
3. **挂 CI**：`--audit` 有越界退出码 1，干净退出码 0。

## 实测

12 组坏包（`../`、嵌套 `../`、绝对路径、盘符、反斜杠穿越×2、
符号链接绝对/相对逃逸后写入、符号链接指 `/etc/passwd`、UNC、
深层 `../`、符号链接链）：无脑解压 12/12 落到 `dest/` 外，
守卫 12/12 全拦并定位到条目与落点。8 组干净包（嵌套目录、
中文名、`./` 前缀、内部 `..`、包内符号链接、`..hidden` 目录…）
零误拦。15 个测试全过，含真 zip 审计、整包拒绝不留文件、
目标目录预埋符号链接拒绝。

## 跑

```bash
python3 zip_guard.py --demo
python3 examples/make_examples.py
python3 zip_guard.py --audit examples/bad.zip    # 退出码 1，逐条报越界
python3 zip_guard.py --audit examples/clean.zip  # 退出码 0
python3 zip_guard.py --extract examples/clean.zip --dest /tmp/out
python3 -m unittest discover -s tests
```

## 边界

只处理 zip（tar 的符号链接/硬链接语义不同，要另写审计，
思路相同）。审计按条目声明的顺序解析符号链接；
解压时不创建符号链接，所以依赖包内链接的软件包解压后
链接会缺失（计数会报出来），需要链接的场景请在审计通过后
自行重建指向包内的链接。文件名编码按 zip 规范解码，
老工具写出的非 UTF-8 文件名可能显示乱码，但落点判断不受影响。
