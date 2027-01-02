import AppKit
import CoreImage
import SystemConfiguration

// Only consider active Ethernet and Wi-Fi interfaces. Never advertise a VPN.
func network() -> String {
    var head: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&head) == 0, let first = head else { return "" }
    defer { freeifaddrs(first) }
    func ip(_ addr: UnsafeMutablePointer<sockaddr>) -> String {
        var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
        guard getnameinfo(addr, socklen_t(addr.pointee.sa_len), &host,
                          socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 else { return "" }
        return String(cString: host)
    }
    let ipv4 = SCDynamicStoreCopyValue(nil, "State:/Network/Global/IPv4" as CFString) as? [String: Any]
    let primary = ipv4?["PrimaryInterface"] as? String
    var fallback: String?
    for item in sequence(first: first, next: { $0.pointee.ifa_next }) {
        let info = item.pointee
        guard String(cString: info.ifa_name).hasPrefix("en"),
              info.ifa_flags & UInt32(IFF_UP | IFF_RUNNING) == UInt32(IFF_UP | IFF_RUNNING),
              let addr = info.ifa_addr, addr.pointee.sa_family == AF_INET,
              let mask = info.ifa_netmask else { continue }
        let address = ip(addr)
        if address.range(of: #"^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)"#,
                         options: .regularExpression) != nil {
            let network = address + "/" + ip(mask)
            if String(cString: info.ifa_name) == primary { return network }
            if fallback == nil { fallback = network }
        }
    }
    return fallback ?? ""
}

func qrImage(_ text: String) -> NSImage? {
    guard let filter = CIFilter(name: "CIQRCodeGenerator") else { return nil }
    filter.setValue(Data(text.utf8), forKey: "inputMessage")
    filter.setValue("M", forKey: "inputCorrectionLevel")
    guard let qr = filter.outputImage else { return nil }
    let white = CIImage(color: .white).cropped(to: qr.extent.insetBy(dx: -4, dy: -4))
    let output = qr.composited(over: white).transformed(by: CGAffineTransform(scaleX: 12, y: 12))
    guard let cg = CIContext().createCGImage(output, from: output.extent) else { return nil }
    return NSImage(cgImage: cg, size: NSSize(width: 232, height: 232))
}

struct State: Decodable {
    struct Device: Decodable { let id, name: String }
    let paused, ready, connected, network, custom, failed, remote: Bool
    let url, code, result, fingerprint: String
    let devices: [Device]
    struct Document: Decodable { let id, thread, device, path: String }
    let documents: [Document]?
    let allDirectories: Bool?
}

struct StableIndex: Decodable {
    struct Component: Decodable { let version: String }
    let schema: Int
    let mac: Component

