package ai.righty.mobile;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.security.MessageDigest;
import java.util.Locale;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONArray;
import org.json.JSONObject;

/** Only GitHub stable releases can offer an APK. No URLs from the paired Mac. */
final class Release {
    static final String FEED = "https://api.github.com/repos/" + Endpoint.REPO + "/releases?per_page=20";
    final String version, digest;
    final int code, size;

    Release(String version, int size, String digest) {
        this.version = version;
        this.code = code(version);
        this.size = size;
        this.digest = digest;
    }

    static int code(String version) {
        if (!version.matches("(0|[1-9][0-9]{0,3})(\\.(0|[1-9][0-9]{0,2})){2}")) return -1;
        String[] n = version.split("\\.");
        long value = Long.parseLong(n[0])*1000000 + Integer.parseInt(n[1])*1000 + Integer.parseInt(n[2]);
        return value <= 2100000000 ? (int)value : -1;
    }

    String file() { return "Righty-" + version + "-android.apk"; }
    String url() { return "https://github.com/" + Endpoint.REPO + "/releases/download/v" + version + "/" + file(); }

    boolean valid(int installed) {
        return code > installed && size > 0 && size <= 64*1024*1024 && digest.matches("sha256:[0-9a-f]{64}");
    }

    static Release latest(JSONArray entries, int installed) throws Exception {
        Release best = null;
        for (int i = 0; i < entries.length(); i++) {
            JSONObject item = entries.getJSONObject(i);
            String tag = item.optString("tag_name");
            if (!tag.startsWith("v") || item.optBoolean("draft", true) || item.optBoolean("prerelease", true)) continue;
            String version = tag.substring(1);
            if (code(version) <= installed) continue;
            JSONArray assets = item.getJSONArray("assets");
            for (int j = 0; j < assets.length(); j++) {
                JSONObject asset = assets.getJSONObject(j);
                Release candidate = new Release(version, asset.optInt("size"), asset.optString("digest"));
                if (!candidate.file().equals(asset.optString("name")) || !"uploaded".equals(asset.optString("state"))) continue;
                if (candidate.valid(installed) && candidate.code > (best == null ? installed : best.code)) best = candidate;
            }
        }
        return best;
    }

    static boolean trusted(URL url) {
        String host = url.getHost();
        return "https".equals(url.getProtocol()) && url.getUserInfo() == null
                && (url.getPort() == -1 || url.getPort() == 443)
                && (host.equals("api.github.com") || host.equals("github.com")
                || host.equals("release-assets.githubusercontent.com") || host.equals("objects.githubusercontent.com"));
    }

    interface Progress { void percent(int value); }

    private static void fetch(String address, OutputStream out, int limit, Progress progress) throws IOException {
        URL url = new URL(address);
        for (int i = 0; i < 5 && trusted(url); i++) {
            HttpsURLConnection c = (HttpsURLConnection)url.openConnection();
            try {
                c.setInstanceFollowRedirects(false);
                c.setConnectTimeout(10000);
                c.setReadTimeout(20000);
                c.setUseCaches(false);
                c.setRequestProperty("User-Agent", "Righty-Mobile-Android");
                c.setRequestProperty("Accept-Encoding", "identity");
                int status = c.getResponseCode();
                if (status == 301 || status == 302 || status == 303 || status == 307 || status == 308) {
                    url = new URL(url, c.getHeaderField("Location"));
                    continue;
                }
                if (status != 200 || c.getContentLengthLong() > limit) throw new IOException();
                try (InputStream input = c.getInputStream()) {
                    byte[] buffer = new byte[32768];
                    int count = 0, last = -1;
                    for (int n; (n = input.read(buffer)) != -1;) {
                        count += n;
                        if (count > limit || Thread.currentThread().isInterrupted()) throw new IOException();
                        out.write(buffer, 0, n);
                        int pct = (int)(100L*count/limit);
                        if (progress != null && pct != last) progress.percent(last = pct);
                    }
                    if (progress != null && count != limit) throw new IOException();
                }
                return;
            } finally { c.disconnect(); }
        }
        throw new IOException();
    }

    static Release check(int installed) throws Exception {
        ByteArrayOutputStream data = new ByteArrayOutputStream();
        fetch(FEED, data, 2*1024*1024, null);
        return latest(new JSONArray(data.toString("UTF-8")), installed);
    }

    void download(OutputStream out, Progress progress) throws Exception {
        MessageDigest sha = MessageDigest.getInstance("SHA-256");
        fetch(url(), new java.security.DigestOutputStream(out, sha), size, progress);
        StringBuilder hex = new StringBuilder("sha256:");
        for (byte b : sha.digest()) hex.append(String.format(Locale.ROOT, "%02x", b));
        if (!digest.equals(hex.toString())) throw new SecurityException();
    }
}
