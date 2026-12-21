package local.spark.album;

import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Set;
import java.util.concurrent.*;
import javax.net.ssl.*;

/** Small HTTP/1.1 subset: no request bodies, ranges, redirects or filesystem paths. */
final class AlbumServer implements Closeable {
    static final int HTTPS = 47931, UDP = 47932;
    private static final byte[] QUESTION = ascii("spark-album-v1?");
    private static final byte[] ANSWER = ascii("spark-album-v1!");
    private static final int REQUEST_LIMIT = 256;
    private static final int IDLE_MS = 90000;
    private final byte[] authorization;
    private final Routes routes;
    private final SSLServerSocket https;
    private final DatagramSocket udp;
    private final Set<Socket> active = ConcurrentHashMap.newKeySet();
    private final ExecutorService workers = new ThreadPoolExecutor(0, 8, 30, TimeUnit.SECONDS,
            new SynchronousQueue<>());
    private final ScheduledThreadPoolExecutor timer = new ScheduledThreadPoolExecutor(1);
    private volatile boolean closed;

    interface Routes {
        void serve(String path, Response response) throws IOException;
    }

    AlbumServer(SSLContext tls, String token, Routes routes) throws IOException {
        this.routes = routes;
        authorization = ascii("Bearer " + token);
        timer.setRemoveOnCancelPolicy(true);
        InetAddress any = InetAddress.getByAddress(new byte[4]);
        https = (SSLServerSocket) tls.getServerSocketFactory().createServerSocket();
        try {
            https.setEnabledProtocols(new String[] {"TLSv1.3", "TLSv1.2"});
            https.setReuseAddress(true);
            https.bind(new InetSocketAddress(any, HTTPS), 8);
            udp = new DatagramSocket(new InetSocketAddress(any, UDP));
        } catch (IOException | RuntimeException ex) {
            https.close();
            throw ex;
        }
    }

    void listen() throws IOException {
        new Thread(this::discover, "album-discovery").start();
        while (!closed) {
            SSLSocket socket = (SSLSocket) https.accept();
            if (!allowed(socket.getInetAddress())) {
                disconnect(socket);
                continue;
            }
            active.add(socket);
            try {
                workers.execute(() -> handle(socket));
            } catch (RejectedExecutionException full) {
                active.remove(socket);
                disconnect(socket);
            }
        }
    }

    @Override public void close() {
        closed = true;
        udp.close();
        try { https.close(); } catch (IOException ignored) {}
        workers.shutdownNow();
        for (Socket socket : active) disconnect(socket);
        timer.shutdownNow();
    }

    static boolean allowed(InetAddress addr) {
        return addr instanceof Inet4Address && (addr.isLoopbackAddress() || addr.isSiteLocalAddress());
    }

    private void discover() {
        // One extra byte prevents accepting a correct prefix of a larger datagram.
        byte[] buf = new byte[QUESTION.length + 1];
        DatagramPacket packet = new DatagramPacket(buf, buf.length);
        while (!closed) {
            try {
                packet.setLength(buf.length);
                udp.receive(packet);
                if (!allowed(packet.getAddress()) || packet.getLength() != QUESTION.length) continue;
                boolean exact = true;
                for (int i = 0; i < QUESTION.length; ++i) exact &= buf[i] == QUESTION[i];
                if (exact) udp.send(new DatagramPacket(ANSWER, ANSWER.length, packet.getSocketAddress()));
            } catch (IOException e) {
                if (udp.isClosed()) return;
            }
        }
    }

    private static void disconnect(Socket socket) {
        try { socket.close(); } catch (IOException ignored) {}
    }

    private void handle(SSLSocket socket) {
        ScheduledFuture<?> expiry = null;
        try {
            socket.setSoTimeout(8000);
            socket.setTcpNoDelay(true);
            expiry = timer.schedule(() -> disconnect(socket), 10, TimeUnit.SECONDS);
            socket.startHandshake();
            BufferedInputStream in = new BufferedInputStream(socket.getInputStream());
            BufferedOutputStream out = new BufferedOutputStream(socket.getOutputStream(), 32768);
            byte[] headers = new byte[8192];
            for (int n = 1; n <= REQUEST_LIMIT && !closed; ++n) {
                expiry.cancel(false);
                socket.setSoTimeout(n == 1 ? 8000 : IDLE_MS);
                int first = in.read();
                if (first < 0) return;
                expiry = timer.schedule(() -> disconnect(socket), 10, TimeUnit.SECONDS);
                socket.setSoTimeout(8000);
                Request request = parse(in, first, headers, authorization);
                if (request == null) {
                    new Response(out, false).error("401 Unauthorized");
                    out.flush();
                    return;
                }
                expiry.cancel(false);
                expiry = timer.schedule(() -> disconnect(socket), 120, TimeUnit.SECONDS);
                Response response = new Response(out, request.keepAlive && n < REQUEST_LIMIT);
                try {
                    routes.serve(request.path, response);
                } catch (IOException | RuntimeException ex) {
                    // Never append an error to an incomplete response or reuse its connection.
                    if (response.sent) return;
                    response.keepAlive = false;
                    response.error("503 Service Unavailable");
                }
                out.flush();
                if (!response.keepAlive) return;
            }
        } catch (IOException | RejectedExecutionException ignored) {
            // A malformed handshake, idle peer or interrupted transfer affects just this socket.
        } finally {
            if (expiry != null) expiry.cancel(false);
            active.remove(socket);
            disconnect(socket);
        }
    }

