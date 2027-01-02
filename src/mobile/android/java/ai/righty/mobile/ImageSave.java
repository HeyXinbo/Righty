package ai.righty.mobile;

import android.app.Activity;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Intent;
import android.graphics.BitmapFactory;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.provider.MediaStore;
import android.util.Base64;
import android.webkit.WebMessage;
import android.webkit.WebMessagePort;
import android.webkit.WebView;

import org.json.JSONObject;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import javax.net.ssl.HttpsURLConnection;

/** A single user-initiated save, scoped to the packaged top-level WebView. */
final class ImageSave {
    static final int PICK_DESTINATION = 25;
    private static final int LIMIT = 20 * 1024 * 1024;
    private final Activity activity;
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private Transfer current;

    ImageSave(Activity activity) { this.activity = activity; }

    void start(WebView web, String host, String id) {
        String origin = Server.origin(host);
        if (current != null || web.getUrl() == null || !id.matches("[a-zA-Z0-9-]{1,80}") ||
                !(origin + "/").equals(web.getUrl().split("#", 2)[0])) return;
        WebMessagePort[] channel = web.createWebMessageChannel();
        Transfer transfer = current = new Transfer(channel[0]);
        channel[0].setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
            @Override public void onMessage(WebMessagePort port, WebMessage message) {
                if (current != transfer || !transfer.waiting) return;
                transfer.waiting = false;
                worker.execute(() -> transfer.receive(message.getData()));
            }
        });
        ui.postDelayed(transfer.timeout, 170000);
        web.postWebMessage(new WebMessage("righty-image:" + id, new WebMessagePort[]{channel[1]}),
                Uri.parse(origin));
    }

    void destination(Uri uri) {
        Transfer transfer = current;
        if (transfer == null || !transfer.picking) return;
        transfer.picking = false;
        if (uri == null || !"content".equals(uri.getScheme())) finish(transfer, "cancel");
        else worker.execute(() -> transfer.write(uri));
    }

    private void finish(Transfer transfer, String status) {
        if (current != transfer) return;
        current = null;
        ui.removeCallbacks(transfer.timeout);
        try {
            transfer.port.postMessage(new WebMessage(status));
        } catch (IllegalStateException closed) {
            // The WebView can disappear while the system picker is open.
        } finally {
            transfer.port.close();
        }
        worker.execute(() -> { if (transfer.file != null) transfer.file.delete(); });
    }

    void cancel() { if (current != null) finish(current, "cancel"); }
    void destroy() { cancel(); worker.shutdown(); }

    private final class Transfer {
        final WebMessagePort port;
        final Runnable timeout = () -> finish(this, "error");
        boolean waiting = true, picking;
        File file;
        String name, type;
        int expected;

        Transfer(WebMessagePort port) { this.port = port; }
        void done(String result) { ui.post(() -> finish(this, result)); }

        void receive(String message) {
            try {
                if (message == null || message.length() > 256 * 1024) throw new IOException();
                if (file == null) {
                    JSONObject info = new JSONObject(message);
                    file = File.createTempFile("righty-image-", ".tmp", activity.getCacheDir());
                    if (info.has("external")) {
                        fetchExternal(new URL(info.getString("external")));
                    } else {
                        name = info.getString("name");
                        expected = info.getInt("size");
                        if (expected < 1 || expected > LIMIT || !name.matches("[\\p{L}\\p{N} _-]{1,60}\\.(png|jpg|webp|gif)"))
                            throw new IOException();
                    }
                } else {
                    byte[] bytes = Base64.decode(message, Base64.NO_WRAP);
                    if (bytes.length == 0 || file.length() + bytes.length > expected) throw new IOException();
                    try (FileOutputStream out = new FileOutputStream(file, true)) { out.write(bytes); }
                }
                if (file.length() < expected) {
                    ui.post(() -> {
                        if (current != this) return;
                        waiting = true;
                        port.postMessage(new WebMessage("next"));
                    });
                    return;
                }
                BitmapFactory.Options options = new BitmapFactory.Options();
                options.inJustDecodeBounds = true;
                BitmapFactory.decodeFile(file.getPath(), options);
                type = options.outMimeType;
                if (options.outWidth <= 0 || options.outHeight <= 0 || type == null ||
                        !type.matches("image/(jpeg|png|gif|webp)")) throw new IOException();
                String extension = "." + (type.equals("image/jpeg") ? "jpg" : type.substring(6));
                if (name == null || !name.endsWith(extension))
                    name = "Righty-" + System.currentTimeMillis() + extension;
                if (Build.VERSION.SDK_INT >= 29) write(null);
                else ui.post(this::choose);
            } catch (Exception failure) { done("error"); }
        }

        // Public images use a separate HTTPS connection, never WebView cookies.
        private void fetchExternal(URL url) throws IOException {
            if (!"https".equals(url.getProtocol()) || url.getUserInfo() != null ||
                    url.getHost().isEmpty()) throw new IOException();
            HttpsURLConnection connection = (HttpsURLConnection)url.openConnection();
            try {
                connection.setInstanceFollowRedirects(false);
                connection.setConnectTimeout(10000);
                connection.setReadTimeout(20000);
                connection.setRequestProperty("Accept", "image/*");
                if (connection.getResponseCode() != 200 || connection.getContentLengthLong() > LIMIT)
                    throw new IOException();
                try (InputStream in = connection.getInputStream(); OutputStream out = new FileOutputStream(file)) {
                    copy(in, out);
                }
            } finally { connection.disconnect(); }
        }

        private void choose() {
            if (current != this) return;
            picking = true;
            try {
                activity.startActivityForResult(new Intent(Intent.ACTION_CREATE_DOCUMENT)
                        .addCategory(Intent.CATEGORY_OPENABLE).setType(type)
                        .putExtra(Intent.EXTRA_TITLE, name), PICK_DESTINATION);
            } catch (RuntimeException failure) { finish(this, "error"); }
        }

        private void copy(InputStream in, OutputStream out) throws IOException {
            byte[] buffer = new byte[32768];
            int total = 0;
            for (int n; (n = in.read(buffer)) != -1;) {
                if ((total += n) > LIMIT) throw new IOException();
                out.write(buffer, 0, n);
            }
            if (total == 0) throw new IOException();
        }

        private void write(Uri uri) {
            ContentResolver resolver = activity.getContentResolver();
            boolean album = uri == null;
            try {
                if (album) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.Images.Media.DISPLAY_NAME, name);
                    values.put(MediaStore.Images.Media.MIME_TYPE, type);
                    values.put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/Righty");
                    values.put(MediaStore.Images.Media.IS_PENDING, 1);
                    uri = resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
                    if (uri == null) throw new IOException();
                }
                try (InputStream in = new FileInputStream(file); OutputStream out = resolver.openOutputStream(uri, "w")) {
                    if (out == null) throw new IOException();
                    copy(in, out);
                }
                if (album) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.Images.Media.IS_PENDING, 0);
                    if (resolver.update(uri, values, null, null) != 1) throw new IOException();
                }
                done(album ? "album" : "file");
            } catch (Exception failure) {
                if (album && uri != null) {
                    try { resolver.delete(uri, null, null); } catch (RuntimeException ignored) {}
                }
                done("error");
            }
        }
    }
}
