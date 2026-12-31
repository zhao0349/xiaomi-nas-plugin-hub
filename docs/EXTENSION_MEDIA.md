# 第三方插件播放本地原片

本接口处于实机验证阶段，适用于已签名、带 Python 后端的 `unix-http` 插件。它允许播放器按需读取机主授权目录内已经写完的 MP4 和 MOV 文件。Hub 保持原片字节不变，设备是否支持对应的视频、音轨和 HDR 格式仍需分别验证。

## 从合成测试片开始

使用包含 `media` 模板的 SDK 和配套 Hub（本次开发版本均为 1.6.2）。在开发目录执行以下命令，将示例仓库地址、数字 ID 和端口换成自己的值。已有签名密钥时跳过 keygen，沿用同一把私钥。

```sh
python ./xmhub-plugin.pyz init ./sample-player --template media --id sample-player --plugin-id 59016 --port 19886 --author Developer --source https://github.com/example/sample-player
python ./xmhub-plugin.pyz keygen --private ./author.pem --public ./author.pub
python ./xmhub-plugin.pyz pack ./sample-player --key ./author.pem --out ./dist
```

私钥保留在插件目录之外。按[开发指南](EXTENSION_DEVELOPMENT.md)发布或手动安装签名包，核对发布者指纹。开发机上的 `dev` 只能预览页面，不提供 NAS 登录、目录授权和媒体读取。未签名的包没有媒体访问权。

1. 用 FFmpeg 生成一份不含个人素材的测试片。将文件放入机主数据目录下新建的 `MediaTest` 文件夹。
2. 登录独立的 Hub 局域网 HTTPS 面板，打开示例插件，点击「管理原片目录授权」，输入 `MediaTest` 并确认。每款插件同时只能授权一个目录，包含其子目录。请只授权专门的媒体目录。
3. 返回插件，点击「准备原片」，再点击播放器的播放按钮。可用同一插件在小米 App 的市场和已固定图标中分别测试。播放失败时检查文件名、登录、授权、挂载和终端编解码能力。
4. 点击「关闭原片」结束本次播放。需收回整个目录时，返回局域网授权页点「撤销授权」。本版在更新、重装后均需重新授权，不会删除原片。

```sh
ffmpeg -f lavfi -i testsrc2=size=1920x1080:rate=30 -f lavfi -i anullsrc=r=48000:cl=stereo -t 15 -c:v libx264 -pix_fmt yuv420p -c:a aac -movflags +faststart sample.mp4
```

## 接入已有相册

在 `plugin.json` 顶层加入 `"media": "media.file.v1"`，将 `minHubVersion` 设为至少 `1.6.2`。保留现有 WSGI `application`，在 `backend/app.py` 另行导出以下函数。这里的 `albums` 代表插件自己的相册索引。

```python
def resolve_media(owner, asset_id):
    item = albums.find_readable_item(owner, asset_id)
    if item is None or not item.finalized:
        return None
    return {"path": item.relative_path, "version": str(item.revision)}
```

- `owner` 来自认证网关。资源 ID 只用 ASCII 字母、数字、下划线和连字符，长度为 1 到 128。每次回调都要检查该用户对目标文件的当前权限，查不到或无权访问时返回 `None`。
- `path` 是相对机主授权目录的路径，使用正斜杠。例子中只返回 `sample.mp4`。不可返回绝对路径、URL、父目录或符号链接。`version` 是 1 到 128 个字符的稳定版本标识，替换资源时必须改变。
- 浏览器只提交资源 ID。Hub 通过插件专用 socket 调用 SDK 的内部解析接口。回调只返回小段 JSON，勿在这里读取整片或运行转码。业务 WSGI 的请求头白名单保持不变。

页面保留 `plugin-base-path`，在业务脚本前载入随包生成的 `./xmhub-media.js`。在页面中提供一个带 `controls playsinline` 的常驻 video 元素、状态提示区和关闭按钮。下例在用户选择影片时准备原片，播放由用户点播放器触发。

```js
const video = document.querySelector('video');
const status = document.querySelector('output');
const report = error => { status.textContent = error.message; };
let close;
async function selectMovie(assetId) {
  try {
    close = await window.xmhubMedia.prepare(video, assetId, report);
    status.textContent = '请点击播放';
  } catch (error) {
    report(error);
  }
}
document.querySelector('#close').onclick = () => close?.();
```

