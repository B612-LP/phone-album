package local.spark.album;

import java.io.*;
import java.net.InetAddress;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.*;

/** JVM-only protocol and media policy tests; no phone, SDK runtime or pairing data. */
public final class AlbumTest {
    private static final String AUTH = "Bearer test-only";
    private static final String GET = "GET /state HTTP/1.1\r\n";
    private static final String HEADER = "Authorization: " + AUTH + "\r\n";

    public static void main(String[] args) throws Exception {
        media();
        access();
        persistentRequests();
        responses();
        events();
        System.out.println("PASS: media policy, clip size, event replay/overflow/timeout, network allowlist, authorization, keep-alive and body framing");
    }

    private static void events() throws Exception {
        EventLog log = new EventLog();
        String a = log.checkpoint(log.position(), "v", 11);
        String b = log.checkpoint(log.position(), "v", 11);
        assert !a.equals(b) && a.matches("[A-Za-z0-9_-]+") && b.matches("[A-Za-z0-9_-]+");
        EventLog.Page idle = log.await(a, 1);
        assert !idle.signaled() && !idle.reset("v", 11) && idle.since() == 11;
        assert idle.reset("v", 10) && idle.reset("other", 30);
        assert log.await("unknown", 45000).reset("v", 11);
        assert new EventLog().await(a, 45000).reset("v", 11);
        ExecutorService workers = Executors.newFixedThreadPool(2);
        try {
            Future<EventLog.Page> left = workers.submit(() -> log.await(a, 45000));
            Future<EventLog.Page> right = workers.submit(() -> log.await(b, 45000));
            log.changed(Arrays.asList(100L, 100L), false);
            EventLog.Page first = left.get(2, TimeUnit.SECONDS);
            assert first.signaled() && first.ids.equals(Set.of(100L));
            assert right.get(2, TimeUnit.SECONDS).ids.equals(first.ids);
            // Event during serialization, after the page was captured, survives checkpointing.
            log.changed(Arrays.asList(101L, 102L), true);
            String next = log.checkpoint(first.end, "v", 12);
            EventLog.Page second = log.await(next, 0);
            assert second.ids.equals(Set.of(101L, 102L)) && second.deletes.equals(second.ids);
            assert log.await(a, 0).ids.equals(Set.of(100L, 101L, 102L));
            String beforeBroad = log.checkpoint(second.end, "v", 13);
            log.changed(Collections.emptyList(), false);
            EventLog.Page broad = log.await(beforeBroad, 0);
            assert broad.signaled() && broad.ids.isEmpty() && !broad.reset("v", 14);
            String current = log.checkpoint(broad.end, "v", 14);
            assert !log.await(current, 1).signaled();
            for (int i = 0; i <= EventLog.LIMIT; i++) log.changed(Collections.singleton((long)i), false);
            assert log.await(current, 0).reset("v", 15);
            String stale = log.checkpoint(log.position(), "v", 15);
            for (int i = 0; i < EventLog.LIMIT; i++) log.checkpoint(log.position(), "v", 15);
            assert log.await(stale, 0).reset("v", 15);
            String last = log.checkpoint(log.position(), "v", 16);
            Future<EventLog.Page> waiter = workers.submit(() -> log.await(last, 45000));
            log.close();
            assert waiter.get(2, TimeUnit.SECONDS).reset("v", 16);
        } finally {
            workers.shutdownNow();
        }
    }

    private static void media() {
        assert Arrays.equals(Photo.clipSize(4096, 3072), new int[] {2560, 1920});
        assert Arrays.equals(Photo.clipSize(3072, 4096), new int[] {1920, 2560});
        assert Arrays.equals(Photo.clipSize(960, 640), new int[] {960, 640});
        assert Arrays.equals(Photo.clipSize(1, 99999), new int[] {1, 2560});
        assert Photo.visible("DCIM/Camera/", "picture.jpg");
        assert !Photo.visible("DCIM/.thumbnails/", "picture.jpg");
        assert !Photo.visible(".trash/DCIM/", "picture.jpg");
        assert !Photo.visible("DCIM/Camera/", ".hidden.jpg");
        assert !Photo.visible(null, "picture.jpg");
        assert !Photo.visible("DCIM/", null);
        assert Photo.kind("DCIM/Camera/", false).equals("camera");
        assert Photo.kind("DCIM/Camera/", true).equals("other");
        assert Photo.kind("Pictures/Screenshots/", false).equals("screenshot");
        assert Photo.kind("dcim/截屏/", false).equals("screenshot");
        assert Photo.kind("Download/DCIM/Camera/", false).equals("other");
        assert Photo.kind("Downloads/Screenshots/", false).equals("other");
        assert Photo.id("1") == 1;
        assert Photo.id(Long.toString(Long.MAX_VALUE)) == Long.MAX_VALUE;
        for (String id : new String[] {"", "0", "00", "01", "-1", "+1", "１２", "../12", "42/",
                "3?a", " 1", "%31", "9223372036854775808", "10000000000000000000"}) {
            assert Photo.id(id) < 0 : id;
        }
    }

