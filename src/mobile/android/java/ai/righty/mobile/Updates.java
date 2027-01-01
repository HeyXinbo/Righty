package ai.righty.mobile;

import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.widget.Toast;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.util.Arrays;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Foreground-only update coordinator. Never sends pairing data to the release host. */
public final class Updates {
    static final int PERMISSION = 44;
    private static final long HOUR = 3600000L;
    private final MainActivity app;
    private final SharedPreferences prefs;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final int installed;
    private final String current;
    private Release next;
    private boolean checking, manual, downloading, waiting, active, ready;
    private int percent;

    Updates(MainActivity app) {
        this.app = app;
        try {
            PackageInfo info = app.getPackageManager().getPackageInfo(app.getPackageName(), 0);
            installed = info.versionCode;
            current = info.versionName;
        } catch (PackageManager.NameNotFoundException e) { throw new IllegalStateException(e); }
        prefs = app.getSharedPreferences("updates-" + Endpoint.REPO.replace('/', '-'), Context.MODE_PRIVATE);
        Release cached = new Release(prefs.getString("version", ""), prefs.getInt("size", 0), prefs.getString("digest", ""));
        if (cached.valid(installed)) next = cached;
    }

    void resume() {
        active = true;
        if (ready && !waiting) install();
        else if (!waiting && !downloading && elapsed("checked") >= 6*HOUR && elapsed("attempt") >= 15*60000)
            check(false);
        render();
    }

    void pause() { active = false; }
    void destroy() { worker.shutdownNow(); }

    private long elapsed(String key) {
        long delta = System.currentTimeMillis() - prefs.getLong(key, 0);
        return delta < 0 ? Long.MAX_VALUE : delta;
    }

    void render() {
        boolean visible = next != null && (downloading || waiting || elapsed("dismissed") >= 24*HOUR);
        app.showUpdate(current, next == null ? "" : next.version, visible, checking, downloading ? percent : -1);
    }

    private void message(String text) {
        Toast.makeText(app, text, Toast.LENGTH_LONG).show();
    }

    void action(String command) {
        if (downloading || waiting || !active) return;
        if (command.equals("righty://check")) {
            check(true);
        } else if (command.equals("righty://later")) {
            prefs.edit().putLong("dismissed", System.currentTimeMillis()).apply();
            render();
        } else if (command.equals("righty://update") && next != null) {
            if (checking) { manual = true; return; }
            if (ready) install();
            else download(next);
        }
    }

    private void check(boolean user) {
        manual |= user;
        if (checking) return;
        checking = true;
        prefs.edit().putLong("attempt", System.currentTimeMillis()).apply();
        render();
        worker.execute(() -> {
            try {
                Release found = Release.check(installed);
                app.runOnUiThread(() -> {
                    if (app.isDestroyed()) return;
                    SharedPreferences.Editor edit = prefs.edit().putLong("checked", System.currentTimeMillis());
                    if (manual || next == null || found == null || !found.digest.equals(next.digest)) edit.remove("dismissed");
                    if (found == null) edit.remove("version").remove("digest").remove("size");
                    else edit.putString("version", found.version).putInt("size", found.size).putString("digest", found.digest);
                    edit.apply();
                    next = found;
                    if (manual && found == null) message(Preferences.text(app, "已是最新版本 · ", "Up to date · ") + current);
                    checking = manual = false;
                    render();
                });
            } catch (Exception e) {
                app.runOnUiThread(() -> {
                    if (app.isDestroyed()) return;
                    if (manual) message(Preferences.text(app, "无法读取版本文件，请检查 raw.githubusercontent.com 连接后重试", "Could not read version information. Check your connection to raw.githubusercontent.com and try again."));
                    checking = manual = false;
                    render();
                });
            }
        });
    }

    private File apk() { return new File(app.getCacheDir(), "righty-update.apk"); }

    private void download(Release target) {
        downloading = true;
        percent = 0;
        render();
        worker.execute(() -> {
            File tmp = null;
            try {
                tmp = File.createTempFile("release", ".apk", app.getCacheDir());
                try (FileOutputStream out = new FileOutputStream(tmp)) {
                    target.download(out, n -> app.runOnUiThread(() -> {
                        if (app.isDestroyed()) return;
                        percent = n;
                        render();
                    }));
                }
                verify(tmp, target);
                if (!tmp.renameTo(apk())) throw new java.io.IOException();
                app.runOnUiThread(() -> {
                    if (app.isDestroyed()) return;
                    downloading = false;
                    ready = true;
                    if (active) install();
                });
            } catch (Exception e) {
                app.runOnUiThread(() -> {
                    if (app.isDestroyed()) return;
                    downloading = false;
                    message(e instanceof SecurityException ? Preferences.text(app, "安装包校验失败，已停止更新", "Package verification failed. Update stopped.") : Preferences.text(app, "下载失败，请检查网络或存储空间后重试", "Download failed. Check your connection and storage, then try again."));
                    render();
                });
            } finally { if (tmp != null) tmp.delete(); }
        });
    }

