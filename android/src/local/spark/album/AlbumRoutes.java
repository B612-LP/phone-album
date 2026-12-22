package local.spark.album;

import android.content.*;
import android.database.ContentObserver;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.graphics.ColorSpace;
import android.graphics.ImageDecoder;
import android.net.Uri;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.provider.MediaStore;
import android.provider.MediaStore.MediaColumns;
import android.util.JsonWriter;
import android.util.Size;
import org.json.JSONObject;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.Semaphore;

final class AlbumRoutes implements AlbumServer.Routes, Closeable {
    private static final String VOLUME = MediaStore.VOLUME_EXTERNAL_PRIMARY;
    private static final Uri IMAGES = MediaStore.Images.Media.getContentUri(VOLUME);
    private static final String VISIBLE = MediaColumns.IS_PENDING + "=0 AND " + MediaColumns.IS_TRASHED +
            "=0 AND " + MediaColumns.SIZE + ">0 AND " + MediaColumns.MIME_TYPE + " LIKE 'image/%'";
    private static final String[] COLUMNS = {
            MediaColumns._ID, MediaColumns.DISPLAY_NAME, MediaColumns.RELATIVE_PATH,
            MediaColumns.BUCKET_DISPLAY_NAME, MediaColumns.DATE_ADDED, MediaColumns.DATE_TAKEN,
            MediaColumns.SIZE, MediaColumns.DATE_MODIFIED, MediaColumns.MIME_TYPE,
            MediaColumns.IS_DOWNLOAD, MediaColumns.OWNER_PACKAGE_NAME,
            MediaColumns.IS_PENDING, MediaColumns.IS_TRASHED
    };
    private final Context context;
    private final ContentResolver resolver;
    private final Semaphore scans = new Semaphore(1), thumbnails = new Semaphore(2);
    private final Semaphore waits = new Semaphore(4), clips = new Semaphore(1);
    private final EventLog log = new EventLog();
    private final ContentObserver observer = new ContentObserver(null) {
        @Override public void onChange(boolean selfChange) { changed(Collections.emptyList(), 0); }
        @Override public void onChange(boolean selfChange, Uri uri) { changed(Collections.singleton(uri), 0); }
        @Override public void onChange(boolean selfChange, Uri uri, int flags) {
            changed(Collections.singleton(uri), flags);
        }
        @Override public void onChange(boolean selfChange, Collection<Uri> uris, int flags) {
            changed(uris, flags);
        }
        private void changed(Collection<Uri> uris, int flags) {
            Set<Long> ids = new LinkedHashSet<>();
            for (Uri uri : uris) {
                if (uri == null || !MediaStore.AUTHORITY.equals(uri.getAuthority())) continue;
                List<String> parts = uri.getPathSegments();
                if (parts.size() != 4 || !(VOLUME.equals(parts.get(0)) || "external".equals(parts.get(0)))
                        || !"images".equals(parts.get(1)) || !"media".equals(parts.get(2))) continue;
                long id = Photo.id(parts.get(3));
                if (id > 0) ids.add(id);
                if (ids.size() > EventLog.LIMIT) break;
            }
            log.changed(ids, (flags & ContentResolver.NOTIFY_DELETE) != 0);
        }
    };

    AlbumRoutes(Context context) {
        this.context = context;
        resolver = context.getContentResolver();
        resolver.registerContentObserver(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, true, observer);
        resolver.registerContentObserver(IMAGES, true, observer);
    }

    @Override public void close() {
        log.close();
        resolver.unregisterContentObserver(observer);
    }

    private String state() {
        long seq = log.position();
        String version = MediaStore.getVersion(context, VOLUME);
        long generation = MediaStore.getGeneration(context, VOLUME);
        String cursor = log.checkpoint(seq, version, generation);
        return "{\"generation\":" + JSONObject.quote(version + ":" + generation + ":" + seq)
                + ",\"cursor\":" + JSONObject.quote(cursor) + ",\"now\":" + System.currentTimeMillis() + "}";
    }

