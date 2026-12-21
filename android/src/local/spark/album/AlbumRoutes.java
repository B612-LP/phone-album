package local.spark.album;

import android.content.*;
import android.database.ContentObserver;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.provider.MediaStore.MediaColumns;
import android.util.JsonWriter;
import android.util.Size;
import org.json.JSONObject;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.Semaphore;
import java.util.concurrent.atomic.AtomicLong;

final class AlbumRoutes implements AlbumServer.Routes, Closeable {
    private static final String VOLUME = MediaStore.VOLUME_EXTERNAL_PRIMARY;
    private static final Uri IMAGES = MediaStore.Images.Media.getContentUri(VOLUME);
    private static final String VISIBLE = MediaColumns.IS_PENDING + "=0 AND " + MediaColumns.IS_TRASHED +
            "=0 AND " + MediaColumns.SIZE + ">0 AND " + MediaColumns.MIME_TYPE + " LIKE 'image/%'";
    private static final String[] COLUMNS = {
            MediaColumns._ID, MediaColumns.DISPLAY_NAME, MediaColumns.RELATIVE_PATH,
            MediaColumns.BUCKET_DISPLAY_NAME, MediaColumns.DATE_ADDED, MediaColumns.DATE_TAKEN,
            MediaColumns.SIZE, MediaColumns.DATE_MODIFIED, MediaColumns.MIME_TYPE,
            MediaColumns.IS_DOWNLOAD, MediaColumns.OWNER_PACKAGE_NAME
    };
    private final Context context;
    private final ContentResolver resolver;
    private final Semaphore scans = new Semaphore(1), thumbnails = new Semaphore(2);
    private final AtomicLong changes = new AtomicLong();
    private final ContentObserver observer = new ContentObserver(null) {
        @Override public void onChange(boolean selfChange) { changes.incrementAndGet(); }
    };
    private String version;
    private long generation, nextCheck;

    AlbumRoutes(Context context) {
        this.context = context;
        resolver = context.getContentResolver();
        // The provider may issue notifications on either the synthetic external or primary URI.
        resolver.registerContentObserver(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, true, observer);
        resolver.registerContentObserver(IMAGES, true, observer);
    }

    @Override public void close() { resolver.unregisterContentObserver(observer); }

    private synchronized String state() {
        long now = SystemClock.elapsedRealtime();
        if (version == null || now >= nextCheck) {
            version = MediaStore.getVersion(context, VOLUME);
            generation = MediaStore.getGeneration(context, VOLUME);
            nextCheck = now + 3000;
        }
        // Observer notifications are immediate. The independent periodic database check
        // also detects missed deletions, bulk scans and MediaStore rebuilds.
        return "{\"generation\":" + JSONObject.quote(version + ":" + generation + ":" + changes.get())
                + ",\"now\":" + System.currentTimeMillis() + "}";
    }

    @Override public void serve(String path, AlbumServer.Response response) throws IOException {
        if (path.equals("/state")) {
            response.json(state());
        } else if (path.equals("/ping")) {
            response.json("{\"ok\":true}");
        } else if (path.equals("/images")) {
            if (!scans.tryAcquire()) { response.error("503 Service Unavailable"); return; }
            try { list(response); } finally { scans.release(); }
        } else if (path.startsWith("/file/") || path.startsWith("/thumb/")) {
            boolean thumbnail = path.startsWith("/thumb/");
            long id = Photo.id(path.substring(thumbnail ? 7 : 6));
            String mime = id < 0 ? null : visibleMime(id);
            if (mime == null) { response.error("404 Not Found"); return; }
            Uri uri = ContentUris.withAppendedId(IMAGES, id);
            try {
                if (thumbnail) {
                    if (!thumbnails.tryAcquire()) { response.error("503 Service Unavailable"); return; }
                    try { preview(uri, response); } finally { thumbnails.release(); }
                } else {
                    original(uri, mime, response);
                }
            } catch (FileNotFoundException missing) {
                response.error("404 Not Found");
            }
        } else {
            response.error("404 Not Found");
        }
    }

    private Cursor query(String where, String[] args, String sort) throws IOException {
        Cursor rows = resolver.query(IMAGES, COLUMNS, VISIBLE + where, args, sort);
        if (rows == null) throw new IOException("MediaStore unavailable");
        return rows;
    }

    private static String text(Cursor c, int index) { return c.isNull(index) ? "" : c.getString(index); }
    private static boolean visible(Cursor c) { return Photo.visible(c.getString(2), c.getString(1)); }

    private String visibleMime(long id) throws IOException {
        try (Cursor c = query(" AND " + MediaColumns._ID + "=?", new String[] {Long.toString(id)}, null)) {
            return c.moveToFirst() && visible(c) ? c.getString(8) : null;
        }
    }

    private void list(AlbumServer.Response response) throws IOException {
        try (Cursor c = query("", null, MediaColumns.DATE_ADDED + " DESC, " + MediaColumns._ID + " DESC")) {
            JsonWriter json = new JsonWriter(new BufferedWriter(new OutputStreamWriter(
                    response.chunks("application/json"), StandardCharsets.UTF_8), 16384));
            json.beginArray();
            while (c.moveToNext()) {
                if (!visible(c)) continue;
                json.beginObject().name("id").value(c.getLong(0)).name("name").value(c.getString(1))
                        .name("album").value(text(c, 3)).name("kind").value(Photo.kind(c.getString(2), c.getInt(9) != 0))
                        .name("added").value(c.getLong(4)).name("taken").value(c.isNull(5) ? 0L : c.getLong(5))
                        .name("size").value(c.getLong(6)).name("modified").value(c.getLong(7))
                        .name("mime").value(text(c, 8)).name("owner").value(text(c, 10)).endObject();
            }
            json.endArray();
            json.close();
        }
    }

    private void original(Uri uri, String mime, AlbumServer.Response response) throws IOException {
        ParcelFileDescriptor fd = resolver.openFileDescriptor(uri, "r");
        if (fd == null) throw new FileNotFoundException();
        try (InputStream in = new ParcelFileDescriptor.AutoCloseInputStream(fd)) {
            // Use actual descriptor size, not possibly stale MediaStore metadata; pipes use chunks.
            String type = mime.matches("image/[a-zA-Z0-9.+_-]+") ? mime : "application/octet-stream";
            response.file(type, in, fd.getStatSize());
        }
    }

    private void preview(Uri uri, AlbumServer.Response response) throws IOException {
        Bitmap bitmap = resolver.loadThumbnail(uri, new Size(480, 480), null);
        try {
            ByteArrayOutputStream jpeg = new ByteArrayOutputStream(32768);
            if (!bitmap.compress(Bitmap.CompressFormat.JPEG, 82, jpeg)) throw new IOException("JPEG encode failed");
            response.bytes("image/jpeg", jpeg.toByteArray());
        } finally {
            bitmap.recycle();
        }
    }
}