    private static Signature[] signers(PackageInfo info) {
        if (info == null || (Build.VERSION.SDK_INT >= 28 && info.signingInfo == null))
            throw new SecurityException();
        Signature[] result = Build.VERSION.SDK_INT >= 28 ? info.signingInfo.getApkContentsSigners() : info.signatures;
        if (result == null || result.length == 0) throw new SecurityException();
        return result;
    }

    private void verify(File file, Release target) throws Exception {
        PackageManager pm = app.getPackageManager();
        int flags = Build.VERSION.SDK_INT >= 28 ? PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
        PackageInfo own = pm.getPackageInfo(app.getPackageName(), flags);
        PackageInfo update = pm.getPackageArchiveInfo(file.getPath(), flags);
        if (update == null || !own.packageName.equals(update.packageName)
                || !target.version.equals(update.versionName) || update.versionCode != target.code
                || (Build.VERSION.SDK_INT >= 28 && update.getLongVersionCode() != target.code)
                || !target.valid(installed) || !Arrays.equals(signers(own), signers(update)))
            throw new SecurityException();
    }

    void permissionResult() {
        waiting = false;
        if (!ready) {
            message(Preferences.text(app, "请重新点击立即更新", "Tap Update again"));
            return;
        }
        if (app.getPackageManager().canRequestPackageInstalls()) install();
        else {
            ready = false;
            apk().delete();
            message(Preferences.text(app, "未允许安装，已取消本次更新", "Installation permission denied. Update canceled."));
            render();
        }
    }

    private void install() {
        if (!app.getPackageManager().canRequestPackageInstalls()) {
            waiting = true;
            try {
                app.startActivityForResult(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + app.getPackageName())), PERMISSION);
            } catch (RuntimeException e) {
                waiting = false;
                message(Preferences.text(app, "请在系统设置中允许 Righty 安装应用，然后重试", "Allow Righty to install apps in Settings, then try again"));
            }
            render();
            return;
        }
        ready = false;
        downloading = true;
        percent = 100;
        render();
        worker.execute(() -> {
            try {
                commit();
            } catch (Exception e) {
                app.runOnUiThread(() -> message(Preferences.text(app, "未能启动系统安装程序，请重试", "Could not start the installer. Try again.")));
            } finally {
                apk().delete();
                app.runOnUiThread(() -> {
                    if (app.isDestroyed()) return;
                    downloading = false;
                    render();
                });
            }
        });
    }

    private void commit() throws Exception {
        PackageInstaller installer = app.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        params.setAppPackageName(app.getPackageName());
        if (Build.VERSION.SDK_INT >= 31) params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_REQUIRED);
        int id = installer.createSession(params);
        try (PackageInstaller.Session session = installer.openSession(id)) {
            try (FileInputStream input = new FileInputStream(apk());
                 OutputStream out = session.openWrite("base.apk", 0, apk().length())) {
                byte[] buffer = new byte[32768];
                for (int n; (n = input.read(buffer)) != -1;) out.write(buffer, 0, n);
                session.fsync(out);
            }
            // PackageInstaller fills in the result extras. Restrict it to our private, explicit receiver.
            int flags = PendingIntent.FLAG_UPDATE_CURRENT | (Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
            PendingIntent callback = PendingIntent.getBroadcast(app, id, new Intent(app, Result.class), flags);
            session.commit(callback.getIntentSender());
        } catch (Exception e) {
            installer.abandonSession(id);
            throw e;
        }
    }

    public static final class Result extends BroadcastReceiver {
        @Override public void onReceive(Context context, Intent intent) {
            int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
            if (status == PackageInstaller.STATUS_SUCCESS || status == PackageInstaller.STATUS_FAILURE_ABORTED) return;
            if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
                Intent confirm = intent.getParcelableExtra(Intent.EXTRA_INTENT);
                if (confirm != null) {
                    try {
                        context.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                        return;
                    } catch (RuntimeException ignored) { }
                }
            }
            Toast.makeText(context, Preferences.text(context, "更新未完成，可稍后重试", "Update incomplete. Try again later."), Toast.LENGTH_LONG).show();
        }
    }
}
