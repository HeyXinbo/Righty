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
        String payload = Endpoint.ORIGIN + "/#pair=" + code;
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
            if (!code.equals(Pairing.parse(read))) throw new AssertionError("QR rotation " + i);
            symbol.rotate90();
        }
        for (String invalid : new String[] { null, code, payload.replace("https:", "http:"),
                payload.replace("/#", ".example.org/#"), payload + "&redirect=other",
                payload.replace("/#", "/?"), payload.replace("R234", "0000") }) {
            if (Pairing.parse(invalid) != null) throw new AssertionError("accepted malformed QR");
        }
        System.out.println("Pairing checks passed");
    }
}
