# Righty Mobile 的 Rust 桥接

Mac 构建默认把这个独立的 Rust 可执行文件放进 Swift 菜单栏应用。菜单栏通过标准输入控制配对、暂停、恢复和撤销，通过标准输出逐行接收 JSON 状态。正式运行时只启动一个 `righty-bridge`。启动测试副本时必须使用临时 HOME 和 CODEX_HOME，以免争用套接字或清除正式配对码。

## 数据和权限

- `managed.rs` 和 `auth.rs` 沿用原来的设备记录、文件锁和目录授权。局域网与不同公网域名的凭证分开存储。局域网要求 TLS 和同网段来源。公网主站只监听私有 Unix 套接字，开发预览的回环端口拒绝主站 API。
- `sessions.rs` 和 `rpc.rs` 从共享服务读取已加载会话。选择历史会话不会触发恢复。查看最近记录按 12 轮、80 项和约 64 KiB 分页，单项过大时仍保留完整单项。超过 8 MiB 的本机会话记录优先按消息 ID 向前翻页。早期 App Server 不支持分页接口时可回退到完整读取。
- `actions.rs` 将同一会话的写入串行化。审批绑定连接编号，插话绑定当前轮次。断线时不自动重发未确认的写入。桌面私有服务持有的任务仍需通过原服务操作，桥接不会改写 Codex 数据库或强行接管。
- `media.rs` 按会话、轮次和消息 ID 获取引用，复核授权后读取文件或恢复历史图片。网页预览使用单次票据、独立域名和独立 Cookie。暂停会撤销预览。预览的兼容模式仅用于查看项目网页。

## 构建和验证

在仓库根目录运行以下命令。Mac 发布构建需要 Apple 芯片、Rust stable 和 Xcode 命令行工具。Python 测试需要 uv。真实协议测试使用本地 Codex CLI、临时项目和模拟模型，不读取个人会话。

```sh
cargo build --locked --release
cargo test --locked --manifest-path src/mobile/bridge-rs/Cargo.toml
cargo clippy --locked --manifest-path src/mobile/bridge-rs/Cargo.toml --all-targets -- -D warnings
export RIGHTY_TEST_BRIDGE="$PWD/src/mobile/bridge-rs/target/release/righty-bridge"
HOME="$(mktemp -d)" RIGHTY_NO_AUTOSTART=1 python3 scripts/macos/check_bridge.py "$RIGHTY_TEST_BRIDGE"
uv run --project src/mobile --locked python src/mobile/tests/test_codex_e2e.py
uv run --project src/mobile --locked python src/mobile/tests/test_bridge_binary.py -v
uv run --project src/mobile --locked python src/mobile/tests/test_bridge_binary.py --bench
```

构建独立菜单栏应用及回退版时使用不同输出目录。以下操作只生成测试包。不会安装应用或修改正式路由。

```sh
qa="$(mktemp -d)"
mkdir -p "$qa/rust" "$qa/python"
version="$(sed -n 's/^version = "\(.*\)"/\1/p' Cargo.toml)"
for backend in rust python; do
  RIGHTY_BRIDGE_BACKEND="$backend" bash scripts/macos/bundle.sh "$qa/$backend" "$version"
  ditto -x -k "$qa/$backend/mobile.zip" "$qa/$backend"
done
export RIGHTY_TEST_BRIDGE="$qa/rust/Righty Mobile.app/Contents/MacOS/righty-bridge"
export RIGHTY_TEST_PYTHON="$qa/python/Righty Mobile.app/Contents/MacOS/righty-bridge"
uv run --project src/mobile --locked python src/mobile/tests/test_bridge_binary.py -v
```

有本地 Vite 7 时可设置 `RIGHTY_TEST_VITE` 指向 Vite 可执行文件，再运行上面的二进制测试。该用例启动临时项目，读取 CSS、修改颜色、等待实际热更新事件，再次检查样式内容。未指定 Vite 或 Python 可执行文件时，对应的可选用例会跳过。

## 本机验收记录

在 Apple 芯片 Mac 上用同一份 1,000 轮合成记录测试三个打包版本。一次预热后测量 30 次从发起 SSE 请求到读到首条会话事件的耗时。就绪耗时包含测试服务初始化、启动进程和首次配对码状态回报。RSS 每隔约 15 毫秒抽样，包含打包父进程，不包含模拟服务。结果不反映公网、华为手机或真实模型的响应时间。

| 构建 | 就绪 | 首条事件 P50 | P95 | 观测最高 RSS | 结束时 RSS | 完整历史读取 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 原 Mac 安装版 Python 0.2.24 | 1,236 ms | 29.74 ms | 33.46 ms | 114.3 MiB | 114.3 MiB | 31/31 |
| 启用分页的 Python 回退版 | 1,177 ms | 2.22 ms | 4.39 ms | 45.7 MiB | 45.7 MiB | 0/31 |
| 启用分页的 Rust 版 | 1,053 ms | 1.15 ms | 1.80 ms | 12.6 MiB | 12.6 MiB | 0/31 |

两份 Mac 菜单栏应用 ZIP 分别为 Rust 3,969,510 字节和 Python 12,610,387 字节。均为本地临时签名，仅供验收。

已通过 Codex CLI 0.180.0 隔离服务的并发会话、审批重放与重复提交拒绝、排队、编辑、插话、文件上传和跨端续聊。另验证了 180 项单轮翻页、设备记录双向兼容、撤销后回退、模拟 Tunnel 请求及 Vite 7.3.8 热更新。Android 15 模拟器通过独立测试包和临时信任证书完成配对、重启恢复、打开会话及 Markdown 表格与 HTML 预览。测试证书与本地端点没有进入正式 Android 源码。

## 正式替换前

1. 在独立测试环境使用华为手机验证 Wi-Fi 与蜂窝网络切换、VPN 开关、历史恢复、附件、审批只执行一次和原生网页预览。
2. 在同一应用签名和包名下做一次覆盖升级，确认已有配对保留，已撤销设备仍然拒绝访问。用原安装包验证回退。
3. 确认无进行中的写入，再退出原菜单栏应用并更换构建。保留原有配置、设备目录以及原安装包。出现异常时退出新应用，恢复原安装包，不删除设备目录或 Codex 会话。整个过程不需要改动正式 Cloudflare 路由。

本次开发阶段的测试没有覆盖华为真机或现有 Mac 正式服务。
