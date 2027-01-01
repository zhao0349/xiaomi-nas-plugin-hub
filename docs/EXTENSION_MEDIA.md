# 第三方插件播放本地原片

这项能力面向已签名、带 Python 后端的 `unix-http` 第三方插件，目前已完成离线联调，仍待在 RP05 与实体终端上完成实机验证。它允许播放器按 `Range` 请求按需读取机主授权目录内已经写完的 MP4 和 MOV 文件。Hub 会保持原片字节不变，不进行转码；具体视频编码、音轨和 HDR 是否正常显示，仍取决于客户端 WebView 与设备本身的能力。

## 从合成测试片开始

请使用包含 `media` 模板的 SDK `1.6.5` 及配套的 Hub `1.6.2`。在开发目录中执行以下命令初始化示例项目、生成签名密钥并打包；如果已经有长期签名密钥，跳过 `keygen` 并在 `pack` 时沿用同一把私钥即可。请把示例仓库地址、数字 ID 和端口替换成自己的值。

在对应 SDK 和 Hub 版本正式发布前，请使用包含本功能的源码提交，按[获取 SDK 中的源码构建方式](EXTENSION_DEVELOPMENT.md#获取-sdk)生成测试用 SDK，并搭配包含本功能的 Hub 构建版本进行离线联调。

```sh
python ./xmhub-plugin.pyz init ./sample-player --template media --id sample-player --plugin-id 59016 --port 19886 --author Developer --source https://github.com/example/sample-player
python ./xmhub-plugin.pyz keygen --private ./author.pem --public ./author.pub
python ./xmhub-plugin.pyz pack ./sample-player --key ./author.pem --out ./dist
```

私钥必须保存在插件项目目录之外。按[开发指南](EXTENSION_DEVELOPMENT.md)发布软件源或手动安装签名包，并在安装时核对发布者指纹。开发机上的 `dev` 命令可以预览界面和加载 `/xmhub-media.js`，但不会模拟 NAS 登录、目录授权和原片读取；未签名开发包也不具备原片播放权限。

1. 用下面的 FFmpeg 命令生成 `sample.mp4` 或 `sample.mov`，放入机主 `data` 目录下新建的 `MediaTest` 文件夹。可以只放其中一份，也可以同时放入两份做对照。
2. 登录独立的 Hub 局域网 HTTPS 面板，打开示例插件并点击「管理原片目录授权」，填入 `MediaTest` 后保存。每款插件同一时间只能授权一个目录（含其子目录），因此请只选择专门用于存放媒体的目录。
3. 返回插件，在「测试片」中选中对应的文件名，再点击「准备原片」，待状态提示就绪后再点击播放器的播放按钮，并可在小米 App 的社区市场入口和已固定图标中分别测试。如果播放失败，依次检查文件名、登录状态、目录授权、存储池挂载以及终端解码支持。
4. 点击「关闭原片」会立即注销本次播放授权并清除对应路径的 Cookie。如需收回整个目录的读取权限，请回到局域网授权页点击「撤销授权」；撤销授权、更新或重装插件后都需要重新授权，且不会删除原片文件。

以下命令生成 H.264 对照样片。

```sh
ffmpeg -f lavfi -i testsrc2=size=1920x1080:rate=30 -f lavfi -i anullsrc=r=48000:cl=stereo -t 15 -c:v libx264 -pix_fmt yuv420p -c:a aac -movflags +faststart sample.mp4
```

如需测试高码率 MOV，请在装有 10 位 libx265 编码器的开发机上执行下面的命令。它以 108 Mb/s 为目标码率生成 4K60 HEVC Main 10 测试图，实际码率以 ffprobe 输出为准。请确认 `color_transfer` 为 `arib-std-b67`。HLG 标记用于检查格式识别，合成测试图无法验证真实 HDR 亮度。

```sh
ffmpeg -f lavfi -i "testsrc2=size=3840x2160:rate=60,format=yuv420p10le" -f lavfi -i anullsrc=r=48000:cl=stereo -t 15 -c:v libx265 -preset ultrafast -b:v 108M -tag:v hvc1 -x265-params "colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc" -color_primaries:v bt2020 -color_trc:v arib-std-b67 -colorspace:v bt2020nc -c:a aac -movflags +faststart sample.mov
ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,profile,codec_tag_string,width,height,r_frame_rate,color_transfer,bit_rate sample.mov
```

## 接入已有相册

在 `plugin.json` 顶层添加 `"media": "media.file.v1"`，并将 `minHubVersion` 设为至少 `1.6.2`。接入时保留原有的 WSGI `application`，在 `backend/app.py` 中额外导出 `resolve_media(owner, asset_id)`。下面例子中的 `albums` 代表插件自己的相册索引：

```python
def resolve_media(owner, asset_id):
    item = albums.find_readable_item(owner, asset_id)
    if item is None or not item.finalized:
        return None
    return {"path": item.relative_path, "version": str(item.revision)}
```

- **身份与权限核对**：`owner` 由认证网关传入，`asset_id` 仅允许长度为 1 到 128 的 ASCII 字母、数字、下划线和连字符。插件必须在每次回调时重新核查当前用户对该资源的读取权限，查不到资源、文件尚未写完或无权访问时直接返回 `None`。
- **路径与版本标识**：`path` 使用正斜杠表示相对于机主授权目录的路径（例如授权了 `我的照片` 后，返回子目录中的相对路径；若仅授权了测试目录则直接返回 `sample.mp4`），禁止返回绝对路径、URL、父目录跳转或符号链接。`version` 是长度为 1 到 128 的稳定版本标识，当同一资源的内容被替换时必须随之变化。
- **调用边界**：浏览器只向 Hub 提交资源 ID，由 Hub 通过插件专用 Unix Socket 调用 SDK 内部解析接口 `/_xmhub/resolve`。回调只需返回小段 JSON（不超过 4096 字节），不要在这里读取整片或执行转码；普通业务 WSGI 的请求头白名单保持不变。

页面中需要保留 `plugin-base-path` 元标签，并在业务脚本之前引入随包生成的 `./xmhub-media.js`。建议在界面上复用同一个带 `controls playsinline` 属性的常驻 `<video>` 元素，配合状态提示区与关闭按钮，在用户选定影片时调用 `prepare`，由用户主动点击播放按钮开始播放：

```js
const video = document.querySelector('video');
const status = document.querySelector('output');
const report = error => { status.textContent = error.message; };
let selection = 0;
async function selectMovie(assetId) {
  const current = ++selection;
  try {
    await window.xmhubMedia.prepare(video, assetId, report);
    if (current === selection) status.textContent = '请点击播放';
  } catch (error) {
    if (current === selection) report(error);
  }
}
function stopMovie() {
  selection++;
  window.xmhubMedia.stop(video);
  status.textContent = '已关闭原片';
}
document.querySelector('#close').onclick = stopMovie;
window.addEventListener('pagehide', stopMovie);
```

调用 `await window.xmhubMedia.accessUrl()` 在独立局域网 HTTPS 面板中会返回授权页地址，在小米 App 内则返回 `null`，插件可据此在新窗口打开授权页（参见 `media` 模板）。插件自身无法代替机主决定允许读取哪个目录。

`prepare` 成功后会返回关闭本次播放的函数。准备期间若要取消，或需要关闭该播放器当前的原片，可直接调用 `window.xmhubMedia.stop(video)`。即使授权随后才返回，助手也会发出关闭请求，不会把旧视频挂回播放器。关闭请求使用 `keepalive: true`，便于离开页面时释放授权。断网时若请求未送达，原授权仍会按期失效。

播放器会用 Hub 返回的 `expiresAt` 和 `ttlSec` 估算 NAS 时间，提前续签并在 `csrf` 临近过期时自动刷新上下文。从后台返回或网络恢复时若剩余有效期不足 90 秒，也会立即尝试续签。短暂网络错误会在授权有效期内退避重试。若 Hub 确认拒绝续签，播放器会停止并报告错误。

## 请求协议与有效期

所有路径都相对于当前插件的公开前缀：Windows 桌面端使用宿主提供的 HTTP(S) 基址，手机 App 和局域网浏览器沿用当前入口。控制请求统一携带浏览器凭据，不得把访问凭据拼入查询串。

| 请求 | 用途 |
| --- | --- |
| `GET _hub/media/context` | 获取本页使用的 `csrf`、`csrfExpiresAt` 和 `lan` 标志。控制上下文最长有效 1 小时，独立局域网面板同时受原登录会话限制。 |
| `POST _hub/media/session` | 在 `X-CSRF-Token` 中携带上下文令牌并提交 `{assetId}`，返回 `src`、`playId`、`expiresAt`（Unix 秒）与 `ttlSec`。独立的 `HttpOnly`、`Secure` Cookie 仅绑定当前播放路径，最长有效 600 秒。 |
| `POST` 同一路径 | 提交 `{assetId, playId}` 可在到期前续签并保持播放地址不变；提交 `{playId, close: true}` 会关闭本次播放并返回 `Max-Age=0` 的清除 Cookie。 |
| `GET` / `HEAD _hub/media/<playId>/file` | `GET` 支持单段 `bytes` 范围（含开放尾端与后缀），完整响应返回 `200`，局部区间返回 `206`，越界返回 `416`。`HEAD` 忽略 `Range` 并返回全长空体；多段区间、未知单位及无法核验的 `If-Range` 按完整文件返回。 |
| `GET` / `POST _hub/media/access` | 仅在独立局域网 HTTPS 面板中管理目录授权，写入操作同时要求有效的 Hub 登录会话与 Hub CSRF。 |

在 App 入口下，每次读片请求仍会经固件 FastCGI 验证机主身份，再由轻量 shell CGI 核对 `USER` 后通过固定 `X-Accel-Redirect` 转入常驻 Hub 服务；在独立局域网面板下则逐次核验面板会话。Hub 每次都会重新检查安装标识、入口、固定投影、授权目录、插件权限回调与文件身份。独立低权限读取进程以机主 UID、主组和附属组通过 UTF-8 环境逐层打开目录与普通文件（禁用符号链接），并将只读文件描述符传回 Hub；在明文本地套接字路径上 Hub 会优先使用 `os.sendfile` 分块零拷贝发送，接收端暂时读慢时会等待套接字可写并从已发送的位置继续。在 TLS 或不支持零拷贝的环境中，Hub 会使用常规缓冲读取。长流每隔约 2 秒复查一次权限，但已经送达客户端缓冲区的内容无法收回。

未授权请求统一返回 `403`，并发流或控制请求达到上限（各 8 路，短暂排队 0.5 秒）时返回 `503`；关闭请求释放后立即清除对应播放 Cookie，避免相册连续切视频时占满 WebView 同域名 Cookie 配额。播放器报错后不要自动回退到匿名 URL 或另开监听端口。本能力沿用 Hub 的单机主与可信安装前提，不构成对高权限第三方代码的隔离沙箱。

## 实机验收清单

### RP05

- **网关与鉴权**：核对安装及升级后的 Nginx 配置、固件 `USER` 传递、`X-Accel-Redirect` 内部跳转、响应头（无重复 `Cache-Control`）与 `Range` 透传，确认缺失或非机主身份时均返回 `403`。分别检查社区市场、已固定入口和独立局域网面板，确认普通插件入口无法访问 `/_hub/media/*`。
- **数据池与生命周期**：在真实存储池验证降权读取器、附属组、中文目录（例如 `我的照片`）、挂载中断、符号链接、不可读文件和文件替换。依次测试撤销目录、切换账号、取消固定再固定、升级以及卸载重装，旧播放地址均应失效。
- **延迟与资源回收**：对照先前的 CGI 实现测量首字节和完整响应的 p50/p95，分开记录 `2 B`、`64 KiB`、`1 MiB`、`4 MiB`、长区间与冷启动表现，核对并发播放、拖动取消及连续切换后的内存、Cookie 和文件描述符回收。同时回归 NVR 原片、回放、下载及普通插件功能。
- **样片一致性**：使用 H.264 对照及 HEVC Main 10（`30` / `60` / `100 Mb/s`）合成片，覆盖 MP4/MOV、头尾 `moov`、PQ/HLG 以及超过 4 GiB 的大文件，核对随机区间与整片重组摘要一致。

### iPhone 与其他客户端

- **网络与入口**：分别在 Wi-Fi 与关闭 Wi-Fi 的蜂窝网络下，从社区市场入口和已固定图标打开播放，确认 `<video>` 媒体请求携带有效 Cookie，并记录首帧耗时、拖动、暂停、前后台恢复、切网恢复及退出换号后的表现。
- **长播续签与 HDR 显示**：连续播放超过 12 分钟（有条件时覆盖超过 60 分钟的 CSRF 刷新）并拖动到未缓存区间，验证续签无缝保持同一地址。分别记录解码能力、流畅度与 HDR 实际显示效果；建议对照已知亮度测试片和同机参考播放器，不要仅凭色彩标签判定 HDR 已正常生效。
- **其他端回归**：在 Android 客户端复查有声播放手势，在 Windows 客户端复查微应用宿主基址、分区 Cookie 和原有下载行为。提交反馈时只需提供机型、系统与 App 版本、入口类型、片源参数及脱敏耗时，请勿附带真实原片、请求头、Cookie 或完整访问地址。
