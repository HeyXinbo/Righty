package ai.righty.mobile;

import java.util.Locale;
import java.util.regex.Pattern;

/** One HTTPS origin, using the same hostname format as the Mac tunnel. */
final class Server {
    private static final Pattern DNS = Pattern.compile(
            "(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]{2,63}");

    static String hostname(String input) {
        if (input == null || input.length() > 300) return null;
        String host = input.trim().toLowerCase(Locale.ROOT);
        if (host.startsWith("https://")) host = host.substring(8);
        if (host.endsWith("/")) host = host.substring(0, host.length() - 1);
        if (host.endsWith(":443")) host = host.substring(0, host.length() - 4);
        if (host.length() > 253 || !DNS.matcher(host).matches()) return null;
        return host;
    }

    static String origin(String host) { return "https://" + host; }
}
