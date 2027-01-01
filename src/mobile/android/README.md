# Righty for Android

安装签名 APK 后，打开应用，选择「扫码连接 Mac」。在 Mac 菜单栏点击手机图标，选择「配对手机」，扫描二维码后点「配对并进入」。如果没有开放相机权限，可以手动输入一次性配对码。浏览器与 APK 分别保存设备凭证，首次使用各自配对。在应用菜单中退出会同时撤销当前设备。

应用适用于 Android 8.0 及以上、具有现代 Android System WebView 的设备。安装包内置网页界面，使用原生 Android 相机和 ZXing 在设备上解码，不保存、上传相机画面。应用只接受构建时指定的公网域名和匹配的配对二维码，不支持任意 URL、局域网自签名证书或 HTTP。会话读取、操作和流式事件通过 HTTPS 连接 Mac 上的 Righty 服务。

## 构建与升级

开发环境需要 JDK、Android SDK Platform 35、Build Tools 35.0.0、curl、zip 和 OpenSSL。设置 ANDROID_HOME 并确保 JDK 在 PATH 中。从仓库根目录运行以下命令，将示例域名替换为自己的 Righty 公网域名。

```sh
src/mobile/android/build.sh mobile.example.org
```

脚本校验 ZXing Core 3.5.3 的 SHA-256，运行二维码旋转和域名校验测试，打包并验签，输出到 `dist/Righty-<版本>-android.apk`。可用 `ZXING_JAR` 指向该版本的本地文件。版本号来自根目录 Cargo.toml。

首次构建在 `~/.config/righty-release/android/` 生成专用签名密钥与密码文件。可通过 `RIGHTY_ANDROID_KEYS` 指定已有的安全目录。请将密钥与密码分别安全备份，勿提交到仓库或放入安装包。后续覆盖安装需要使用相同签名及不低于已安装版本的版本号。

## 验收

- 安装后检查自适应图标、启动和配对界面。首次点击扫码时才应申请相机权限。
- 验证手动配对、拒绝无效配对码、退出撤销、系统返回、关闭相机、断网重试和恢复连接。
- 使用目标手机核对相机对焦、中文输入法、键盘避让和系统 WebView 的兼容性。
