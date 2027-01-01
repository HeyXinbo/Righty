package ai.righty.mobile;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;
import java.io.File;
import java.io.FileNotFoundException;
import java.io.IOException;
import java.util.UUID;

/** The camera receives a temporary grant to one randomly named cache file. */
public final class PhotoProvider extends ContentProvider {
    private static final String ROOT = "content://ai.righty.mobile.photos/";

    static Uri create(Context context) throws IOException {
        File dir = new File(context.getCacheDir(), "photos");
        if (!dir.isDirectory() && !dir.mkdir()) throw new IOException();
        File output = new File(dir, UUID.randomUUID() + ".jpg");
        if (!output.createNewFile()) throw new IOException();
        return Uri.parse(ROOT + output.getName());
    }

    static File file(Context context, Uri uri) {
        String name = uri.getLastPathSegment();
        if (name == null || !name.matches("[0-9a-f-]{36}\\.jpg") || !(ROOT + name).equals(uri.toString()))
            throw new SecurityException("Invalid photo URI");
        return new File(new File(context.getCacheDir(), "photos"), name);
    }

    @Override public boolean onCreate() {
        File[] stale = new File(getContext().getCacheDir(), "photos").listFiles();
        if (stale != null) for (File file : stale) file.delete();
        return true;
    }

    @Override public String getType(Uri uri) { return "image/jpeg"; }

    @Override public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        File source = file(getContext(), uri);
        if (!source.isFile()) throw new FileNotFoundException();
        return ParcelFileDescriptor.open(source, ParcelFileDescriptor.parseMode(mode) &
                ~ParcelFileDescriptor.MODE_CREATE);
    }

    @Override public Cursor query(Uri uri, String[] columns, String selection, String[] args, String sort) {
        File source = file(getContext(), uri);
        if (columns == null) columns = new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE};
        MatrixCursor cursor = new MatrixCursor(columns);
        if (source.isFile()) {
            MatrixCursor.RowBuilder row = cursor.newRow();
            for (String col : columns) {
                if (OpenableColumns.DISPLAY_NAME.equals(col)) row.add("Righty-" + source.getName().substring(0, 8) + ".jpg");
                else if (OpenableColumns.SIZE.equals(col)) row.add(source.length());
                else row.add(null);
            }
        }
        return cursor;
    }

    @Override public int delete(Uri uri, String where, String[] args) { throw new UnsupportedOperationException(); }
    @Override public int update(Uri uri, ContentValues values, String where, String[] args) { throw new UnsupportedOperationException(); }
    @Override public Uri insert(Uri uri, ContentValues values) { throw new UnsupportedOperationException(); }
}
