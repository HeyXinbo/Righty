package ai.righty.mobile;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.text.InputType;
import android.widget.EditText;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Color;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.Uri;
import android.os.Build;
import android.provider.MediaStore;
import android.os.Bundle;
import android.view.WindowManager;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.content.ClipData;
import java.util.ArrayList;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.Toast;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.util.Collections;
import java.util.HashMap;
import java.util.Map;
import org.json.JSONObject;

public final class MainActivity extends Activity {
    private static final int CAMERA = 20, SCAN = 21, PICK = 22, PHOTO_PERMISSION = 23, PHOTO = 24;
    private static final int GRANTS = Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION;
    private Uri photo;
    private final ArrayList<Uri> captures = new ArrayList<>();
    private ValueCallback<Uri[]> pendingFiles;
    private WebView web;
    private Updates updates;
    private ImageSave imageSave;
    private SharedPreferences settings;
    private String host;
    private FrameLayout root;
    private int background;
    private int safeTop;

    // A VPN handover may leave WebView "online" with a dead EventSource.
    private ConnectivityManager connectivity;
    private final Runnable reconnect = () -> {
        if (!isDestroyed() && web != null) {
            web.evaluateJavascript("window.dispatchEvent(new Event('righty-network-changed'))", null);
        }
    };
    private final ConnectivityManager.NetworkCallback network = new ConnectivityManager.NetworkCallback() {
        private boolean initial = true;
        @Override public void onLost(Network net) { initial = false; }
        @Override public void onAvailable(Network net) {
            if (initial) { initial = false; return; }
            runOnUiThread(() -> {
                if (isDestroyed()) return;
                root.removeCallbacks(reconnect);
                root.postDelayed(reconnect, 800);
            });
        }
    };

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        settings = getSharedPreferences("server", MODE_PRIVATE);
        root = new FrameLayout(this);
        if (Build.VERSION.SDK_INT >= 30) getWindow().setDecorFitsSystemWindows(false);
        if (Build.VERSION.SDK_INT >= 28) {
            WindowManager.LayoutParams params = getWindow().getAttributes();
            params.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
            getWindow().setAttributes(params);
        }
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            int top = insets.getSystemWindowInsetTop();
            int left = insets.getSystemWindowInsetLeft(), right = insets.getSystemWindowInsetRight();
            if (Build.VERSION.SDK_INT >= 28 && insets.getDisplayCutout() != null) {
                top = Math.max(top, insets.getDisplayCutout().getSafeInsetTop());
                left = Math.max(left, insets.getDisplayCutout().getSafeInsetLeft());
                right = Math.max(right, insets.getDisplayCutout().getSafeInsetRight());
            }
            // Let the web header paint behind the clock. Only inset its controls.
            v.setPadding(left, 0, right, insets.getSystemWindowInsetBottom());
            safeTop = (int) Math.ceil(top / getResources().getDisplayMetrics().density);
            applyInsets();
            return insets.consumeSystemWindowInsets();
        });
        setContentView(root);
        applyAppearance();
        updates = new Updates(this);
        imageSave = new ImageSave(this);
        String savedHost = Server.hostname(settings.getString("hostname", null));
        showServer(savedHost == null ? Endpoint.HOST : savedHost, null);
        try {
            connectivity = getSystemService(ConnectivityManager.class);
            connectivity.registerDefaultNetworkCallback(network);
        } catch (RuntimeException unavailable) {
            connectivity = null; // WebView still handles online and visibility events.
        }
    }

    private boolean systemDark() {
        return (getResources().getConfiguration().uiMode &
                Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
    }

    private boolean dark() {
        String theme = settings.getString("theme", "system");
        return "dark".equals(theme) || ("system".equals(theme) && systemDark());
    }

    private void applyAppearance() {
        boolean night = dark();
        background = night ? Color.rgb(22,22,22) : Color.WHITE;
        root.setBackgroundColor(background);
        int flags = night ? 0 :
                View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        if (Build.VERSION.SDK_INT < 30)
            flags |= View.SYSTEM_UI_FLAG_LAYOUT_STABLE | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN;
        if (Build.VERSION.SDK_INT >= 30) {
            android.view.WindowInsetsController controller = getWindow().getInsetsController();
            int mask = android.view.WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | android.view.WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            if (controller != null) controller.setSystemBarsAppearance(night ? 0 : mask, mask);
            getWindow().setNavigationBarContrastEnforced(false);
        } else {
            getWindow().getDecorView().setSystemUiVisibility(flags);
        }
        if (web != null) {
            web.setBackgroundColor(background);
            web.evaluateJavascript("window.rightyAppearance && window.rightyAppearance(" + systemDark() + ")", null);
        }
    }

    @Override public void onConfigurationChanged(Configuration configuration) {
        super.onConfigurationChanged(configuration);
        applyAppearance();
    }

    private AlertDialog.Builder dialogBuilder() {
        return new AlertDialog.Builder(this, dark() ? android.R.style.Theme_Material_Dialog_Alert
                : android.R.style.Theme_Material_Light_Dialog_Alert);
    }

    private void applyInsets() {
        if (web == null) return;
        web.evaluateJavascript("if(document.documentElement) {document.documentElement.style.setProperty('--safe-top','"
                + safeTop + "px');document.documentElement.style.setProperty('--safe-bottom','0px')}", null);
    }

    private void showServer(String selected, String code) {
        // Never navigate the previous WebView with another host's credentials or drafts.
        if (web != null) {
            finishPicker(null);
            imageSave.cancel();
            root.removeView(web);
            web.destroy();
        }
        host = selected;
        web = new WebView(this);
        web.setBackgroundColor(background);
        web.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        root.addView(web);
        WebSettings prefs = web.getSettings();
        prefs.setJavaScriptEnabled(true);
        prefs.setAllowFileAccess(false);
        prefs.setAllowContentAccess(false);
        prefs.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        prefs.setJavaScriptCanOpenWindowsAutomatically(false);
        prefs.setUserAgentString(prefs.getUserAgentString() + " RightyAndroid/1 RightyPrefs/"
                + settings.getString("language", "zh") + "/" + settings.getString("theme", "system"));
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.setWebViewClient(new Client(host));
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> callback,
                                                       FileChooserParams params) {
                if (v != web || pendingFiles != null) return false;
                pendingFiles = callback;
                if (params.isCaptureEnabled()) {
                    if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
                        takePhoto();
                    else requestPermissions(new String[]{Manifest.permission.CAMERA}, PHOTO_PERMISSION);
                } else {
                    String[] types = params.getAcceptTypes();
                    pickDocument(types != null && types.length == 1 && "image/*".equals(types[0]));
                }
                return true;
            }
        });
        web.loadUrl(Server.origin(host) + "/" + (code == null ? "" : "#pair=" + code));
    }

    private void selectServer(String selected, String code) {
        SharedPreferences.Editor edit = settings.edit();
        if (Endpoint.HOST.equals(selected)) edit.remove("hostname");
        else edit.putString("hostname", selected);
        edit.apply();
        showServer(selected, code);
    }

    private void editServer() {
        EditText address = new EditText(dialogBuilder().getContext());
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        address.setSingleLine(true);
        address.setHint("mobile.example.org");
        address.setText(host);
        address.setSelectAllOnFocus(true);
        address.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        int pad = Math.round(22 * getResources().getDisplayMetrics().density);
        FrameLayout box = new FrameLayout(this);
        box.setPadding(pad, pad / 2, pad, 0);
        box.addView(address);
        AlertDialog dialog = dialogBuilder()
                .setTitle(Preferences.text(MainActivity.this, "服务器地址", "Server address"))
                .setMessage(Preferences.text(MainActivity.this, "请输入你信任的 Righty 公网域名。切换后，未发送的草稿会清空。", "Enter a trusted Righty hostname. Switching servers clears unsent drafts."))
                .setView(box)
                .setPositiveButton(Preferences.text(MainActivity.this, "保存", "Save"), null)
                .setNeutralButton(Preferences.text(MainActivity.this, "恢复默认", "Reset"), null)
                .setNegativeButton(Preferences.text(MainActivity.this, "取消", "Cancel"), null)
                .show();
        dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener(v -> {
            address.setText(Endpoint.HOST);
            address.setSelection(address.length());
            address.setError(null);
        });
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String selected = Server.hostname(address.getText().toString());
            if (selected == null) {
                address.setError(Preferences.text(MainActivity.this, "请输入 HTTPS 域名，例如 mobile.example.org", "Enter an HTTPS hostname such as mobile.example.org"));
                return;
            }
            dialog.dismiss();
            if (!host.equals(selected)) selectServer(selected, null);
        });
    }

    void showUpdate(String current, String available, boolean visible, boolean checking, int percent) {
        web.evaluateJavascript("window.rightyUpdate && window.rightyUpdate(" + JSONObject.quote(current)
                + "," + JSONObject.quote(available) + "," + visible + "," + checking + "," + percent + ")", null);
    }

    private static WebResourceResponse blocked() {
        return new WebResourceResponse("text/plain", "utf-8", 403, "Blocked",
                Collections.emptyMap(), new ByteArrayInputStream(new byte[0]));
    }

    private final class Client extends WebViewClient {
        private final String allowedHost;
        private final java.util.Set<String> previewHosts = new java.util.HashSet<>();
        private final String frameSources;
        Client(String value) {
            allowedHost = value;
            int dot = value.indexOf('.');
            StringBuilder frames = new StringBuilder();
            if (dot > 0) {
                for (int i = 1; i <= 8; i++) {
                    String name = "righty-preview-" + i + value.substring(dot);
                    if (name.equals(value)) continue;
                    previewHosts.add(name);
                    frames.append(" https://").append(name);
                }
            }
            frameSources = " 'self'" + frames;
        }

        private boolean isPreview(WebResourceRequest r) {
            Uri uri = r.getUrl();
            return !r.isForMainFrame() && "https".equals(uri.getScheme())
                    && previewHosts.contains(uri.getEncodedAuthority());
        }

        @Override public void onPageFinished(WebView v, String url) {
            if (v == web) { applyInsets(); applyAppearance(); updates.render(); }
        }

        @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
            if (v == web && isPreview(r)) return false;
            if (v != web || !r.isForMainFrame() || !r.hasGesture()) return true;
            if (r.getUrl().toString().matches("righty://preferences/(zh|en)/(light|dark|system)")) {
                settings.edit().putString("language", r.getUrl().getPathSegments().get(0))
                        .putString("theme", r.getUrl().getPathSegments().get(1)).apply();
                applyAppearance();
            } else if ("righty".equals(r.getUrl().getScheme()) && "save-image".equals(r.getUrl().getAuthority())
                    && r.getUrl().getPathSegments().size() == 1) {
                imageSave.start(v, allowedHost, r.getUrl().getLastPathSegment());
            } else if ("righty://server".equals(r.getUrl().toString())) {
                editServer();
            } else if ("righty://scan".equals(r.getUrl().toString())) {
                if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
                    scan();
                else requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA);
            } else if ("https".equals(r.getUrl().getScheme()) || "http".equals(r.getUrl().getScheme())) {
                Uri link = r.getUrl();
                if (link.getHost() != null && link.getUserInfo() == null) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, link).addCategory(Intent.CATEGORY_BROWSABLE));
                    } catch (RuntimeException e) {
                        Toast.makeText(MainActivity.this, Preferences.text(MainActivity.this, "无法打开链接", "Could not open link"), Toast.LENGTH_SHORT).show();
                    }
                }
            } else updates.action(r.getUrl().toString());
            return true;
        }

        @Override public WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest r) {
            Uri url = r.getUrl();
            if (!"https".equals(url.getScheme())) return blocked();
            if (isPreview(r)) return null;
            if (!allowedHost.equals(url.getEncodedAuthority())) {
                String accept = r.getRequestHeaders().get("Accept");
                if (!r.isForMainFrame() && "GET".equals(r.getMethod()) && accept != null
                        && accept.startsWith("image/") && url.getUserInfo() == null) return null;
                return blocked();
            }
            String path = url.getEncodedPath();
            if (!r.isForMainFrame() && path.startsWith("/api/")) return null;
            String type;
            switch (path) {
                case "/": type = "text/html"; path = "/index.html"; break;
                case "/markdown-it.min.js":
                case "/locale.js":
                case "/web-preview.js":
                case "/app.js": type = "application/javascript"; break;
                case "/righty.svg": type = "image/svg+xml"; break;
                case "/styles.css": type = "text/css"; break;
                case "/mobile.webmanifest": type = "application/manifest+json"; break;
                default: return blocked();
            }
            Map<String,String> headers = new HashMap<>();
            headers.put("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                    + "connect-src 'self'; img-src 'self' blob: https:; style-src 'self'; manifest-src 'self'; "
                    + "frame-src" + frameSources + "; base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
            headers.put("Referrer-Policy", "no-referrer");
            headers.put("Cache-Control", "no-store");
            try {
                return new WebResourceResponse(type, "utf-8", 200, "OK", headers,
                        getAssets().open("web" + path));
            } catch (IOException e) {
                return blocked();
            }
        }
    }

    private void scan() { startActivityForResult(new Intent(this, ScanActivity.class).putExtra("host", host), SCAN); }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(request, permissions, results);
        if (request == PHOTO_PERMISSION) {
            if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) takePhoto();
            else {
                finishPicker(null);
                Toast.makeText(this, Preferences.text(MainActivity.this, "请允许相机权限，或从相册选择", "Allow camera access or choose from your photo library"), Toast.LENGTH_LONG).show();
            }
            return;
        }
        if (request != CAMERA) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) scan();
        else Toast.makeText(this, Preferences.text(MainActivity.this, "可改用手动输入配对码", "You can enter the pairing code manually"), Toast.LENGTH_LONG).show();
    }

    private void pickDocument(boolean gallery) {
        if (gallery && Build.VERSION.SDK_INT >= 33) {
            try {
                startActivityForResult(new Intent(MediaStore.ACTION_PICK_IMAGES).setType("image/*")
                        .putExtra(MediaStore.EXTRA_PICK_IMAGES_MAX, 6), PICK);
                return;
            } catch (android.content.ActivityNotFoundException unavailable) { /* Use the system chooser. */ }
        }
        Intent picker = new Intent(gallery ? Intent.ACTION_GET_CONTENT : Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType(gallery ? "image/*" : "*/*")
                .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        try {
            startActivityForResult(picker, PICK);
        } catch (RuntimeException e) {
            finishPicker(null);
            Toast.makeText(this, Preferences.text(MainActivity.this, "无法打开系统文件选择器", "Could not open the file picker"), Toast.LENGTH_SHORT).show();
        }
    }

    private void takePhoto() {
        if (pendingFiles == null) return;
        try {
            photo = PhotoProvider.create(this);
            Intent camera = new Intent(MediaStore.ACTION_IMAGE_CAPTURE)
                    .putExtra(MediaStore.EXTRA_OUTPUT, photo).addFlags(GRANTS);
            camera.setClipData(ClipData.newRawUri("Righty", photo));
            startActivityForResult(camera, PHOTO);
        } catch (IOException | RuntimeException e) {
            finishPicker(null);
            Toast.makeText(this, Preferences.text(MainActivity.this, "相机不可用，请选择相册或文件", "Camera unavailable. Choose a photo or file instead."), Toast.LENGTH_LONG).show();
        }
    }

    private void finishPicker(Uri[] files) {
        if (photo != null) {
            revokeUriPermission(photo, GRANTS);
            if (files == null) PhotoProvider.file(this, photo).delete();
            else captures.add(photo);
            photo = null;
        }
        ValueCallback<Uri[]> callback = pendingFiles;
        pendingFiles = null;
        if (callback != null) callback.onReceiveValue(files);
    }

    private void deliverFiles(Intent data) {
        ArrayList<Uri> files = new ArrayList<>();
        ClipData clip = data.getClipData();
        int count = clip == null ? 1 : clip.getItemCount();
        if (count > 6) {
            Toast.makeText(this, Preferences.text(MainActivity.this, "每次最多选择 6 个附件", "Choose up to 6 attachments at a time"), Toast.LENGTH_SHORT).show();
            finishPicker(null);
            return;
        }
        for (int i = 0; i < count; i++) {
            Uri uri = clip == null ? data.getData() : clip.getItemAt(i).getUri();
            if (uri != null && "content".equals(uri.getScheme()) && uri.getAuthority() != null
                    && !uri.getAuthority().startsWith(getPackageName())) files.add(uri);
        }
        finishPicker(files.isEmpty() ? null : files.toArray(new Uri[0]));
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == ImageSave.PICK_DESTINATION) {
            imageSave.destination(result == RESULT_OK && data != null ? data.getData() : null);
            return;
        }
        if (request == PHOTO) {
            if (result == RESULT_OK && photo != null && PhotoProvider.file(this, photo).length() > 0)
                finishPicker(new Uri[]{photo});
            else {
                finishPicker(null);
                if (result == RESULT_OK) Toast.makeText(this, Preferences.text(MainActivity.this, "未能读取照片，请重试", "Could not read the photo. Please try again."), Toast.LENGTH_LONG).show();
            }
            return;
        }
        if (request == PICK) {
            if (result == RESULT_OK && data != null) deliverFiles(data);
            else finishPicker(null);
            return;
        }
        if (request == Updates.PERMISSION) { updates.permissionResult(); return; }
        if (request != SCAN || result != RESULT_OK || data == null) return;
        Pairing pairing = Pairing.parse(data.getStringExtra("pairing"));
        if (pairing == null || !(Server.origin(host) + "/").equals(web.getUrl())) return;
        if (host.equals(pairing.host)) {
            web.evaluateJavascript("window.rightyPair(" + JSONObject.quote(pairing.code) + ")", null);
            return;
        }
        dialogBuilder()
                .setTitle(Preferences.text(MainActivity.this, "切换到新的服务器？", "Switch servers?"))
                .setMessage(Preferences.text(MainActivity.this, "二维码来自另一台服务器。请核对 Mac 上的地址，确认后再连接。\n\n", "This code is for another server. Verify the address on your Mac before connecting.\n\n")
                        + Server.origin(pairing.host))
                .setNegativeButton(Preferences.text(MainActivity.this, "取消", "Cancel"), null)
                .setPositiveButton(Preferences.text(MainActivity.this, "切换并继续", "Switch and continue"), (d, which) -> selectServer(pairing.host, pairing.code))
                .show();
    }

    @Override public void onBackPressed() {
        web.evaluateJavascript("window.rightyBack && window.rightyBack()", handled -> {
            if (!"true".equals(handled)) moveTaskToBack(true);
        });
    }

    @Override protected void onPause() {
        updates.pause();
        web.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override protected void onResume() { super.onResume(); web.onResume(); updates.resume(); }

    @Override protected void onDestroy() {
        finishPicker(null);
        if (connectivity != null) connectivity.unregisterNetworkCallback(network);
        root.removeCallbacks(reconnect);
        imageSave.destroy();
        updates.destroy();
        ((FrameLayout)web.getParent()).removeView(web);
        web.destroy();
        for (Uri capture : captures) PhotoProvider.file(this, capture).delete();
        super.onDestroy();
    }
}
