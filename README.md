# Kiri

本地 TCP / SOCKS5 中继，通过分块写入首段 TLS ClientHello 或 HTTP 头调整发送节奏，
支持精确路由、分组自学习和纯键盘 TUI。固定监听 `127.0.0.1`，无需管理员权限。

## 使用

需要 Python 3.11+，依赖安装在项目内的 `.venv`。

```sh
.venv/bin/python -m pip install -r requirements.txt
cp config.routes.example.toml config.toml
.venv/bin/python kiri.py --config ./config.toml
```

先将示例域名和 IP 替换为实际目标。私有配置可放在已被 Git 忽略的 `local/`，
通过 `--config ./local/xxx.toml` 指定。

| 示例 | 用途 |
|---|---|
| `config.routes.example.toml` | 一个 SOCKS5 分组，包含精确规则和候选上游 |
| `config.learning.example.toml` | 空 SOCKS5 分组，启用自学习 |
| `config.example.toml` | 独立 TCP 服务及成员分组 |

**TUI 打开时只编辑配置；`F5` 启停 Kiri，`Ctrl+S` 保存文件。**
运行中，配置草稿的有效变更自动同步到转发。

仅检查配置，或直接以普通模式运行：

```sh
.venv/bin/python kiri.py --config ./config.toml --check
.venv/bin/python kiri.py --config ./config.toml --no-tui
```

重定向、管道或 `TERM=dumb` 时自动使用普通模式，直接运行启用入口。
普通模式修改配置后需重启。其他参数见 `--help`。

## 配置

一个端口分组提供一个 SOCKS5 入口，组内服务共享该端口：

```toml
enable = ["demo"]

[groups.demo]
listen_port = 18443
learn = false

[[groups.demo.services]]
enabled = true
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443
fallback_hosts = ["192.0.2.20"]
mode = "tls"
gap_ms = 2
```

客户端代理设置为 `SOCKS5 127.0.0.1:18443`，用户名和密码留空。

- `enable` 放在第一个 TOML 表之前，选择启用的分组或独立服务。
- 子服务无需名称，以精确域名和目标端口标识；`enabled` 单独控制规则启停。
- 追加 `[[groups.demo.services]]` 增加规则；不同端口的同域名可分别配置。
- `mode` 可选 `auto`、`tls`、`http`、`raw`；`gap_ms` 为写入间隔，单位毫秒。
- `desync` 默认 `none`，可选实验性的 `oob`，额外发送 TCP urgent 字节。
- `fallback_hosts` 仅在 TCP 建连失败时依次尝试，不重放已发送的业务数据。

域名与端口精确命中时使用配置上游，不匹配的请求直通。IP 请求保留客户端指定的目标，
仅在 TLS SNI 精确命中规则时分块。域名匹配忽略大小写和结尾的点，不支持通配符。

独立服务使用 `[服务名]`；成员分组在 `[groups]` 中引用独立服务，各成员保留自己的端口。
完整示例见 `config.example.toml`。

## 键盘操作

主界面的常用按键如下，底部提示随当前焦点变化：

| 按键 | 操作 |
|---|---|
| `↑` / `↓` 或 `k` / `j` | 选择分组或服务 |
| `←` / `→` | 折叠 / 展开分组 |
| `Space` | 勾选分组或服务 |
| `Enter` | 展开 / 收起分组，或编辑服务 |
| `g` / `a` | 新增分组 / 服务 |
| `e` / `d` | 编辑 / 删除 |
| `F5` / `F6` | 启停 Kiri / 重试运行配置更新 |
| `Ctrl+S` | 保存配置 |
| `1` / `2` / `3` / `4` | 日志 / 学习 / 连接 / 详情 |
| `?` | 更多操作及说明 |
| `Tab` / `Shift+Tab` | 切换区域或字段 |
| `Esc` | 返回；在“更多”中恢复原面板和焦点 |
| `q` / `Ctrl+C` | 退出 |

顶部 Kiri 开关同样用 `Space` 切换运行状态。

分组及组内服务在主窗口编辑。表单中 `Enter` / `Tab` 前往下一字段，
`Ctrl+S` 完成编辑、保存并返回；`Esc` 取消，有输入修改时先确认是否放弃。
表单选择项使用 `[ ]` / `[x]`，可用方向键或空格切换。

列表中的勾选、删除等操作先更新草稿，保存后写入文件。配置支持撤销 / 重做、差异预览
和历史恢复，可从“更多”进入；外部修改配置后，保存会拒绝覆盖。

## 自学习

使用 `config.learning.example.toml`，将客户端代理指向分组端口，按 `F5` 启动。
`learn = true` 时观察未匹配的 TLS 域名请求，通过正常 TLS / 分块 TLS 对照验证后，
自动添加精确的临时规则，仅用于后续连接。手工规则（包括停用项）优先。

按 `2` 查看学习记录，`Ctrl+L` 切换入口学习开关，`s` 将选中规则纳入草稿，
再按 `Ctrl+S` 持久保存。临时规则会过期，停止 Kiri 后清空。
学习结果不等同于应用业务成功，也不直接判定封禁原因。

## 诊断与日志

保持入口运行，可在 TUI 按 `t` 选择目标后诊断，或使用 CLI：

```sh
.venv/bin/python kiri.py --config ./config.toml --diagnose demo \
  --diagnose-route api.example.test:443 --diagnose-timeout 5 --json
```

诊断比较 TCP、带 / 不带 SNI 的 TLS 及本地入口，主动联网但不修改配置。
CLI 退出码为 `0`（验证成功）、`1`（未验证成功）、`2`（配置或参数错误）。

TUI 默认简洁日志，按 `v` 查看原始事件，`/` 搜索，`Ctrl+E` 导出当前筛选。
持续写入日志可使用：

```sh
.venv/bin/python kiri.py --config ./config.toml --log-file ./logs/kiri.log
```

文件按 5 MiB 轮转，保留 3 个备份；顶层 `verbose = true` 开启详细事件。

## 限制

- 仅支持 TCP，不支持 UDP / QUIC；SOCKS5 不支持 `BIND` 和 `UDP ASSOCIATE`。
- 应用层分块写入不保证实际 TCP 报文边界；TLS 识别限于单 record 的 ClientHello。
- 原始 SNI 和业务内容保持不变；OOB 为实验性功能，受操作系统、服务器和网络设备影响。

## 开发

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  .venv/bin/python -B -m pytest -p pytest_timeout -q --basetemp=.pytest-tmp/tests
```

测试使用内存桩和回环网络。刷新性能基准：`.venv/bin/python -B tools/benchmark_tui.py`。
