package local.spark.album;

import android.Manifest;
import android.app.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.os.IBinder;
import android.util.Log;

public final class AlbumService extends Service {
    private static final String CHANNEL = "album", STOP = "local.spark.album.STOP";
    private static final int FLAGS = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;
    static volatile String status = "已停止";
    private volatile AlbumServer server;
    private volatile boolean stopping;
    private Thread worker;

    static boolean permitted(Context c) {
        return c.checkSelfPermission(Manifest.permission.READ_MEDIA_IMAGES) == PackageManager.PERMISSION_GRANTED;
    }

    static boolean enabled(Context c) {
        return c.getSharedPreferences("settings", MODE_PRIVATE).getBoolean("enabled", true);
    }

    static void enable(Context c, boolean on) {
        c.getSharedPreferences("settings", MODE_PRIVATE).edit().putBoolean("enabled", on).apply();
    }

    static void startIfEnabled(Context c) {
        if (!enabled(c) || !permitted(c)) return;
        try {
            c.startForegroundService(new Intent(c, AlbumService.class));
        } catch (IllegalStateException | SecurityException e) {
            status = "系统限制了后台启动，请重新打开应用";
            Log.w("PhoneAlbum", "Foreground start blocked", e);
        }
    }

    private Notification notification() {
        NotificationChannel channel = new NotificationChannel(CHANNEL, "相册连接", NotificationManager.IMPORTANCE_LOW);
        channel.setShowBadge(false);
        channel.setSound(null, null);
        getSystemService(NotificationManager.class).createNotificationChannel(channel);
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), FLAGS);
        PendingIntent stop = PendingIntent.getService(this, 1, new Intent(this, AlbumService.class).setAction(STOP), FLAGS);
        return new Notification.Builder(this, CHANNEL).setContentTitle("手机相册 · 只读共享")
                .setContentText("仅限已配对的电脑，点按管理").setSmallIcon(R.drawable.status)
                .setOnlyAlertOnce(true).setOngoing(true).setContentIntent(open)
                .setVisibility(Notification.VISIBILITY_PRIVATE).setCategory(Notification.CATEGORY_SERVICE)
                .addAction(new Notification.Action.Builder(null, "停止共享", stop).build()).build();
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && STOP.equals(intent.getAction())) enable(this, false);
        if (!enabled(this) || !permitted(this)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (worker == null) {
            status = "正在启动…";
            startForeground(1, notification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE);
            worker = new Thread(this::runServer, "phone-album");
            worker.start();
        }
        return START_STICKY;
    }

    private void runServer() {
        while (!stopping && permitted(this) && enabled(this)) {
            try {
                Identity id = Identity.load(this);
                try (AlbumRoutes routes = new AlbumRoutes(this);
                     AlbumServer current = new AlbumServer(id.tls, id.token, routes)) {
                    server = current;
                    if (stopping) return;
                    status = "只读共享已开启";
                    current.listen();
                }
            } catch (Exception e) {
                if (stopping) return;
                status = "启动失败，稍后自动重试";
                Log.w("PhoneAlbum", "Listener unavailable", e);
                try { Thread.sleep(10000); } catch (InterruptedException stopped) { return; }
            } finally {
                server = null;
            }
        }
        if (!stopping) stopSelf();
    }

    @Override public void onDestroy() {
        stopping = true;
        status = "已停止";
        if (worker != null) worker.interrupt();
        AlbumServer current = server;
        if (current != null) new Thread(current::close, "album-stop").start();
        super.onDestroy();
    }

    @Override public IBinder onBind(Intent intent) { return null; }
}
