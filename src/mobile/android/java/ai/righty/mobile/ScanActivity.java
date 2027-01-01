package ai.righty.mobile;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.drawable.GradientDrawable;
import android.view.View;
import android.graphics.SurfaceTexture;
import android.hardware.Camera;
import android.os.Bundle;
import android.view.Gravity;
import android.view.TextureView;
import android.widget.FrameLayout;
import android.widget.TextView;
import android.widget.Toast;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.ReaderException;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;
import java.io.IOException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

// Use the platform camera directly. Frames are processed in memory, on-device.
@SuppressWarnings("deprecation")
public final class ScanActivity extends Activity implements TextureView.SurfaceTextureListener {
    private final ExecutorService decoder = Executors.newSingleThreadExecutor();
    private Camera camera;
    private TextureView preview;
    private TextView caption;
    private int width, height;

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        preview = new TextureView(this);
        preview.setSurfaceTextureListener(this);
        root.addView(preview);
        root.addView(new View(this) {
            @Override protected void onDraw(Canvas canvas) {
                float density = getResources().getDisplayMetrics().density;
                float size = Math.min(Math.min(getWidth() * .72f, getHeight() * .54f), 340 * density);
                float x = (getWidth() - size) / 2, y = (getHeight() - size) / 2;
                RectF box = new RectF(x, y, x + size, y + size);
                float radius = 24 * density;
                Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
                paint.setColor(0x99000000);
                Path dim = new Path();
                dim.setFillType(Path.FillType.EVEN_ODD);
                dim.addRect(0, 0, getWidth(), getHeight(), Path.Direction.CW);
                dim.addRoundRect(box, radius, radius, Path.Direction.CW);
                canvas.drawPath(dim, paint);
                paint.setColor(0xFF93F3C8);
                paint.setStrokeWidth(4 * density);
                paint.setStrokeCap(Paint.Cap.ROUND);
                paint.setStyle(Paint.Style.STROKE);
                for (int i = 0; i < 4; i++) {
                    canvas.drawArc(x, y, x+2*radius, y+2*radius, 180, 90, false, paint);
                    canvas.drawLine(x, y+radius, x, y+radius*1.6f, paint);
                    canvas.drawLine(x+radius, y, x+radius*1.6f, y, paint);
                    canvas.rotate(90, box.centerX(), box.centerY());
                }
            }
        });
        caption = new TextView(this);
        caption.setText(Preferences.text(ScanActivity.this, "扫描 Mac 上的 Righty 配对二维码\n", "Scan the Righty pairing code on your Mac\n") + getIntent().getStringExtra("host"));
        caption.setLineSpacing(10, 1.1f);
        caption.setTextSize(16);
        caption.setTextColor(Color.WHITE);
        caption.setGravity(Gravity.CENTER);

        int pad = (int)(getResources().getDisplayMetrics().density * 32);
        caption.setPadding(pad, pad, pad, pad * 2);
        root.addView(caption, new FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM));
        TextView cancel = new TextView(this);
        cancel.setText(Preferences.text(ScanActivity.this, "取消", "Cancel"));
        cancel.setTextSize(17);
        cancel.setTextColor(Color.WHITE);
        cancel.setPadding(pad / 2, pad / 3, pad / 2, pad / 3);
        GradientDrawable surface = new GradientDrawable();
        surface.setCornerRadius(pad);
        surface.setColor(0x78000000);
        cancel.setBackground(surface);
        cancel.setOnClickListener(v -> finish());
        FrameLayout.LayoutParams position = new FrameLayout.LayoutParams(-2, -2, Gravity.TOP | Gravity.START);
        position.setMargins(pad/2, pad*3/2, 0, 0);
        root.addView(cancel, position);
        root.setSystemUiVisibility(0);
        setContentView(root);
    }

    private void start() {
        if (camera != null || !preview.isAvailable() || isFinishing()) return;
        try {
            camera = Camera.open();
            Camera.Parameters params = camera.getParameters();
            Camera.Size best = null;
            for (Camera.Size s : params.getSupportedPreviewSizes()) {
                if (best == null || Math.abs(s.width - 1280) < Math.abs(best.width - 1280)) best = s;
            }
            width = best.width;
            height = best.height;
            params.setPreviewSize(width, height);
            if (params.getSupportedFocusModes().contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE))
                params.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE);
            camera.setParameters(params);
            camera.setDisplayOrientation(90);
            camera.setPreviewTexture(preview.getSurfaceTexture());
            int viewWidth = preview.getWidth(), viewHeight = preview.getHeight();
            float scale = Math.max((float)viewWidth / height, (float)viewHeight / width);
            preview.setScaleX(scale * height / viewWidth);
            preview.setScaleY(scale * width / viewHeight);
            camera.startPreview();
            next(camera);
        } catch (IOException | RuntimeException e) {
            Toast.makeText(this, Preferences.text(ScanActivity.this, "相机不可用，请手动输入配对码", "Camera unavailable. Enter the pairing code manually."), Toast.LENGTH_LONG).show();
            finish();
        }
    }

    private void next(Camera expected) {
        if (camera != expected || isFinishing()) return;
        camera.setOneShotPreviewCallback((frame, source) -> {
            if (camera != source || isFinishing()) return;
            int w = width, h = height;
            decoder.execute(() -> {
                String value = read(frame, w, h);
                runOnUiThread(() -> {
                    if (camera != source || isFinishing()) return;
                    Pairing pairing = Pairing.parse(value);
                    if (pairing != null) {
                        setResult(RESULT_OK, new Intent().putExtra("pairing", value));
                        finish();
                        return;
                    }
                    if (value != null) caption.setText(Preferences.text(ScanActivity.this, "请扫描 Mac 上的 Righty 配对码", "Scan the Righty pairing code on your Mac"));
                    preview.postDelayed(() -> next(source), 120);
                });
            });
        });
    }

    private static String read(byte[] frame, int width, int height) {
        if (frame == null || frame.length < width * height) return null;
        try {
            PlanarYUVLuminanceSource source = new PlanarYUVLuminanceSource(
                    frame, width, height, 0, 0, width, height, false);
            return new QRCodeReader().decode(new BinaryBitmap(new HybridBinarizer(source))).getText();
        } catch (ReaderException | RuntimeException ignored) { return null; }
    }

    private void stop() {
        if (camera == null) return;
        camera.release();
        camera = null;
    }

    @Override protected void onResume() { super.onResume(); start(); }
    @Override protected void onPause() { stop(); super.onPause(); }
    @Override protected void onDestroy() { decoder.shutdownNow(); super.onDestroy(); }
    @Override public void onSurfaceTextureAvailable(SurfaceTexture s, int w, int h) { start(); }
    @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture s) { stop(); return true; }
    @Override public void onSurfaceTextureSizeChanged(SurfaceTexture s, int w, int h) {}
    @Override public void onSurfaceTextureUpdated(SurfaceTexture s) {}
}
