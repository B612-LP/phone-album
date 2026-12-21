# 手机相册 · Android 端

用于自己的 Android 14–16 手机和已配对 Mac。无 Gradle、无第三方运行库；原生前台服务，不发送图片到云端。启动时需允许访问**所有照片**；系统的“仅部分照片”授权不会启动共享。通知为低重要性，通知栏或应用内可停止。停止后即使重启也不会自动开启，需在应用中重新开启。

## 构建和本地测试

```sh
./test.sh
./build.sh
```

- `test.sh` 只用 JDK 测试访问策略、请求解析、鉴权、响应和持久连接，不访问手机。
- 默认用 `/opt/homebrew/opt/openjdk`，可通过 `ALBUM_JDK` 覆盖。`ALBUM_SDK` 默认为 `~/.cache/phone-album-sdk`，其下直接解压 Android Build Tools 36 和 Platform 36。也可单独设 `ALBUM_TOOLS`（包含 `aapt2`、`d8` 等的目录）、`ALBUM_PLATFORM`（完整 `android.jar` 路径）。
- 生成并验证 `build/album.apk`，签名私钥和随机密码**只**保存在本机 `~/.local/share/phone-album/`。不要提交、分享或丢弃；更新已安装的 APK 须复用同一签名。

## 配对与访问边界

- 包名 `local.spark.album`，入口 `.MainActivity`。这是个人 USB 配对版，特意启用了 `debuggable` 供已授权的 ADB 电脑通过 `run-as` 读取应用内 `files/pair.json`。**仅授权可信设备**，配对后应关闭不需要的调试入口。不要打印、提交或上传配对数据。
- 首次启动时生成 AndroidKeyStore 的 P-256 证书和随机 256 位令牌。Mac 在发送任何 HTTP 请求前须校验证书 DER 的 SHA-256 指纹，然后在每个请求带 `Authorization: Bearer <token>`。两项配对数据均为小写十六进制。若需彻底吊销旧电脑，停止共享、清除应用数据并重新配对。
- 只接受 IPv4 回环和 RFC 1918 私有地址。UDP `47932` 对完整的 `spark-album-v1?` 单播回复 `spark-album-v1!`，不包含凭据。HTTPS `47931` 使用 TLS 1.2/1.3；每条连接最多 256 个 GET，已认证后空闲超时 90 秒。网络隔离、防火墙、系统休眠或厂商的后台限制都可能影响连接。
- `GET /state`：`generation` 为不透明字符串，`now` 为 Unix 毫秒。MediaStore 通知即时改变标记，另在查询时每 3 秒最多校准一次数据库版本和代数。标记改变不保证有新照片，需对比清单。
- `GET /images`：分块 JSON 数组，含 `id/name/album/kind/added/taken/size/modified/mime/owner`。`added`、`modified` 为 Unix 秒；`taken` 为 Unix 毫秒或 0；`owner` 可能因系统包可见性限制而为空。`kind` 根据下载标记和相对目录归类为 `camera`、`screenshot`、`other`。
- `GET /file/<id>` 读取系统提供的原图，不重编码、不申请照片定位权限；系统可能遮蔽 GPS。`GET /thumb/<id>` 返回 JPEG 预览。列表和两种读取均只使用主外部存储的 MediaStore 图片集合，排除待写入、回收站、隐藏和空文件。不能按路径访问。
- 系统可能因强行停止、低电量策略或厂商后台管控而禁止开机恢复。此时手动打开应用；无需在后台定时唤醒手机。