    static final class Request {
        final String path;
        final boolean keepAlive;
        Request(String path, boolean keepAlive) { this.path = path; this.keepAlive = keepAlive; }
    }

    static Request parse(InputStream in, int first, byte[] buf, byte[] auth) throws IOException {
        int n = 0;
        int c = first;
        while (true) {
            if (n == buf.length || c == -1 || c > 126 || (c < 32 && c != '\r' && c != '\n')) return null;
            buf[n++] = (byte) c;
            if (n >= 4 && buf[n-4] == '\r' && buf[n-3] == '\n' && buf[n-2] == '\r' && c == '\n') break;
            c = in.read();
        }
        String[] lines = new String(buf, 0, n, StandardCharsets.US_ASCII).split("\r\n");
        if (lines.length < 2 || lines.length > 64) return null;
        String[] req = lines[0].split(" ", -1);
        if (req.length != 3 || !req[0].equals("GET") || !req[1].startsWith("/")) return null;
        boolean keepAlive = req[2].equals("HTTP/1.1");
        if (!keepAlive && !req[2].equals("HTTP/1.0")) return null;
        boolean authorized = false;
        for (int i = 1; i < lines.length; ++i) {
            String line = lines[i];
            int colon = line.indexOf(':');
            if (colon <= 0 || line.indexOf('\r') >= 0 || line.indexOf('\n') >= 0) return null;
            String name = line.substring(0, colon);
            if (!name.equals(name.trim())) return null;
            String value = line.substring(colon + 1).trim();
            if (name.equalsIgnoreCase("Authorization")) {
                if (authorized || !MessageDigest.isEqual(auth, ascii(value))) return null;
                authorized = true;
            } else if (name.equalsIgnoreCase("Transfer-Encoding") ||
                    (name.equalsIgnoreCase("Content-Length") && !value.equals("0"))) {
                return null;
            } else if (name.equalsIgnoreCase("Connection") && !value.equalsIgnoreCase("keep-alive")) {
                keepAlive = false;
            }
        }
        return authorized ? new Request(req[1], keepAlive) : null;
    }

    private static byte[] ascii(String s) { return s.getBytes(StandardCharsets.US_ASCII); }

    static final class Response {
        private final OutputStream out;
        private boolean keepAlive, sent;
        Response(OutputStream out, boolean keepAlive) { this.out = out; this.keepAlive = keepAlive; }

        private void headers(String status, String mime, long size) throws IOException {
            sent = true;
            out.write(ascii("HTTP/1.1 " + status + "\r\nContent-Type: " + mime + "\r\n" +
                    (size >= 0 ? "Content-Length: " + size : "Transfer-Encoding: chunked") +
                    "\r\nCache-Control: private, no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: " +
                    (keepAlive ? "keep-alive" : "close") + "\r\n\r\n"));
        }

        void error(String status) throws IOException { headers(status, "text/plain", 0); }
        void json(String json) throws IOException {
            bytes("application/json", json.getBytes(StandardCharsets.UTF_8));
        }
        void bytes(String mime, byte[] data) throws IOException {
            headers("200 OK", mime, data.length);
            out.write(data);
        }
        void file(String mime, InputStream input, long size) throws IOException {
            byte[] buf = new byte[65536];
            if (size < 0) {
                OutputStream chunks = chunks(mime);
                int n;
                while ((n = input.read(buf)) != -1) chunks.write(buf, 0, n);
                chunks.close();
                return;
            }
            headers("200 OK", mime, size);
            while (size > 0) {
                int n = input.read(buf, 0, (int) Math.min(size, buf.length));
                if (n < 0) throw new EOFException();
                out.write(buf, 0, n);
                size -= n;
            }
        }
        // Caller closes only after successful serialization. A failed response is truncated.
        OutputStream chunks(String mime) throws IOException {
            headers("200 OK", mime, -1);
            return new OutputStream() {
                @Override public void write(int b) throws IOException { write(new byte[] {(byte) b}, 0, 1); }
                @Override public void write(byte[] data, int off, int n) throws IOException {
                    if (n == 0) return;
                    out.write(ascii(Integer.toHexString(n) + "\r\n"));
                    out.write(data, off, n);
                    out.write(ascii("\r\n"));
                }
                @Override public void close() throws IOException { out.write(ascii("0\r\n\r\n")); }
            };
        }
    }
}
