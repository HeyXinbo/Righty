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
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.WindowManager;
import android.view.View;
import android.webkit.CookieManager;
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
    private static final int CAMERA = 20, SCAN = 21;
    private WebView web;
    private Updates updates;
    private SharedPreferences settings;
    private String host;
    private FrameLayout root;
    private int background;
    private int safeTop;

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        boolean dark = (getResources().getConfiguration().uiMode &
                Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        background = dark ? Color.rgb(22,22,22) : Color.WHITE;
        root = new FrameLayout(this);
        root.setBackgroundColor(background);
        int flags = dark ? 0 :
                View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
        } else {
            flags |= View.SYSTEM_UI_FLAG_LAYOUT_STABLE | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN;
        }
        if (Build.VERSION.SDK_INT >= 28) {
            WindowManager.LayoutParams params = getWindow().getAttributes();
            params.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
            getWindow().setAttributes(params);
        }
        root.setSystemUiVisibility(flags);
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
        settings = getSharedPreferences("server", MODE_PRIVATE);
        updates = new Updates(this);
        String savedHost = Server.hostname(settings.getString("hostname", null));
        showServer(savedHost == null ? Endpoint.HOST : savedHost, null);
    }

    private void applyInsets() {
        if (web == null) return;
        web.evaluateJavascript("document.documentElement.style.setProperty('--safe-top','"
                + safeTop + "px');document.documentElement.style.setProperty('--safe-bottom','0px')", null);
    }

    private void showServer(String selected, String code) {
        // Never navigate the previous WebView with another host's credentials or drafts.
        if (web != null) {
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
        prefs.setUserAgentString(prefs.getUserAgentString() + " RightyAndroid/1");
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.setWebViewClient(new Client(host));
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
        EditText address = new EditText(this);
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
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("服务器地址")
                .setMessage("请输入你信任的 Righty 公网域名。切换后，未发送的草稿会清空。")
                .setView(box)
                .setPositiveButton("保存", null)
                .setNeutralButton("恢复默认", null)
                .setNegativeButton("取消", null)
                .show();
        dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener(v -> {
            address.setText(Endpoint.HOST);
            address.setSelection(address.length());
            address.setError(null);
        });
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String selected = Server.hostname(address.getText().toString());
            if (selected == null) {
                address.setError("请输入 HTTPS 域名，例如 mobile.example.org");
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
        Client(String value) { allowedHost = value; }

        @Override public void onPageFinished(WebView v, String url) {
            if (v == web) { applyInsets(); updates.render(); }
        }

        @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
            if (v != web || !r.isForMainFrame() || !r.hasGesture()) return true;
            if ("righty://server".equals(r.getUrl().toString())) {
                editServer();
            } else if ("righty://scan".equals(r.getUrl().toString())) {
                if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
                    scan();
                else requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA);
            } else updates.action(r.getUrl().toString());
            // The application has no general-purpose browser or external intents.
            return true;
        }

        @Override public WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest r) {
            Uri url = r.getUrl();
            if (!"https".equals(url.getScheme()) || !allowedHost.equals(url.getEncodedAuthority()))
                return blocked();
            String path = url.getEncodedPath();
            if (!r.isForMainFrame() && path.startsWith("/api/")) return null;
            String type;
            switch (path) {
                case "/": type = "text/html"; path = "/index.html"; break;
                case "/app.js": type = "application/javascript"; break;
                case "/righty.svg": type = "image/svg+xml"; break;
                case "/styles.css": type = "text/css"; break;
                case "/mobile.webmanifest": type = "application/manifest+json"; break;
                default: return blocked();
            }
            Map<String,String> headers = new HashMap<>();
            headers.put("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                    + "connect-src 'self'; img-src 'self'; style-src 'self'; manifest-src 'self'; "
                    + "base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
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
        if (request != CAMERA) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) scan();
        else Toast.makeText(this, "可改用手动输入配对码", Toast.LENGTH_LONG).show();
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == Updates.PERMISSION) { updates.permissionResult(); return; }
        if (request != SCAN || result != RESULT_OK || data == null) return;
        Pairing pairing = Pairing.parse(data.getStringExtra("pairing"));
        if (pairing == null || !(Server.origin(host) + "/").equals(web.getUrl())) return;
        if (host.equals(pairing.host)) {
            web.evaluateJavascript("window.rightyPair(" + JSONObject.quote(pairing.code) + ")", null);
            return;
        }
        new AlertDialog.Builder(this)
                .setTitle("切换到新的服务器？")
                .setMessage("二维码来自另一台服务器。请核对 Mac 上的地址，确认后再连接。\n\n"
                        + Server.origin(pairing.host))
                .setNegativeButton("取消", null)
                .setPositiveButton("切换并继续", (d, which) -> selectServer(pairing.host, pairing.code))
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
        updates.destroy();
        ((FrameLayout)web.getParent()).removeView(web);
        web.destroy();
        super.onDestroy();
    }
}
