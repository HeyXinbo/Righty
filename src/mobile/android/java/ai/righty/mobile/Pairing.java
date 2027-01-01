package ai.righty.mobile;

final class Pairing {
    final String host;
    final String code;

    private Pairing(String host, String code) {
        this.host = host;
        this.code = code;
    }

    static Pairing parse(String text) {
        if (text == null || text.length() > 300 || !text.startsWith("https://")) return null;
        int split = text.indexOf("/#pair=", 8);
        if (split < 0) return null;
        String host = Server.hostname(text.substring(8, split));
        if (host == null || !text.substring(0, split).equals(Server.origin(host))) return null;
        String code = text.substring(split + "/#pair=".length());
        if (!code.matches("[A-HJ-NP-Z2-9]{4}(-[A-HJ-NP-Z2-9]{4}){2}")) return null;
        return new Pairing(host, code);
    }
}
