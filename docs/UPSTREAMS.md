# 发行素材、许可与历史参考记录

各插件的发行包由仓内适配目录生成。WebDAV 正式包嵌入经过 SHA-256 校验的官方 ARM64 `rclone`；摄像头录像正式包嵌入从固定官方源码与仓内补丁构建、同样固定 SHA-256 的 ARM64 `mibee-nvr`。发行素材记录见 [`upstreams.lock.json`](../upstreams.lock.json)，构建与验签方法见 [`DEPLOYMENT.md`](DEPLOYMENT.md)。

## 1. 市场与插件图标

插件市场顶栏与 9 款插件共使用 10 枚 `256 × 256` 透明 PNG 图标（市场入口位于 `hub/web/icon.png`，各插件位于 `adapters/<id>/assets/<id>.png`），打包时同步写入安装包与目录的 `icons/` 下；各插件工作台顶栏图标在 `npm run build` 时同步至 `adapters/<id>/ui/icon.svg`（`motrix` 同步为 `adapters/motrix/ui/icon.png`）：

| 图标 | 设计或来源 | 许可与署名说明 |
| :--- | :--- | :--- |
| 社区插件市场 | [购物袋与插件方块](../assets/icons/hub-store.svg) | 本项目原创 |
| 设备管家 | [双盘位 NAS](../assets/icons/devicemanager.svg) | 本项目原创 |
| Docker 管理 | [层叠货柜](../assets/icons/dockerctl.svg) | 本项目原创 |
| PC 备份 | [显示器与备份时钟](../assets/icons/pcbackup.svg) | 本项目原创 |
| WebDAV 文件桥 | [互传文件夹](../assets/icons/webdav.svg) | 本项目原创 |
| 摄像头录像 | [半球摄像头](../assets/icons/nvr.svg) | 本项目原创 |
| 115 云备份 | [云端归档托盘](../assets/icons/115sync.svg) | 本项目原创图案，服务名称仅用于标识备份对象 |
| 阿里云盘备份 | [折角文档与云朵](../assets/icons/aliyundrivesync.svg) | 本项目原创图案，服务名称仅用于标识备份对象 |
| qBittorrent | [5.1.4 官方 ICO](https://github.com/qbittorrent/qBittorrent/blob/33e5e772200b5e2f9d23af8870ce7436ec216faa/src/icons/qbittorrent.ico) 256 像素原始 PNG 帧 | HVS 原作，Atif Afzal 矢量化修改；官方标注 GPL-2.0-or-later，本包按 GPLv3 随附于 [`adapters/qbittorrent/licenses`](../adapters/qbittorrent/licenses) |
| Motrix | [1.8.19 官方应用图标](https://github.com/agalwood/Motrix/blob/a0a1fe90f7e9f6d305ed2b512f62c8d36c2fb95a/build/256x256.png) 裁剪全透明外边并缩放 | Dr_rOot，MIT 许可；原文与处理说明随附于 [`adapters/motrix/licenses`](../adapters/motrix/licenses) |

两个下载引擎官方图标仅用于标识对应底层引擎，相关商标权利归各自权利人所有。若后续重绘 8 枚原创 SVG（位于 [`assets/icons`](../assets/icons)），需在开发机使用以下工具链导出覆盖入库 PNG：

```sh
python -m pip install resvg-py==0.5.0
python scripts/export_icons.py
```

## 2. WebDAV 随包二进制（`rclone v1.75.0`）

WebDAV 适配器固定嵌入官方 Linux ARM64 版 `rclone v1.75.0`（在线与离线构建均强校验其 SHA-256 摘要，参见 [`adapters/webdav/spec.json`](../adapters/webdav/spec.json) 与[官方下载地址](https://downloads.rclone.org/v1.75.0/rclone-v1.75.0-linux-arm64.zip)）。

- **依赖声明**：根据二进制内 Go 1.26.5 构建信息梳理了 244 个模块的版本、下载地址、校验和与许可全文，及嵌入式 `rclone-web v1.1.11` 与标准库声明，完整存放在 [`RCLONE-DEPENDENCIES.txt`](../adapters/webdav/licenses/RCLONE-DEPENDENCIES.txt) 与 [`RCLONE-SOURCE-NOTICES.txt`](../adapters/webdav/licenses/RCLONE-SOURCE-NOTICES.txt)。日后升级 `rclone` 版本时必须用新文件的 `go version -m` 重新核对更新。
- **LGPLv3 / MPL-2.0 静态链接说明**：`rclone` 主体为 MIT 许可，但该官方编译产物静态链接了 LGPLv3 的 `cloudsoda/sddl` 与 MPL-2.0 组件。随包声明 [`RCLONE-NOTICE.txt`](../adapters/webdav/licenses/RCLONE-NOTICE.txt) 写明了对应源码获取与自行重新编译替换二进制的途径，保证接收者的合法权益。

## 3. 摄像头录像引擎 MiBee NVR

录像工作台在浏览器中使用 hls.js 和 mpegts.js 播放视频。随安装包提供的[播放器许可及署名](../adapters/nvr/ui/assets/mpegts.js.LICENSE.txt)包含两个播放器及其内嵌依赖的声明。版本与摘要见 [package-lock.json](../package-lock.json)。

摄像头录像插件随包提供 MiBee NVR `v0.15.0-hub.2` Linux ARM64 ELF：基于官方源码提交 `5a6ed9679648d7f9655ddfea55693def9175ebaf` 和仓内 [`human-archive.patch`](../adapters/nvr/patches/human-archive.patch) 构建。补丁实现原片友好目录与名称、无覆盖发布、墙钟切段和新旧归档恢复。引擎以独立进程提供 API 和录制，插件使用自己的前端；本构建不编译上游 Web 应用，管理器为已标记构建显式启用上游的无 UI 运行选项。[对应上游源码](https://github.com/Mi-Bee-Studio/MiBeeNvr/tree/5a6ed9679648d7f9655ddfea55693def9175ebaf)

二进制采用 AGPL-3.0-only，附上游针对 `pkg/` 的链接例外；对 `internal/` 的补丁沿用 AGPL-3.0-only。运行目录的 `licenses/` 收录原版许可证、例外、上游 NOTICE，以及说明修改范围和对应源码地址的再分发声明；`licenses/source/` 随附精确补丁、构建脚本、构建说明和发行 pin。[随包声明](../adapters/nvr/licenses/MIBEE-NVR-NOTICE.txt)

构建器默认调用[可复现源码构建脚本](../scripts/build_nvr_engine.py)，使用精确 Go 1.26.2、固定官方 commit、补丁摘要和 Go 模块校验和，校验最终 ARM64 摘要后才能打包。`--mibee-nvr-bin <path>` 可传入该构建的本地成品，两种方式均校验[发行清单](../adapters/nvr/spec.json)；旧官方发行二进制仅保留作来源记录，不能替代新引擎。正式验签还检查引擎能力记录和随包源码补丁。离线契约测试可在构建与验签时显式使用 `--allow-missing-mibee-nvr`，不代表完整引擎发行验证。

## 4. 早期参考仓库及许可核对（2026-11-29 复核）

早期设计参考过下列两个小米 NAS 社区仓库。核心底座和插件适配器由本项目维护。下表保留两处历史参考的版本、用途与许可核对记录。

| 参考仓库 | 2026-11-06 调研时对应提交 | 提交日期 | 许可核查状态（2026-11-29 复核） | 参考方向 |
| :--- | :--- | :--- | :--- | :--- |
| `lvmaple/minas_plugin` | [`3f53223f5325742cc48876ffd1f786c066e5603d`](https://github.com/lvmaple/minas_plugin/tree/3f53223f5325742cc48876ffd1f786c066e5603d) | 2026-10-26 | 2026-11-18 已发布《minas_plugin 非商业许可 1.0》（涵盖 4 个插件目录） | 插件业务定位、持久化与部署思路 |
| `nijez/xiaomi-nas-plugin-market` | [`8cce2f1340ab07221072abad272beee5e0f9c715`](https://github.com/nijez/xiaomi-nas-plugin-market/tree/8cce2f1340ab07221072abad272beee5e0f9c715) | 2026-09-04 | 仓库默认分支未变，自编代码统一开源许可尚未最终明确 | 插件目录、`bundle-v1` 清单与安装事务思路 |

- **关于 `nijez/xiaomi-nas-plugin-market`**：作者尚未为仓库内自编代码明确通用开源许可（见[作者说明](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/THIRD_PARTY_NOTICES.md#L9)），仓内随附组件（`WsgiDAV`、`Cheroot`、`Jinja2`、`Radix Icons` 等）保留各自上游声明；如需直接复制再分发作者自编部分仍须单独取得许可。
- **关于 `lvmaple/minas_plugin`**：原作者于 2026-11-18 为 `xiaomi-nas-plugin-sysmon/`、`xiaomi-nas-plugin-pcbackup/`、`xiaomi-nas-plugin-dockerctl/` 与 `xiaomi-nas-plugin-motrix/` 发布了《[minas_plugin 非商业许可 1.0](https://github.com/lvmaple/minas_plugin/blob/f36ed18973a6c81f060554901e3499b211ecbfe2/LICENSE)》，允许非商业聚合再分发并无需公开独立管理端源码，但明确排除上述四目录以外的根部署脚本、Docker/仪表盘含标图标及 Motrix 上游构建前端等第三方资产。

> **注**：2026-11-06 阶段对比上述参考仓库早期端口与结构快照的详细记录已留存于 Git 历史中。本项目现行各模块职责、内部端口与当前真机验收状态，请直接查阅 [`ARCHITECTURE.md`](ARCHITECTURE.md)、各 `adapters/*/spec.json` 与 [`VALIDATION.md`](VALIDATION.md)。