    static func macVersion(_ data: Data) throws -> String {
        let index = try JSONDecoder().decode(Self.self, from: data)
        let version = index.mac.version
        guard index.schema == 1,
              version.wholeMatch(of: try Regex(#"(0|[1-9][0-9]{0,3})(\.(0|[1-9][0-9]{0,2})){2}"#)) != nil
        else { throw URLError(.cannotParseResponse) }
        return version
    }

    static func fetch() async throws -> String {
        let url = URL(string: "https://raw.githubusercontent.com/HeyXinbo/Righty/main/version.json")!
        let request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15)
        let (bytes, response) = try await URLSession.shared.bytes(for: request)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200,
              http.url == url else { throw URLError(.badServerResponse) }
        var body = Data()
        for try await byte in bytes {
            guard body.count < 16384 else { throw URLError(.dataLengthExceedsMaximum) }
            body.append(byte)
        }
        return try macVersion(body)
    }
}

final class Righty: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let panel = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 416, height: 570),
                         styleMask: [.titled, .closable], backing: .buffered, defer: false)
    let picture = NSImageView()
    let title = NSTextField(labelWithString: "配对手机")
    let detail = NSTextField(labelWithString: "")
    let code = NSTextField(labelWithString: "")
    let address = NSTextField(labelWithString: "")
    let foot = NSTextField(wrappingLabelWithString: "")
    let refresh = NSButton(title: "刷新二维码", target: nil, action: nil)
    let input = Pipe()
    let child = Process()
    var state: State?
    var lastNetwork: String?
    var ending = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        let menu = NSMenu()
        menu.delegate = self
        item.menu = menu
        if let url = Bundle.main.url(forResource: "MenuTemplate", withExtension: "png"),
           let mark = NSImage(contentsOf: url) {
            mark.size = NSSize(width: 18, height: 18)
            mark.isTemplate = true
            mark.accessibilityDescription = "Righty Mobile"
            item.button?.image = mark
        } else {
            item.button?.title = "R"
        }
        item.button?.toolTip = "Righty Mobile"
        layout()
        let output = Pipe()
        child.executableURL = Bundle.main.executableURL!.deletingLastPathComponent().appendingPathComponent("righty-bridge")
        child.standardInput = input
        child.standardOutput = output
        child.terminationHandler = { _ in DispatchQueue.main.async {
            if !self.ending { exit(1) }
        } }
        do { try child.run() } catch {
            let alert = NSAlert(error: error)
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
        DispatchQueue.global().async {
            var pending = Data()
            while true {
                let bytes = output.fileHandleForReading.availableData
                if bytes.isEmpty { break }
                pending.append(bytes)
                while let end = pending.firstIndex(of: 10) {
                    if let update = try? JSONDecoder().decode(State.self, from: pending[..<end]) {
                        DispatchQueue.main.async { self.render(update) }
                    }
                    pending.removeSubrange(...end)
                }
            }
        }
        checkNetwork()
        Timer.scheduledTimer(withTimeInterval: 4, repeats: true) { _ in self.checkNetwork() }
        let home = ProcessInfo.processInfo.environment["HOME"] ?? NSHomeDirectory()
        let marker = URL(fileURLWithPath: home).appendingPathComponent(".local/state/righty-mobile/managed/introduced")
        if !FileManager.default.fileExists(atPath: marker.path) {
            pair()
            try? FileManager.default.createDirectory(at: marker.deletingLastPathComponent(),
                                                     withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            try? Data().write(to: marker)
        }
    }

    func layout() {
        panel.title = "Righty Mobile"
        panel.delegate = self
        panel.isReleasedWhenClosed = false
        panel.center()
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        let view = panel.contentView!
        view.addSubview(stack)
        stack.centerXAnchor.constraint(equalTo: view.centerXAnchor).isActive = true
        stack.centerYAnchor.constraint(equalTo: view.centerYAnchor).isActive = true
        title.font = .systemFont(ofSize: 24, weight: .semibold)
        code.font = .monospacedSystemFont(ofSize: 19, weight: .medium)
        foot.font = .systemFont(ofSize: 11)
        detail.textColor = .secondaryLabelColor
        foot.textColor = .secondaryLabelColor
        foot.alignment = .center
        foot.widthAnchor.constraint(equalToConstant: 364).isActive = true
        code.isSelectable = true
        address.isSelectable = true
        foot.isSelectable = true
        picture.widthAnchor.constraint(equalToConstant: 232).isActive = true
        picture.heightAnchor.constraint(equalToConstant: 232).isActive = true
        refresh.target = self
        refresh.action = #selector(pair)
        let done = NSButton(title: "完成", target: self, action: #selector(close))
        done.keyEquivalent = "\r"
        let actions = NSStackView(views: [refresh, done])
        for v in [title, detail, picture, code, address, foot, actions] as [NSView] {
            stack.addArrangedSubview(v)
        }
        stack.setCustomSpacing(20, after: foot)
    }

    func render(_ s: State) {
        state = s
        title.stringValue = "配对手机"
        detail.stringValue = s.remote ? "用手机浏览器扫码，外出也能访问这台 Mac" : "手机连接同一局域网，扫码后点「配对并进入」"
        address.stringValue = s.url
        code.stringValue = s.code
        refresh.isEnabled = !s.paused
        picture.image = s.code.isEmpty ? nil : qrImage(s.url + "#pair=" + s.code)
        picture.isHidden = s.code.isEmpty
        let scope = s.custom ? "授权清单内的会话" : "Codex 已信任项目的会话"
        foot.stringValue = "配对后手机可查看和操作\(scope)。"
        if s.paused {
            title.stringValue = "手机访问已暂停"
            detail.stringValue = "请在菜单栏中恢复手机访问。"
        } else if s.result == "paired" {
            title.stringValue = "手机已配对"
            detail.stringValue = s.remote ? "收藏手机上的网址，下次可以直接打开。" : "可在菜单栏中的 R 图标下移除设备。"
        } else if s.result == "expired" {
            title.stringValue = "配对码已过期"
            detail.stringValue = "请刷新二维码后重新扫描。"
        } else if !s.network {
            detail.stringValue = "等待 Mac 接入局域网…"
        } else if s.failed {
            detail.stringValue = s.remote ? "无法启动公网入口，请检查本机隧道设置。" : "本地连接失败，正在重试。请检查网络和可用端口。"
        } else if !s.ready {
            detail.stringValue = "正在准备本地连接，请稍候…"
        } else {
            let status = s.connected ? "Codex 已连接" : "等待 Codex 共享服务连接"
            if s.remote {
                foot.stringValue += "\n一次有效，5 分钟后失效  ·  \(status)\n通过 Cloudflare Tunnel 连接，请勿分享二维码。"
                return
            }
            let hash = s.fingerprint.replacingOccurrences(of: ":", with: "")
            foot.stringValue += "\n一次有效，5 分钟后失效  ·  \(status)\n如遇证书提醒，请先核对 SHA-256 指纹\n\(hash.prefix(32))\n\(hash.suffix(32))"
        }
    }

    func checkNetwork() {
        let value = network()
        if value != lastNetwork {
            lastNetwork = value
            send("network " + value)
        }
    }
    func send(_ text: String) {
        if child.isRunning { try? input.fileHandleForWriting.write(contentsOf: Data((text + "\n").utf8)) }
    }

    @objc func pair() {
        checkNetwork()
        send("pair")
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }
    @objc func close() { panel.close() }
    func windowWillClose(_ notification: Notification) { send("close") }
    @objc func toggle() {
        if state?.paused == true {
            send("resume")
            if state?.devices.isEmpty == true { pair() }
        } else {
            close()
            send("pause")
        }
    }
    @objc func remove(_ sender: NSMenuItem) {
        if let id = sender.representedObject as? String { send("revoke " + id) }
    }
    @objc func reviewDocument(_ sender: NSMenuItem) {
        guard let id = sender.representedObject as? String,
              let request = state?.documents?.first(where: { $0.id == id }) else { return }
        let alert = NSAlert()
        alert.messageText = "允许这台手机预览项目外的文件？"
        let device = request.device.components(separatedBy: .controlCharacters).joined()
        alert.informativeText = "设备 \(device.prefix(60))\n会话 \(request.thread)\n\n\(request.path)\n\n只允许这台设备在此会话中读取该文件，有效期 30 分钟。允许后请在手机上重试。"
        alert.addButton(withTitle: "取消")
        alert.addButton(withTitle: "允许预览")
        NSApp.activate(ignoringOtherApps: true)
        send((alert.runModal() == .alertSecondButtonReturn ? "allow-document " : "deny-document ") + id)
    }
    var checkingVersion = false
    @objc func checkForUpdates() {
        guard !checkingVersion,
              let current = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String
        else { return }
        checkingVersion = true
        Task { @MainActor in
            defer { checkingVersion = false }
            let alert = NSAlert()
            var download: URL?
            do {
                let latest = try await StableIndex.fetch()
                if current.compare(latest, options: .numeric) == .orderedAscending {
                    alert.messageText = "发现 Mac 新版本 \(latest)"
                    alert.informativeText = "当前版本为 \(current)。下载后，打开安装包完成更新。"
                    alert.addButton(withTitle: "下载新版")
                    alert.addButton(withTitle: "稍后")
                    download = URL(string: "https://github.com/HeyXinbo/Righty/releases/download/v\(latest)/Righty-\(latest)-macos-aarch64.dmg")
                } else {
                    alert.messageText = "Mac 端已是最新版本"
                    alert.informativeText = "Righty Mobile \(current)"
                }
            } catch {
                alert.messageText = "暂时无法检查更新"
                alert.informativeText = "请检查到 GitHub 的网络连接，稍后重试。"
            }
            NSApp.activate(ignoringOtherApps: true)
            if alert.runModal() == .alertFirstButtonReturn, let url = download {
                NSWorkspace.shared.open(url)
            }
        }
    }
    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        func add(_ label: String, _ action: Selector?) -> NSMenuItem {
            let entry = menu.addItem(withTitle: label, action: action, keyEquivalent: "")
            entry.target = self
            return entry
        }
        let paused = state?.paused == true
        let status = paused ? "已暂停" : state?.connected == true ? "Codex 已连接" :
            state?.network != true ? "等待局域网" : state?.ready == true ? "等待 Codex" : "待配对"
        _ = add("Righty Mobile  ·  " + status, nil)
        if state?.remote == true && state?.ready == true { _ = add("公网  ·  " + (state?.url ?? ""), nil) }
        menu.addItem(.separator())
        if !paused { _ = add("配对手机…", #selector(pair)) }
        _ = add(paused ? "恢复手机访问" : "暂停手机访问", #selector(toggle))
        _ = add(checkingVersion ? "正在检查更新…" : "检查更新…", checkingVersion ? nil : #selector(checkForUpdates))
        if state?.allDirectories == true { _ = add("文件预览  ·  所有目录（只读）", nil) }
        if !paused, let docs = state?.documents, !docs.isEmpty {
            menu.addItem(.separator())
            _ = add("待确认的文件预览", nil)
            for doc in docs {
                let filename = URL(fileURLWithPath: doc.path).lastPathComponent
                add("允许预览…  \(filename.prefix(36))", #selector(reviewDocument(_:))).representedObject = doc.id
            }
        }
        if let devices = state?.devices, !devices.isEmpty {
            menu.addItem(.separator())
            _ = add("已配对设备", nil)
            for d in devices {
                let name = d.name.components(separatedBy: .controlCharacters).joined()
                add("移除 \(name.prefix(22))  ·  \(d.id.prefix(4))", #selector(remove(_:))).representedObject = d.id
            }
        }
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        pair()
        return true
    }
    func applicationWillTerminate(_ notification: Notification) {
        ending = true
        try? input.fileHandleForWriting.close()
    }
}

signal(SIGPIPE, SIG_IGN)
let app = NSApplication.shared
let delegate = Righty()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
