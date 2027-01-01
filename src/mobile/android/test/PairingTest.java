package ai.righty.mobile;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.common.BitMatrix;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;
import com.google.zxing.qrcode.QRCodeWriter;

public final class PairingTest {
    public static void main(String[] args) throws Exception {
        String code = "R234-TY56-WXYZ";
        String payload = Server.origin(Endpoint.HOST) + "/#pair=" + code;
        BitMatrix symbol = new QRCodeWriter().encode(payload, BarcodeFormat.QR_CODE, 480, 480);
        for (int i = 0; i < 4; i++) {
            byte[] y = new byte[480 * 480];
            for (int row = 0; row < 480; row++) {
                for (int col = 0; col < 480; col++)
                    y[row * 480 + col] = (byte)(symbol.get(col, row) ? 0 : 255);
            }
            PlanarYUVLuminanceSource source = new PlanarYUVLuminanceSource(
                    y, 480, 480, 0, 0, 480, 480, false);
            String read = new QRCodeReader().decode(new BinaryBitmap(new HybridBinarizer(source))).getText();
            Pairing pairing = Pairing.parse(read);
            if (pairing == null || !Endpoint.HOST.equals(pairing.host) || !code.equals(pairing.code))
                throw new AssertionError("QR rotation " + i);
            symbol.rotate90();
        }
        for (String invalid : new String[] { null, code, payload.replace("https:", "http:"),
                payload.replace("/#", "@example.org/#"), payload + "&redirect=other",
                payload.replace("/#", "/?"), payload.replace("R234", "0000") }) {
            if (Pairing.parse(invalid) != null) throw new AssertionError("accepted malformed QR");
        }
        Pairing other = Pairing.parse("https://my.example.org/#pair=" + code);
        if (other == null || !"my.example.org".equals(other.host))
            throw new AssertionError("valid alternate hostname");
        for (String good : new String[] {"My.Example.org", " https://MY.EXAMPLE.org/ ", "my.example.org:443"})
            if (!"my.example.org".equals(Server.hostname(good))) throw new AssertionError(good);
        for (String bad : new String[] {null, "", "http://my.example.org", "https://a.org:8443",
                "https://my.example.org/other", "a.org?query=foo", "my.example.org/#pair=code",
                "user@my.example.org", "my.example.org.", "my..example.org", "bad-.org",
                "127.0.0.1", "localhost", "javascript:alert(1)", "foo.org%2Fbar.org"})
            if (Server.hostname(bad) != null) throw new AssertionError("accepted " + bad);
        System.out.println("Server and pairing checks passed");
    }
}
