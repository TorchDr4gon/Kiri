# Kiri

本地 TCP / SOCKS5 中继，通过分块写入首段 TLS ClientHello 或 HTTP 头调整发送节奏，
支持精确规则、自学习和纯键盘 TUI。固定监听 `127.0.0.1`，无需管理员权限。

## 使用

需要 Python 3.11+，依赖安装在项目内的 `.venv`。

```sh
.venv/bin/python -m pip install -r requirements.txt
cp config.routes.example.toml config.toml
.venv/bin/python kiri.py --config ./config.toml
```

将示例域名和 IP 替换为实际目标。私有配置可放在 Git 忽略的 `local/`，
使用 `--config ./local/xxx.toml` 指定。

UU Remote 使用：`.venv/bin/python kiri.py --config ./config.uu-remote.toml`。

| 示例 | 用途 |
|---|---|
| `config.routes.example.toml` | SOCKS5 代理入口，含精确规则和备用上游 |
| `config.learning.example.toml` | 启用自学习的空代理入口 |
| `config.example.toml` | 独立 TCP 服务及成员分组 |

**TUI 打开时只编辑配置；`F5` 启停 Kiri，`Ctrl+S` 保存文件。**
运行中，草稿的有效变更自动同步到转发；表单按 `Enter` 提交并保存。

检查配置或使用普通模式：

```sh
.venv/bin/python kiri.py --config ./config.toml --check
.venv/bin/python kiri.py --config ./config.toml --no-tui
```

重定向、管道或 `TERM=dumb` 时自动使用普通模式，直接运行启用入口；
修改配置后需重启。其他参数见 `--help`。

## 配置

一个分组就是一个代理入口，对应一个用途和一个 SOCKS5 端口。比如 UU Remote
使用 `18443`，其他用途另建分组和端口；规则与学习结果各自独立：

```toml
enable = ["demo"]

[groups.demo]
listen_port = 18443

[[groups.demo.services]]
match_host = "api.example.test"
target_host = "192.0.2.10"
target_port = 443
mode = "tls"
```

客户端代理设置为 `SOCKS5 127.0.0.1:18443`，用户名和密码留空。

- `enable` 放在第一个 TOML 表之前，选择启用的分组或独立服务。
- 组内规则以精确域名和目标端口标识，无需命名；默认启用，`enabled = false` 停用。
- 追加 `[[groups.demo.services]]` 增加规则；空入口在 `[groups.demo]` 下写 `services = []`。
- `mode` 默认 `auto`，可选 `tls`、`http`、`raw`；`gap_ms` 为写入间隔，默认 2 毫秒。
- `desync` 默认 `none`，可选实验性的 `oob`，额外发送 TCP urgent 字节。
- `fallback_hosts` 仅在 TCP 建连失败时依次尝试，不重放已发送的业务数据。

域名与端口精确命中时使用配置上游，不匹配的请求直通。IP 请求保留客户端指定的目标，
仅在 TLS SNI 精确命中规则时分块。域名匹配忽略大小写和结尾的点，不支持通配符。

独立服务使用 `[服务名]`；成员分组在 `[groups]` 中引用独立服务，各成员保留自己的端口。
完整示例见 `config.example.toml`。

## 键盘操作

主列表常用操作如下；底部提示随焦点变化，面板顶部显示导航键。

| 按键 | 操作 |
|---|---|
| `↑` / `↓` | 选择条目 |
| `←` / `→` | 折叠 / 展开分组 |
| `Space` | 切换所选项的启用状态 |
| `Enter` | 编辑所选项；表单中保存并返回 |
| `a` | 为当前入口添加规则；空列表中新增代理入口 |
| `d` | 删除所选项 |
| `F5` | 启停 Kiri |
| `Ctrl+S` | 保存配置 |
| `1` / `2` / `3` / `4` | 日志 / 学习 / 连接 / 详情 |
| `?` | 操作菜单，用方向键选择、Enter 执行 |
| `Tab` / `Shift+Tab` | 主列表与当前面板互切；表单中切换字段 |
| `Esc` | 回到主列表；表单中取消编辑 |
| `q` / `Ctrl+C` | 退出 |

入口与规则在主窗口编辑，字段说明随焦点显示。选择项使用 `[ ]` / `[x]`，
用方向键或空格切换；取消已修改的表单时需确认。新增其他端口，
从 `?` 菜单选择“新增代理入口”。

勾选、删除等列表操作先更新草稿，`Ctrl+S` 写入文件。
菜单还提供撤销 / 重做、差异预览和历史恢复；外部修改配置后，保存会拒绝覆盖。

## 自学习

使用 `config.learning.example.toml`，将客户端代理指向入口端口，按 `F5` 启动。
`learn = true` 时观察该端口未匹配的 TLS 域名请求，经过正常 TLS / 分块 TLS
对照验证后，生成临时精确规则并自动生效。手工规则（包括停用项）优先。

按 `2` 查看监听地址、接入连接和学习状态，`Ctrl+L` 切换当前入口的自学习。
`Ctrl+S` 将各分组入口已验证、已启用的临时规则保存到对应分组，`p` 预览待保存内容。
修改端口或停用入口会取消对应学习任务；未保存的临时规则会过期，停止 Kiri 后清空。

## 诊断与日志

保持入口运行，可在 TUI 按 `t` 选择目标后诊断，或使用 CLI：

```sh
.venv/bin/python kiri.py --config ./config.toml --diagnose demo \
  --diagnose-route api.example.test:443 --diagnose-timeout 5 --json
```

诊断比较 TCP、带 / 不带 SNI 的 TLS 及本地入口，主动联网但不修改配置。
CLI 退出码为 `0`（验证成功）、`1`（未验证成功）、`2`（配置或参数错误）。

TUI 默认简洁日志，`v` 查看原始事件，`/` 搜索，`f` 切换范围，
`w` 仅看错误，`Ctrl+E` 导出当前筛选。在日志区按 `Space` 暂停 / 继续显示，
`End` 回到最新日志；翻阅历史时保留滚动位置。
连接错误标明已识别的读取或发送方向。持续写入日志：

```sh
.venv/bin/python kiri.py --config ./config.toml --log-file ./logs/kiri.log
```

文件按 5 MiB 轮转，保留 3 个备份；顶层 `verbose = true` 开启普通输出和文件日志的详细事件。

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
