# 手机相册 · Phone Album

在 Android 上照常拍照或截屏，Mac 直接 `⌘V`。需要挑图时，在 Finder 或标准打开对话框的个人收藏里选「手机相册」。日常通过手机热点或同一局域网传输，不需要云服务、数据线、无线 ADB 或专门的 Mac 窗口。

[MIT 开源许可](LICENSE) · [从源码安装](#初次部署与更新) · [Android 构建说明](android/README.md)

**安装前请了解**：这是需要自行构建的个人工具。首次安装需要 USB 调试和读取全部照片的权限。配对后 Mac 会自动缓存最近的图片，默认把新拍照和截图写入系统剪贴板。只在自己信任的设备之间配对，不要把配对文件、签名材料或相册内容贴到公开 Issue 中。

## 日常使用

- **即时粘贴**：连接期间，相机和截图目录的新图片自动进入 Mac 本机剪贴板，连续拍摄以最近一张为准。下载及其他相册只同步。传输期间若又在电脑上复制了内容，则保留电脑新内容。启动、休眠恢复和断线重连只同步，不补写历史图片。系统剪贴板也可能被用户的剪贴板管理工具读取。
- **粘贴和原图分开**：两端升级到 1.1 后，手机将相机照片转正并按比例缩小到长边最多 2560 像素（不放大），先发剪贴板副本，再后台同步原图。截图保持原分辨率，传一次用于粘贴和缓存。需要看小字、裁剪或保留原文件时，直接用 Finder 里的原图。
- **挑选图片**：`~/Pictures/手机相册` 首页按名称升序时 `01` 是最新图片，列出最近 30 张。下级「最近图片」「相机」「屏幕截图」「其他相册」是本地原图缓存的多个硬链接视图，不重复占用原图空间。
- **翻阅历史**：「历史相册 → 全部图片 → 年月」按需读取原图。也可按来源选取；同月「缩略图」是独立的低分辨率 JPEG 预览，上传原图请回原图目录。Finder/快速查看本身可能为预览提前打开原图。离线时请直接访问本地目录。
- **控制**：现有 SwiftBar 菜单的「自动剪贴板」可点按切换。「更多设置」中可暂停同步或调整 1/2/5/10 GB 的原图上限（按 GiB 计），默认 1 GiB，另有最多 64 MiB 缩略图缓存。不改变原面板顶栏图标。
- **缓存不是备份**：它由程序管理，随容量、手机删除或图片修改而更新。电脑删除缓存不会回删手机，下一次同步可重新生成。要永久保存或修改，请先复制到工作目录。

## 初次部署与更新

适用 Android 14–16、macOS（实测 Apple Silicon、macOS 27.3）。用 Xcode Command Line Tools、Python 3.9+（优先 Homebrew 3.12）、ADB、OpenJDK、Android SDK 36 构建，无 Gradle 和第三方 Python 包。SDK 布局见 [Android 构建说明](android/README.md)。

```sh
git clone https://github.com/B612-LP/phone-album.git
cd phone-album
# 仅连接一部已授权 USB 调试的手机；按需在手机确认安装，允许所有照片。
python3 install.py phone
python3 install.py mac
~/.local/bin/phone-album status
```

到这里就可以使用 Finder 和 `⌘V` 了。**不需要 SwiftBar**。仓库附带的菜单适配器只适用于作者已有的特定面板，并非通用插件；没有该面板时请使用下文的命令行开关。

```sh
# 可选：只对已有匹配的 SwiftBar 状态面板使用，结构不符会拒绝写入。
python3 menu/install.py --dry-run
python3 install.py menu
```

也可以一次执行 `python3 install.py all`。如果手机系统确认超过等待时间，安装后打开「手机相册」，允许所有照片并开启共享，执行 `python3 install.py pair` 再 `python3 install.py mac`。配对后可关闭 USB 调试。ColorOS 建议允许后台活动和开机自启，不要强行停止；若厂商省电策略终止服务，重新打开手机应用即可。

- **只更新 Mac**：`python3 install.py mac`，更新并重启登录服务。菜单可单独幂等更新。只更新 Android 则执行 `python3 install.py phone`，使用本机原签名。
- **撤销 Mac 集成**：`python3 install.py disable`。停止登录服务并撤销本工具添加的收藏和菜单片段；保留缓存、配对、签名密钥与工具文件。手机端可点「停止共享」。仅移除菜单用 `python3 menu/install.py --remove`。
- **隐私**：原图、索引、签名和配对资料在 Mac 用户本地 `~/.local/share/phone-album/`，不在仓库。SwiftBar 修改前将原面板备份到 `~/.local/state/phone-album/swiftbar-backups/`，卸载只剥离本工具片段。不要分享这些目录。开发版使用 `run-as` 读取配对资料，仅授权可信 ADB 主机。撤销已配对电脑时，停止手机共享并清除应用数据，再重新配对。

## 可选：给 Agent 看手机图片

已配置 Mac 镜像后，可将 [phone-album 技能](skills/phone-album/SKILL.md) 安装为 DSH 用户级技能。无需 MCP，不改手机端。`list` 和 `get` 只依赖 Python 标准库；`preview` 另需 `/usr/bin/python3` 可导入 Pillow。

```sh
# 首次安装，在仓库根目录执行，不覆盖同名技能。
mkdir -p ~/.dsh/skills && mkdir ~/.dsh/skills/phone-album && \
  cp -R skills/phone-album/{SKILL.md,scripts} ~/.dsh/skills/phone-album/
```

例如「去手机相册看看我刚截的那批图，按顺序总结」。技能约定仅按明确请求查阅，优先使用本地缓存，历史图依赖在线挂载。总览图写入本机临时目录。注意：手机同步走局域网，但 Agent 读取的图片会进入当前模型上下文；请按模型提供方的数据政策决定是否使用。

## 诊断

```sh
~/.local/bin/phone-album status            # 只输出状态/计数，不输出图名、网络位置或凭证
~/.local/bin/phone-album open
~/.local/bin/phone-album toggle-clipboard
~/.local/bin/phone-album toggle-sync
~/.local/bin/phone-album capacity 2
launchctl kickstart -k gui/$(id -u)/local.spark.phone-album
```

`state=connected`、`transport=lan` 表示已通过局域网认证；`missing=0` 是配额内原图缓存完成；`history=true` 表示只读历史目录挂载成功。`copied` 是本次 Mac 服务运行期间成功写入的次数。若离线，检查手机共享开关、局域网权限、热点及网络隔离；菜单状态更新可能延迟数秒。系统级收藏接口或 WebDAVFS 在未来 macOS 上若不兼容，可直接进入 `~/Pictures/手机相册` 使用缓存。

`mode=events` 表示使用 1.1 长等待通知，`legacy` 表示兼容旧手机服务。`full_scans` 是建基线和校准次数，`delta_batches` 是收到非空变更的批次数（同图可能多次）。`last_clip` 给出上一次粘贴的类型、下载字节数、排队、传输、写剪贴板及总耗时（毫秒）。从 Mac 收到事件起计，不含相机成像和系统媒体库发布时间。状态空闲时约每分钟写一次，不记录照片名称或图像内容。

## 设计边界

Android 前台服务通过 MediaStore 监听本机主存储中可见、已完成的图片，排除隐藏、待写入和回收站。图片分类按目录和下载标志判断，而非读取聊天数据。Android 提供的原图不重编码，系统可能屏蔽 GPS。相机粘贴副本通过 JPEG 传输，在 Mac 解码成标准 PNG；为降低延迟，快速路径不做 PNG 压缩，2560×1920 在本机剪贴板约占 14 MiB。常规 PNG 截图经校验直接使用，含额外元数据或其他格式的截图按原始分辨率转成 PNG。截图输入超过 256 MiB 或 67108864 像素时不自动粘贴，不会悄悄缩图；单个原图读取上限 512 MiB。

Mac 通过网关和 UDP 发现，先校验证书指纹，再用本地配对令牌进行 HTTPS 只读访问。1.1 使用独立 HTTPS 长等待连接，媒体变化立即返回，空闲时约 45 秒结束一轮并续接。首连、断线重连、游标失效及每 30 分钟校准才重新读完整索引；平时按 ID 合并新增、修改和明确删除，无 ID 的删除可能要等校准。离线探测逐步退避至一分钟，收到 macOS 网络切换通知可提前重连。手机仍为 1.0 时兼容旧轮询和旧版粘贴策略。Mac 本地历史挂载仅在回环地址提供，使用每次启动随机生成的独立凭据；按需取图时部分应用可能显示未打开的预览文件为 0 字节。普通应用可通过系统文件选择器读取，个别自带选择器不显示 Finder 收藏。

## 回归

```sh
bash android/test.sh
bash native/build.sh test
python3 menu/test_install.py -v
PHONE_ALBUM_TEST_MOUNT=1 python3 -m unittest discover -s tests -v
```

上述用例使用模拟数据、临时只读挂载和私有剪贴板。另有可选 `python3 tests/live_capture.py` 需已配对、USB 与热点同时连接，保持同步开启并先关闭正式自动剪贴板。它临时在手机截图目录创建唯一测试 PNG，以私有剪贴板及真实 Finder 目录验证无线传输，校验路径和哈希后仅清理该测试图。结束后手动恢复自动剪贴板。

真机延迟对比可选用 `python3 tests/bench_lan.py --run --model 型号`，型号取自 `adb devices -l` 的 `model:` 后缀。此脚本针对**已安装**的 Mac 版本和已经配对的手机，需要 `/usr/bin/python3` 可导入 Pillow 和 NumPy。测试期间不要拍照、断开或切换设置。它临时关闭正式自动剪贴板，向手机写入合成 JPEG 和 PNG，校验私有板分辨率及正式 Finder 原图，然后删除测试图并恢复设置。默认两路客户端可能争用带宽；加 `--single` 则同时暂停正式同步，改为单实例用临时目录验证原图，结束时恢复。异常中止后请检查开关。时间从测试图 USB 写入完成起算，后续取图只走局域网，不包含相机成像。
