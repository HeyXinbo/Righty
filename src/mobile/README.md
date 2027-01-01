# Righty Mobile

手机浏览器通过 HTTPS 访问 Mac 上的 Righty 桥接。桥接只通过 Unix WebSocket 连接本机 Codex 共享服务。机器人、模型账户和项目都留在 Mac 上。原有 Rust 插件位于 [src/plugin](../plugin/)，手机网页和桥接可以单独安装和启动。

[查看移动端截图和快速入门](../../README.zh-CN.md#righty-mobile) · [English quick start](../../README.md#righty-mobile) · [下载最新安装包](https://github.com/HeyXinbo/Righty/releases/latest)

## Android 安装包

从 [GitHub Releases](https://github.com/HeyXinbo/Righty/releases/latest) 下载并安装 [Righty Android](android/README.md) 后，点击「扫码连接 Mac」，扫描 Mac 菜单栏中生成的公网配对码。也可手动输入配对码。应用与浏览器独立配对。

Android 版从 0.2.5 起默认连接 `https://righty.redig.ai`。自建服务可扫码确认切换，也可以点击配对页底部的域名手动修改。自行构建时可在 [default-host.txt](android/default-host.txt) 中指定默认域名。此设置只影响 APK，手机浏览器直接打开自己 Mac 生成的链接。

## Mac 安装版首次连接

1. 在已登录 Codex 的 Mac 上打开 Righty 0.2.3 或更新版本的 DMG，双击 **Install Righty.pkg**。安装版包含运行环境，要求 macOS 13 或以上及支持共享服务的 Codex CLI。
2. 已配置公网域名时，手机可直接用蜂窝网络或 Wi-Fi。局域网模式下，两台设备接入同一可信局域网。手机扫码，使用系统浏览器打开，点击「配对并进入」。配对码只用一次，5 分钟内有效。若浏览器提示自签名证书，先核对 Mac 显示的 SHA-256 指纹。无法核验时请停止配对。
3. 下次直接打开浏览器收藏的地址。Mac 需保持唤醒。换网后可点击菜单栏中的 R 图标，选择「配对手机」获取新地址。局域网地址变化可能需要重新配对。点击「暂停手机访问」可立即停止监听，恢复前重启也会保留暂停状态。移除设备会使其凭证失效。

安装版把应用放在 `~/Applications/Righty Mobile.app`，通过当前用户的 LaunchAgent 在登录时启动。首次显示二维码，之后从菜单栏打开。局域网模式下，打开配对窗口或存在已配对设备时，桥接会选择以太网或无线网卡上的私有 IPv4 地址，使用 8765 至 8774 中可用的端口。仅允许同一 IPv4 子网访问。没有公网域名、端口转发或翻墙 VPN 的要求。访客网络、隔离的 Wi-Fi 和阻止本地连接的 VPN 可能导致无法访问。外出使用请按下文配置固定域名。

设备凭证与手动版分开保存在 `~/.local/state/righty-mobile/managed/`。默认使用 Codex 已信任的项目目录，按绝对路径精确匹配。若已有 `~/.local/state/righty-mobile/allowlist.json`，仅使用其中明确授权的范围，空清单拒绝所有会话。配对手机拥有相同的会话访问权限，操作可能触发 Mac 端工具调用。卸载 Righty 会移除登录项、配对与安装版凭证。

如共享套接字不存在，安装版会尝试启动 Codex 共享服务。桌面私有会话仍受下文的实时控制限制。

## 使用 Cloudflare Tunnel 在外访问

从 0.2.4 起，已配置固定域名的 Mac 会直接展示公网二维码。手机首次扫码后收藏网址，无需安装 VPN。Mac 需要保持唤醒、登录且联网。切换手机网络后，网页会重新连接。会话凭证有效期为 30 天，撤销或到期后需要重新配对。

以下是部署者一次性完成的步骤，手机用户只需扫码。

1. 在这台 Mac 的 Cloudflare Tunnel 下添加一条独立的 Published application 路由，使用独占域名（例如 `mobile.example.org`）。服务地址填 `unix:/Users/<用户名>/.local/state/righty-mobile/managed/remote.sock`，使用实际绝对路径。连接器需以当前用户或系统服务身份运行并保留原始 Host。保留域名的 HTTPS 设置，不要添加缓存 API 的规则。
2. 在 Mac 的 `~/.config/righty/mobile.json` 写入 `{"hostname":"mobile.example.org"}`，替换为实际域名。安装或重新启动 Righty Mobile 后自动使用该路由。未配置的 Mac 默认使用局域网。两种模式、不同公网域名的设备凭证分别存储。
3. 核对配对窗口与浏览器中的域名一致，并在手机上完成配对。公网地址应使用浏览器信任的 HTTPS 证书，出现证书警告应停止操作。掉线时检查 Mac 菜单栏状态、连接器和路由。暂停会关闭套接字，此时 Cloudflare 可能显示 502。卸载时另行删除不再使用的云端路由与 DNS。

Cloudflare 在边缘终止 HTTPS，因此可以处理请求、会话内容和凭证。仅在信任该域名管理员和 Cloudflare 的情况下使用。公网模式没有 TCP 监听端口。Righty 为连接器创建权限为 0600 的独立套接字，退出或暂停时清理。不要将 Codex App Server 的原始套接字填入 Tunnel。未配对时仅开放网页、简化的健康状态和配对入口。已配对设备共用上述项目授权范围，公网写请求还会校验来源。

## 手动启动独立桥接（开发与调试）

Mac 需要已登录的 Codex CLI、uv 和 OpenSSL。Python 要求 3.11 或以上，可以由 uv 管理。手机和 Mac 需要在同一个受信任的私人网络上。

在 Righty 仓库根目录运行只读检查。

```sh
uv run --project src/mobile righty-mobile status
```

- 如果 `codexConnected` 为 `false`，先检查本机 Codex 共享服务。默认套接字是 `~/.codex/app-server-control/app-server-control.sock`。可用 `--codex-socket` 指向其他本机共享服务。
- `loadedThreads` 为 0 表示该服务暂时没有实时会话。Mac 上已有的 Desktop 私有会话仍可能在运行。
- `enabledRightyBots` 是已发现的机器人，实际工具是否可用取决于所选会话。

以下命令只在本次运行中额外开放当前项目目录，选择一个检测到的私有 IPv4 地址，并在终端显示一次性配对码。

```sh
uv run --project src/mobile righty-mobile serve --lan --allow-cwd "$PWD" --print-pair-code
```

1. 核对终端显示的 IP 和授权目录。若 Mac 有多块网卡或 VPN，地址选错时，用 `--host 192.168.1.20` 代替 `--lan`，把示例地址换成 Mac 自己的局域网地址。不带这两个参数时只监听本机 `127.0.0.1`。
2. 在手机浏览器打开终端显示的 HTTPS 地址。首次启动会生成自签名服务器证书。核对手机证书的 SHA-256 指纹与 Mac 终端输出一致后再输入配对码。若手机无法核验或信任该证书，使用已受信任的证书及匹配的域名，通过 `--tls-cert` 和 `--tls-key` 指定 PEM 文件。不要关闭浏览器证书检查。IP 地址更换时，可加 `--regenerate-tls` 重新生成并核对指纹。
3. 输入 5 分钟内有效的一次性配对码，设备名称可选。支持的浏览器可将网页添加到主屏幕。Mac 需保持唤醒和服务运行。按 Ctrl+C 停止桥接。
4. 只想授权一个会话时，将 `--allow-cwd "$PWD"` 换成 `--allow-thread 会话ID`。所有已配对设备共用当前白名单。可控会话能够执行 Mac 端允许的操作，包括工具调用。白名单限制访问的会话，不限制模型的文件权限。避免使用公网端口映射。

## 在手机上使用

点会话列表左上角的 Righty 图标，打开「语言与外观」。可选简体中文或 English，以及浅色、深色、跟随系统。配对前也可以切换。

会话按项目分组。项目按组内最近一次会话更新时间倒序排列，组内会话也按更新时间倒序排列。新建会话时，没有会话记录的项目排在最后。点项目名称可以折叠或展开，搜索框可查项目名、会话标题和摘要。分组优先使用 Codex 项目 ID 和本机 Desktop 的项目归属信息，缺失时按工作目录匹配。同名但路径不同的文件夹会分开显示。

首页每 5 秒检查一次任务状态。绿色圆点和「进行中」表示正在执行。项目折叠时显示运行中的会话数量，待审批或待回复的会话单独标记。桌面独占会话依据最近的执行记录判断，超过一分钟没有新记录时显示「等待更新」。

点右上角的写字图标选项目，或点项目旁边的「＋」。可以先选择模型、输入 `@` 引用机器人。发送第一条消息后，Mac 才会在选定目录创建新的共享会话。退出草稿不会新建空会话。新会话使用 Mac 上的 Codex 权限配置，只能在明确授权且存在的目录中创建。单独授权一条会话不会开放整个目录。

点发送后，文字和附件会立即移到会话中，可以继续输入下一条。同一会话按点击顺序提交，不同会话可并行发送。如果前一条发送失败或未收到回执，同一会话中已等候发送的后续消息会暂停。可从消息下方恢复草稿，核对后再发。显示「发送未确认」时请先核对记录，避免重复发送。待发送消息和草稿只保存在当前页面，关闭页面前请等待发送完成。

| 会话状态 | 可以做什么 |
| --- | --- |
| 实时、空闲 | 点发送箭头直接开始新的回复。 |
| 实时、进行中 | 点发送箭头自动排队。队列中的消息可「撤回」「编辑」或「插话」。编辑只修改正文，保留位置和附件。插话将等待中的消息提交给当前轮，轮次变化时需要重新确认。清空输入框后显示停止按钮。 |
| 待审批 | 核对命令、目录和授权范围，选择服务提供的选项。跨端处理后按钮失效。重连时等待服务重放，旧审批不会自动提交。 |
| 之前的会话 | 发送时尝试恢复原会话，空闲就开始回复。若该会话仍由桌面独占或正在回复，消息会排队，Mac 取走前可撤回。桌面空闲但仍占用会话时，队列可能需要等到下次打开才会执行。 |

- 运行时输入框上方显示进度和耗时。共享会话会显示正在执行的命令和最新输出，展开步骤可看最近 1200 个字符。有些命令结束前没有输出。桌面独占时只读观察本机已授权的会话记录，显示最近活动，超过一分钟没有新记录会提示等待更新。桌面端的提问回复按问题和回答分开显示。
- Android 切换网络后自动重新连接。已发出的写入请求不会因切换网络自动重发。
- Ask User 提问可直接点选选项，或按问题要求自行填写，核对后点「发送回答」。选择本身不会提交。异步提问的回复会关联原问题，桌面独占时先排队，桌面取走前可编辑或撤回。已回答的问题不再显示可选按钮。共享会话中等待用户输入的请求可在输入框上方直接处理。
- 插话只适用于同一共享服务中正在回复的会话。桌面独占的会话无法从另一服务插话。若提交后断线，请先核对会话内容，避免重复发送。桌面应用可能拒绝共享服务的浏览器请求，出现桌面工具连接中断时请在桌面版核对结果。
- 输入 `@` 选择已启用的 Righty Bot。点选会生成结构化 mention 和插件链接，只用于新一轮或排队。引用、工具调用和机器人完成分别显示。若只收到宿主执行请求，仍需等待真实结果。
- 点输入框左下角的模型名，选择 Mac 提供的模型、推理强度和速度。「应用」会更新当前会话后续回复的设置，标准速度不显示闪电，快速模式显示 ⚡，极速模式显示「极速」。加速可能增加用量。打开之前的会话时也能先选模型，发送时才恢复会话并应用选择。若当前由桌面占用或回复仍在进行，排队消息使用会话原有设置。
- 不同会话独立发送。切到另一条会话时，原会话的草稿和附件会保留在当前页面。
- 点输入框内的「＋」选择「拍照」「相册」或「文件」，也可以粘贴图片。Android 拍照时会请求相机权限，浏览器由系统处理拍摄请求。照片可以预览，点发送才上传。每次最多 6 个，单个最多 20 MB，合计最多 40 MB。PNG、JPEG、GIF 和 WebP 可作为图片输入，文档以 Mac 上的文件路径提供给 Codex，读取权限取决于当前沙箱。上传目录上限 1 GB，后续上传时清理超过 7 天的文件，重要文件请另存。
- 长按会话正文可选择文字并通过系统菜单复制。代码块顶部保留整段复制按钮。支持链接、图片放大、横向滚动表格与任务列表。外部 HTTPS 图片由手机直接加载。私有图片通过已配对的桥接读取，只能请求授权会话消息中的图片。展开工作步骤可查看工具当时看到的图片。Mac 桥接优先读取该会话存档中匹配的图像，避免同名临时文件被覆盖后显示错误内容。存档中没有可用图像时，只尝试读取授权范围内的原文件。
- 长对话先加载最近的消息。向上翻到顶部附近时自动加载更早的消息，并保持当前阅读位置。加载失败时可点顶部提示重试。建议同时更新 Mac 桥接和 APK。
- 点开工作步骤查看命令、工具输出摘要或事件中已有的文件变更。长对话上滑后可用下箭头回到底部。未发送的草稿按会话保存在当前页面内存，刷新或关闭后清除。
- 新会话的首条消息会先在手机上预览。发送回执延迟时，手机会向 Mac 查询状态，确认后自动打开会话。若仍未确认，点「核对」只会查询，不会重发。确认列表里没有这条消息后，点「确认未发送，恢复编辑」可继续修改和发送。已创建但首轮未确认时，会打开原会话供核对。桥接只在内存里保留最近 128 条新会话回执，重启后需返回项目列表查看。断线后只恢复读取。发送结果不明确时先核对对话和队列，避免重复执行。
- 项目列表从 Codex 索引每次读取最多 1,000 条记录，更多记录可点「加载更早会话」。旧版服务不支持多目录查询时会分页读取最近会话。额外授权的会话 ID 会单独查询。目录按解析后的绝对路径精确匹配。

### 与 Codex Desktop 共用会话

实时操作需要两端连接持有该会话的同一 App Server。桥接先检查 `thread/loaded/list`，查看历史时不会唤醒会话。向历史会话发送消息时才会尝试调用 `thread/resume`。Desktop 本机窗口独占的私有 stdio 会话只能查看快照或排队，桥接不会抢写锁、修改数据库或接管桌面进程。

保留 Desktop 的本机项目。若已配置本机 SSH，可在 Desktop 另设一个指向同一用户和 `127.0.0.1` 的 SSH 连接，以独立测试目录新建会话。确认该连接通过 `codex app-server proxy` 指向相同的共享服务，并以手机显示「实时」为准。SSH 桌面工具转发和原生能力仍需单独验证。参见 [Codex 远程连接](https://learn.chatgpt.com/docs/remote-connections) 和 [App Server 协议](https://learn.chatgpt.com/docs/app-server)。

## 管理手动版权限

状态文件默认在 `~/.local/state/righty-mobile`，可以为各子命令指定相同的 `--state-dir`。以下命令里的 ID 和目录请替换为实际值。

```sh
uv run --project src/mobile righty-mobile pair create
uv run --project src/mobile righty-mobile devices list
uv run --project src/mobile righty-mobile devices revoke 设备ID
uv run --project src/mobile righty-mobile devices revoke-all

uv run --project src/mobile righty-mobile allow list
uv run --project src/mobile righty-mobile allow add-thread 会话ID
uv run --project src/mobile righty-mobile allow remove-thread 会话ID
uv run --project src/mobile righty-mobile allow add-cwd /项目绝对路径
uv run --project src/mobile righty-mobile allow remove-cwd /项目绝对路径
```

`allow` 管理持久规则。启动参数与持久规则合并，移除启动参数的授权需停止或重启桥接。白名单为空时不显示会话。设备撤销后会中断该设备的流，已在 Mac 上启动的任务继续运行。服务不公开通用 JSON-RPC 端点。配对码和设备令牌只存哈希。HTTPS 会话使用 Secure、HttpOnly、SameSite=Strict Cookie，写请求有 CSRF 校验。访问日志不记录消息正文或查询参数。

## 验收

从仓库根目录执行。端到端测试需要 `codex` 在 PATH 中，缺少时会跳过对应测试。测试使用临时目录、临时套接字、真实 Codex App Server 和本地模拟模型。

```sh
node --check src/mobile/righty_mobile/web/app.js
uv run --project src/mobile --locked python -m unittest discover -s src/mobile/tests -v
uv build --wheel src/mobile
cargo fmt --check && cargo test --locked && cargo build --release --locked
```

尚需在鸿蒙 4.x 真机上检查证书信任、软键盘、锁屏和切换网络后的恢复，并联合验收 Desktop SSH 图形界面、原生桌面工具和手机发起的真实 Grok、Antigravity 委派。
