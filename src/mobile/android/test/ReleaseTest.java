package ai.righty.mobile;

import java.net.URL;

public final class ReleaseTest {
    private static void expect(boolean ok) {
        if (!ok) throw new AssertionError();
    }

    public static void main(String[] args) throws Exception {
        expect(Release.code(args[0]) == Integer.parseInt(args[1]));
        expect(Release.code("0.10.0") > Release.code("0.9.999"));
        expect(Release.code("1.0.0") > Release.code("0.999.999"));
        for (String bad : new String[]{"v1.0.0", "1.2", "1.2.3-rc", "1.03.0", "1.2.1000",
                "1.1000.0", "9999.1.1", "../../x", "1.2.3/extra"}) expect(Release.code(bad) == -1);
        String digest = "sha256:" + String.join("", java.util.Collections.nCopies(64, "a"));
        Release update = new Release("0.2.8", 1024, digest);
        expect(update.valid(2007) && !update.valid(2008) && !update.valid(2009));
        expect(!new Release("0.2.8", 0, digest).valid(2007));
        expect(!new Release("0.2.8", 67108865, digest).valid(2007));
        expect(!new Release("0.2.8", 100, digest + "x").valid(2007));
        expect(update.url().equals("https://github.com/" + Endpoint.REPO
                + "/releases/download/v0.2.8/Righty-0.2.8-android.apk"));
        expect(Release.FEED.equals("https://raw.githubusercontent.com/" + Endpoint.REPO + "/main/version.json"));
        expect(!Release.trusted(new URL("https://api.github.com/")));
        expect(Release.trusted(new URL(Release.FEED)) && Release.trusted(new URL(update.url())));
        expect(Release.trusted(new URL("https://release-assets.githubusercontent.com/package")));
        for (String bad : new String[]{"http://github.com/a", "https://github.com.example.org/",
                "https://user@github.com/", "https://example.org/", "https://github.com:8443/"})
            expect(!Release.trusted(new URL(bad)));
        System.out.println("Update version, asset and GitHub origin checks passed");
    }
}