`await window.xmhubMedia.accessUrl()` 在独立 LAN 面板返回授权页地址，在 App 内返回 null。请用独立窗口打开授权页，参考模板。插件不能代替机主决定允许读取哪个目录。

## 请求和有效期

路径都相对当前插件的公开前缀。Windows 使用宿主提供的 HTTP(S) 基址，手机和浏览器沿用当前入口。所有控制请求携带浏览器凭据。不得在查询串中携带访问凭据。

| 请求 | 用途 |
| --- | --- |
| GET `_hub/media/context` | 取得本页使用的 `csrf` 和 `lan` 标志。控制授权最长 1 小时，LAN 同时受原登录会话限制。 |
| POST `_hub/media/session` | 通过 `X-CSRF-Token` 提交 `{assetId}`。返回 `src`、`playId`、`expiresAt`（Unix 秒）和 `ttlSec`。独立的 HttpOnly、Secure Cookie 只发给当前播放路径，最长 600 秒。 |
| POST 同一路径 | `{assetId, playId}` 在到期前续签，保持 URL 不变。`{playId, close: true}` 关闭播放。旧授权失效后重新打开页面。 |
| GET / HEAD `_hub/media/<playId>/file` | GET 支持单段 bytes Range，包括开放尾端和后缀。完整 200、局部 206、越界 416。HEAD 忽略 Range 并返回全长空体。多段、未知单位和无法验证的 If-Range 按整文件处理。 |
| GET / POST `_hub/media/access` | 仅在独立 LAN 面板管理目录，写入操作需要有效的 Hub 登录与 Hub CSRF。 |

App 每次读片仍经固件认证。轻量 CGI 核对机主后让 Nginx 内部转入常驻 Hub 服务。LAN 每次验证原会话。Hub 重新核对当前安装、入口、投影、目录、插件授权和文件身份。独立读取进程以机主身份打开普通文件，Hub 只读取已打开的描述符。长流每隔约两秒复查权限，已经送至客户端的缓冲内容无法收回。关闭、退出和取消固定可使对应授权失效。

未授权请求返回 403，达到并发上限时返回 503。播放器报错时不要自动转向匿名 URL 或另开端口。该能力沿用 Hub 的单机主与可信安装前提，不为拥有系统权限的第三方代码提供隔离沙箱。

## 实机验收

### RP05

- 核对安装和升级后的 Nginx 配置、固件 USER、内部跳转、Range 透传及切换账号后的拒绝行为。独立测试市场、固定入口和 LAN。确认未部署新入口时无法获取原片。
- 在真实存储池核对机主 UID、主组、附属组、描述符传递、挂载中断、符号链接、不可读文件和替换原片。重复撤权、卸载重装、取消固定后再固定，旧播放地址均应失效。
- 对照原有 CGI 测量首字节和总耗时，分开记录 2 B、64 KiB、1 MiB、4 MiB 和长区间。核对并发、拖动取消后的内存和文件描述符回收。复测 NVR 原片、回放、下载以及普通插件。
- 用 H.264 对照和 HEVC Main 10 的 30、60、100 Mb/s 合成片分别验收，覆盖 MP4/MOV、头尾 moov、PQ/HLG、超过 4 GiB 的文件。比对随机区间和整片重组摘要。

### iPhone 与其他客户端

- iPhone 分别在 Wi-Fi 和关闭 Wi-Fi 的蜂窝网络下，从市场和固定图标播放。验证实际 video 请求会带授权，记录首帧、拖动、暂停、前后台恢复、切网及换号后的行为。
- 连续播放超过 12 分钟并跳到未缓存区间，验证续签。将编解码能力、播放流畅度和 HDR 显示分别记录。用已知亮度测试片和同机参考播放器对照，不能仅凭色彩标签认定 HDR 已正常显示。
- Android 复查有声播放手势，Windows 复查微应用基址、分区 Cookie 及原有下载行为。反馈仅需机型、系统与 App 版本、入口、片源参数和脱敏耗时，勿提供真实原片、请求头或完整地址。