    private static void access() throws Exception {
        for (String ip : new String[] {"127.0.0.1", "10.5.6.1", "192.168.2.3", "172.16.1.2", "172.31.0.1"}) {
            assert AlbumServer.allowed(InetAddress.getByName(ip)) : ip;
        }
        for (String ip : new String[] {"::1", "0.0.0.0", "172.15.0.1", "172.32.1.2", "1.1.1.1", "169.254.2.1"}) {
            assert !AlbumServer.allowed(InetAddress.getByName(ip)) : ip;
        }
        for (String invalid : new String[] {GET + "\r\n", GET + "Host: localhost\r\n\r\n",
                GET + HEADER.replace("only", "fail") + "\r\n", GET + HEADER + HEADER + "\r\n",
                GET + HEADER + "Content-Length: 12\r\n\r\n", GET + HEADER + "Transfer-Encoding: chunked\r\n\r\n",
                "POST /state HTTP/1.1\r\n" + HEADER + "\r\n", GET + HEADER + "x: " + "x".repeat(8192) + "\r\n\r\n",
                GET + HEADER, GET + " Authorization: " + AUTH + "\r\n\r\n"}) {
            assert parse(request(invalid)) == null;
        }
    }

    private static ByteArrayInputStream request(String raw) {
        return new ByteArrayInputStream(raw.getBytes(StandardCharsets.US_ASCII));
    }

    private static AlbumServer.Request parse(InputStream in) throws IOException {
        return AlbumServer.parse(in, in.read(), new byte[8192], AUTH.getBytes(StandardCharsets.US_ASCII));
    }

    private static void persistentRequests() throws IOException {
        InputStream raw = request(GET + HEADER + "\r\nGET /images HTTP/1.1\r\nconnection: close\r\n" + HEADER + "\r\n");
        AlbumServer.Request first = parse(raw), second = parse(raw);
        assert first.keepAlive && first.path.equals("/state");
        assert !second.keepAlive && second.path.equals("/images");
        assert raw.read() == -1;
    }

    private static void responses() throws IOException {
        ByteArrayOutputStream data = new ByteArrayOutputStream();
        AlbumServer.Response response = new AlbumServer.Response(data, true);
        response.json("[\"相册\"]");
        String content = data.toString(StandardCharsets.UTF_8);
        assert content.contains("Content-Length: 10\r\n");
        assert content.endsWith("\r\n\r\n[\"相册\"]");
        assert content.contains("Connection: keep-alive\r\n");
        data.reset();
        new AlbumServer.Response(data, false).file("image/jpeg", request("sample"), -1);
        content = data.toString(StandardCharsets.US_ASCII);
        assert content.contains("Transfer-Encoding: chunked\r\n");
        assert content.endsWith("\r\n\r\n6\r\nsample\r\n0\r\n\r\n");
        data.reset();
        byte[] large = new byte[200000];
        Arrays.fill(large, (byte) 77);
        new AlbumServer.Response(data, false).file("image/jpeg", new ByteArrayInputStream(large), large.length);
        content = data.toString(StandardCharsets.US_ASCII);
        assert content.contains("Content-Length: 200000\r\n");
        assert content.endsWith("\r\n\r\n" + "M".repeat(200000));
        try {
            new AlbumServer.Response(data, false).file("image/jpeg", request("tiny"), 100);
            throw new AssertionError("A short read must abort keep-alive");
        } catch (EOFException expected) {}
    }
}
