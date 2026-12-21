package local.spark.album;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Gravity;
import android.view.ViewGroup;
import android.widget.*;

public final class MainActivity extends Activity {
    private TextView state;
    private Button action;
    private final Runnable refresh = new Runnable() {
        @Override public void run() {
            boolean permitted = AlbumService.permitted(MainActivity.this);
            boolean enabled = AlbumService.enabled(MainActivity.this);
            state.setText(!permitted ? "请允许访问所有照片" : enabled ? AlbumService.status : "共享已关闭");
            action.setText(!permitted ? "授予照片权限" : enabled ? "停止共享" : "开启共享");
            state.postDelayed(this, 1200);
        }
    };

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setGravity(Gravity.CENTER_VERTICAL);
        int pad = (int) (getResources().getDisplayMetrics().density * 28);
        layout.setPadding(pad, pad * 2, pad, pad * 2);
        scroll.addView(layout);
        text(layout, "手机相册", 32, 0xfff0fcf9);
        state = text(layout, "", 21, 0xff88ddcc);
        text(layout, "允许已配对的 Mac 通过本地网络读取照片和截图。照片不会被修改或删除。\n\n开启后，手机重启时会尝试恢复共享。停止后不再自动启动。", 16, 0xffced8d7);
        action = new Button(this);
        action.setOnClickListener(v -> {
            if (!AlbumService.permitted(this)) {
                requestAccess();
            } else if (AlbumService.enabled(this)) {
                AlbumService.enable(this, false);
                stopService(new Intent(this, AlbumService.class));
            } else {
                AlbumService.enable(this, true);
                AlbumService.startIfEnabled(this);
            }
            state.removeCallbacks(refresh);
            refresh.run();
        });
        layout.addView(action);
        Button settings = new Button(this, null, android.R.attr.borderlessButtonStyle);
        settings.setText("应用权限与后台设置");
        settings.setOnClickListener(v -> startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                Uri.parse("package:" + getPackageName()))));
        layout.addView(settings);
        setContentView(scroll);
        if (saved == null && AlbumService.enabled(this) && !AlbumService.permitted(this)) requestAccess();
    }

    private TextView text(ViewGroup parent, String label, int size, int color) {
        TextView v = new TextView(this);
        v.setText(label);
        v.setTextColor(color);
        v.setTextSize(size);
        v.setLineSpacing(0, 1.2f);
        v.setPadding(0, 0, 0, (int)(getResources().getDisplayMetrics().density * 20));
        parent.addView(v);
        return v;
    }

    private void requestAccess() {
        requestPermissions(new String[] {Manifest.permission.READ_MEDIA_IMAGES,
                Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED, Manifest.permission.POST_NOTIFICATIONS}, 1);
    }

    @Override protected void onResume() {
        super.onResume();
        AlbumService.startIfEnabled(this);
        refresh.run();
    }
    @Override protected void onPause() {
        state.removeCallbacks(refresh);
        super.onPause();
    }
}
