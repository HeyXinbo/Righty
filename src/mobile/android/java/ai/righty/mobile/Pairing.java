package ai.righty.mobile;

final class Pairing {
    static boolean valid(String code) {
        return code.matches("[A-HJ-NP-Z2-9]{4}(-[A-HJ-NP-Z2-9]{4}){2}");
    }

    static String parse(String text) {
        String prefix = Endpoint.ORIGIN + "/#pair=";
        if (text == null || !text.startsWith(prefix)) return null;
        String code = text.substring(prefix.length());
        return valid(code) ? code : null;
    }
}
