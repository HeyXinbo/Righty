# Righty for Android

安装签名 APK 后，打开应用，选择「扫码连接 Mac」。在 Mac 菜单栏点击 R 图标，选择「配对手机」，扫描二维码后点「配对并进入」。如果没有开放相机权限，可以手动输入一次性配对码。浏览器与 APK 分别保存设备凭证，首次使用各自配对。在应用菜单中退出会同时撤销当前设备。

应用适用于 Android 8.0 及以上、具有现代 Android System WebView 的设备。安装包内置网页界面。扫码配对时使用原生 Android 相机和 ZXing 在设备上解码，不保存、上传扫码画面。

点会话中的「＋」可选择拍照、相册或文件。拍照调用系统相机，照片暂存在应用私有缓存中，取消拍摄会清理临时文件。确认后可预览或移除，点发送才上传至配对的 Mac。

## 切换服务器

默认连接 `https://righty.redig.ai`。使用自己的 Mac 时，先按 [Mac 公网访问说明](../README.md) 配好专用域名和隧道。手机端有两种方式切换。

- 扫描自己 Mac 上的公网配对二维码。二维码中的域名与当前地址不同时，核对完整地址后点「切换并继续」，再确认配对。
- 点配对页底部的域名、会话菜单中的「服务器地址」或连接失败页的「更改服务器」。输入 `mobile.example.org` 或 `https://mobile.example.org`，点「保存」。要改回安装包的默认地址，点「恢复默认」后保存。

应用会记住选定的域名。只支持使用受信任证书的 HTTPS 域名和默认端口 443，请勿填写路径、配对码或 Codex App Server 地址。切换会清空未发送的草稿，各域名的配对凭证独立保存。如需撤销旧设备授权，切换前先点「退出并撤销此设备」，或在原 Mac 上撤销。

## 应用内更新

打开应用或回到前台时会自动检查 GitHub 上的正式版，成功检查后 6 小时内不会重复查询。早于 0.2.7 的版本需要先手动覆盖安装一次。在配对页、连接失败页，或点会话列表左上角 Righty 图标打开「设备与会话」，都可以手动检查更新。关掉顶部提示后，相同版本会暂缓提醒 24 小时。

点「立即更新」后，Righty 下载 APK、校验并打开系统安装界面。首次使用时，系统可能要求允许 Righty 安装应用。允许后返回，确认系统的更新提示即可。若无法连接 GitHub，可以继续使用现有版本，稍后重试。浏览器使用 Mac 提供的网页，无需安装 APK。

从 0.2.12 起，客户端读取仓库主分支根目录的 [version.json](../../../version.json)，使用 mobile 中的版本号、APK 大小和 SHA-256。检查更新无需调用 GitHub Releases API。点击更新后，从 [GitHub Releases](https://github.com/HeyXinbo/Righty/releases) 下载对应版本，校验文件大小、摘要、包名、版本号和签名证书。这两个网络请求独立于配对地址，需要能访问 raw.githubusercontent.com、github.com 及其下载域名。自建分支可在构建时设置 `RIGHTY_RELEASE_REPO=owner/repo`，使用自己的公开仓库和固定签名密钥。发布流程见 [RELEASING.md](../../../RELEASING.md)。

## 构建与升级

开发环境需要 JDK、Android SDK Platform 35、Build Tools 35.0.0、curl、zip 和 OpenSSL。设置 ANDROID_HOME 并确保 JDK 在 PATH 中。在仓库根目录运行 `src/mobile/android/build.sh` 即可使用 [default-host.txt](default-host.txt) 中的默认地址。自行分发时可修改该文件，或使用环境变量 `RIGHTY_MOBILE_HOST` 覆盖它。命令行参数优先级最高，例如以下命令会将默认地址设为 `mobile.example.org`。

```sh
src/mobile/android/build.sh mobile.example.org
```

脚本校验 ZXing Core 3.5.3 的 SHA-256，运行二维码旋转和域名校验测试，打包并验签，输出到 `dist/Righty-<版本>-android.apk`。可用 `ZXING_JAR` 指向该版本的本地文件。版本号来自根目录 Cargo.toml。

首次构建在 `~/.config/righty-release/android/` 生成专用签名密钥与密码文件。可通过 `RIGHTY_ANDROID_KEYS` 指定已有的安全目录。请将密钥与密码分别安全备份，勿提交到仓库或放入安装包。后续覆盖安装需要使用相同签名及不低于已安装版本的版本号。

## 验收

- 安装后检查自适应图标、启动和配对界面。首次点击扫码时才应申请相机权限。
- 验证跨域扫码需要确认、拒绝 HTTP、重启后记住自定义域名、连接失败时可恢复默认地址。
- 验证新版提示、稍后提醒、手动检查、错误签名和摘要拦截、系统授权与覆盖升级，升级后复查配对状态及服务器设置。
- 验证手动配对、拒绝无效配对码、退出撤销、系统返回、关闭相机、断网重试和恢复连接。
- 使用目标手机核对相机对焦、中文输入法、键盘避让和系统 WebView 的兼容性。