    @Override public void serve(String path, AlbumServer.Response response) throws IOException {
        if (path.equals("/state")) {
            response.json(state());
        } else if (path.startsWith("/events/")) {
            if (!waits.tryAcquire()) { response.error("503 Service Unavailable"); return; }
            try { events(path.substring(8), response); }
            catch (InterruptedException e) { Thread.currentThread().interrupt(); throw new InterruptedIOException(); }
            finally { waits.release(); }
        } else if (path.equals("/ping")) {
            response.json("{\"ok\":true}");
        } else if (path.equals("/images")) {
            if (!scans.tryAcquire()) { response.error("503 Service Unavailable"); return; }
            try { list(response); } finally { scans.release(); }
        } else if (path.startsWith("/file/") || path.startsWith("/thumb/") || path.startsWith("/clip/")) {
            boolean thumbnail = path.startsWith("/thumb/"), clip = path.startsWith("/clip/");
            long id = Photo.id(path.substring(thumbnail ? 7 : 6));
            String mime = id < 0 ? null : visibleMime(id, clip);
            if (mime == null) { response.error("404 Not Found"); return; }
            Uri uri = ContentUris.withAppendedId(IMAGES, id);
            try {
                if (thumbnail || clip) {
                    Semaphore gate = clip ? clips : thumbnails;
                    if (!gate.tryAcquire()) { response.error("503 Service Unavailable"); return; }
                    try { jpeg(uri, clip, response); } finally { gate.release(); }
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
    private static String kind(Cursor c) { return Photo.kind(c.getString(2), c.getInt(9) != 0); }

    private String visibleMime(long id, boolean cameraOnly) throws IOException {
        try (Cursor c = query(" AND " + MediaColumns._ID + "=?", new String[] {Long.toString(id)}, null)) {
            return c.moveToFirst() && visible(c) && (!cameraOnly || "camera".equals(kind(c))) ? c.getString(8) : null;
        }
    }

    private static void row(JsonWriter json, Cursor c) throws IOException {
        json.beginObject().name("id").value(c.getLong(0)).name("name").value(c.getString(1))
                .name("album").value(text(c, 3)).name("kind").value(kind(c))
                .name("added").value(c.getLong(4)).name("taken").value(c.isNull(5) ? 0L : c.getLong(5))
                .name("size").value(c.getLong(6)).name("modified").value(c.getLong(7))
                .name("mime").value(text(c, 8)).name("owner").value(text(c, 10)).endObject();
    }

    private void list(AlbumServer.Response response) throws IOException {
        try (Cursor c = query("", null, MediaColumns.DATE_ADDED + " DESC, " + MediaColumns._ID + " DESC")) {
            JsonWriter json = new JsonWriter(new BufferedWriter(new OutputStreamWriter(
                    response.chunks("application/json"), StandardCharsets.UTF_8), 16384));
            json.beginArray();
            while (c.moveToNext()) if (visible(c)) row(json, c);
            json.endArray();
            json.close();
        }
    }

    private Cursor delta(EventLog.Page page) throws IOException {
        // An ID notification can arrive after publication even if the provider reuses
        // the generation from the pending insert. Broad notifications use generation.
        String where = MediaColumns.GENERATION_ADDED + ">? OR " + MediaColumns.GENERATION_MODIFIED + ">?";
        List<String> args = new ArrayList<>();
        args.add(Long.toString(page.since()));
        args.add(Long.toString(page.since()));
        if (!page.ids.isEmpty()) {
            where += " OR " + MediaColumns._ID + " IN (" + String.join(",", Collections.nCopies(page.ids.size(), "?")) + ")";
            for (long id : page.ids) args.add(Long.toString(id));
        }
        Bundle options = new Bundle();
        options.putString(ContentResolver.QUERY_ARG_SQL_SELECTION, "(" + where + ")");
        options.putStringArray(ContentResolver.QUERY_ARG_SQL_SELECTION_ARGS, args.toArray(new String[0]));
        options.putInt(ContentResolver.QUERY_ARG_LIMIT, EventLog.LIMIT + 1);
        options.putInt(MediaStore.QUERY_ARG_MATCH_TRASHED, MediaStore.MATCH_INCLUDE);
        options.putInt(MediaStore.QUERY_ARG_MATCH_PENDING, MediaStore.MATCH_INCLUDE);
        Cursor rows = resolver.query(IMAGES, COLUMNS, options, null);
        if (rows == null) throw new IOException("MediaStore unavailable");
        return rows;
    }

    private void events(String token, AlbumServer.Response response) throws IOException, InterruptedException {
        EventLog.Page page = log.await(token, 45000);
        // Take the checkpoint BEFORE querying. A publication during the scan is
        // replayed in the next page, not silently skipped by advancing too far.
        String version = MediaStore.getVersion(context, VOLUME);
        long generation = MediaStore.getGeneration(context, VOLUME);
        boolean reset = page.reset(version, generation);
        Set<Long> removed = new LinkedHashSet<>(page.deletes);
        StringWriter buffer = new StringWriter();
        JsonWriter json = new JsonWriter(buffer);
        json.beginObject().name("rows").beginArray();
        if (!reset && (page.signaled() || generation > page.since())) {
            try (Cursor c = delta(page)) {
                reset = c.getCount() > EventLog.LIMIT;
                while (!reset && c.moveToNext()) {
                    long id = c.getLong(0);
                    removed.remove(id);
                    if (c.getInt(11) != 0 || c.getLong(6) <= 0) continue;
                    if (c.getInt(12) != 0) {
                        if (page.ids.contains(id)) removed.add(id);
                    } else if (visible(c) && text(c, 8).startsWith("image/")) {
                        row(json, c);
                    }
                }
            }
        }
        json.endArray().name("removed").beginArray();
        if (!reset) for (long id : removed) json.value(id);
        json.endArray().name("reset").value(reset)
                .name("cursor").value(log.checkpoint(page.end, version, generation))
                .name("now").value(System.currentTimeMillis()).endObject();
        json.close();
        response.json(buffer.toString());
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

    private Bitmap decodeClip(Uri uri) throws IOException {
        // ImageDecoder applies EXIF orientation and decodes directly to the target
        // size. Re-encoding sRGB pixels avoids carrying GPS or the original EXIF.
        return ImageDecoder.decodeBitmap(ImageDecoder.createSource(resolver, uri), (decoder, info, source) -> {
            Size size = info.getSize();
            int[] target = Photo.clipSize(size.getWidth(), size.getHeight());
            decoder.setAllocator(ImageDecoder.ALLOCATOR_SOFTWARE);
            decoder.setTargetColorSpace(ColorSpace.get(ColorSpace.Named.SRGB));
            decoder.setTargetSize(target[0], target[1]);
        });
    }

    private void jpeg(Uri uri, boolean clip, AlbumServer.Response response) throws IOException {
        Bitmap bitmap = clip ? decodeClip(uri) : resolver.loadThumbnail(uri, new Size(480, 480), null);
        try {
            ByteArrayOutputStream jpeg = new ByteArrayOutputStream(clip ? 524288 : 32768);
            if (!bitmap.compress(Bitmap.CompressFormat.JPEG, clip ? 92 : 82, jpeg)) throw new IOException("JPEG encode failed");
            response.bytes("image/jpeg", jpeg.toByteArray());
        } finally {
            bitmap.recycle();
        }
    }
}
