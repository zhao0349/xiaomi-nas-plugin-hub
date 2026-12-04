# 首次安装社区插件市场

本指南供已有 root SSH 的小米 NAS 机主使用。从同一份正式 Release 取得安装包后，你可以在 NAS 上验签、安装社区市场，再从浏览器或小米客户端打开第一个插件。自行构建目录的步骤见[部署手册](DEPLOYMENT.md#打包与离线构建目录)。

## 先确认设备和客户端

实机验证的机型是 **小米 NAS RP05（ARM64）**。安装需要 NAS 自带的 Python 3.10 或更高版本、OpenSSL、systemd 和 Nginx。使用 Docker 控制台、Motrix 或 qBittorrent 时，还需开启 Docker 服务。

| 环境 | 已验证的范围 |
| --- | --- |
| RP05 固件 `1.0.9.464` | 已验证签名安装、修复和普通重启恢复。Windows 小米智能存储 `1.0.9.212` 可从原厂市场进入社区应用，也可打开已固定的插件。 |
| RP05 固件 `1.0.10.499` | 已有设备验证了升级、局域网密码登录，以及普通重启后 Hub 与当时已装的八款插件恢复。NVR 后来单独验证了安装。空白设备上的首次公钥绑定和整机固件 OTA 后的自动恢复仍待实机验证。 |
| 局域网浏览器、小米手机客户端 | 浏览器已验证登录、重置密码和工作台导航。实体手机已验证固定插件、点图标进入工作台及取消固定。Android 小米 App `1.0.10.531` 另有 NVR 播放与下载实测。 |

其他机型和固件尚无对应实机结论。各项测试使用的入口与版本见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)和 [NVR 多端记录](NVR_API_CONTRACT.md#已测设备与客户端条件)。

## 1. 下载并核对签名

打开 [GitHub 的 Hub 稳定版](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/latest)，也可从 [Gitee 镜像首页](https://gitee.com/zhao0349/xiaomi-nas-plugin-hub)点「下载 Hub 稳定版」。确认发行标签是 `vX.Y.Z`，从同一版本下载 `xmhub-bootstrap.tar.gz`（安装包）和 `xmhub-bootstrap.tar.gz.sig`（签名）。

首次验签还需要项目发行公钥 `repository-public.pem`。这份公钥下载一次即可保留复用，机上已安装的 Hub 会使用首次安装时固定的公钥升级。下方命令会核对公钥的 SHA-256 指纹，首次信任取决于取得本指南的渠道，也可另向维护者核实指纹。[从 GitHub 下载发行公钥](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/repository-public.pem) · [从 Gitee 下载同一公钥](https://gitee.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/repository-public.pem)

以下命令在 NAS 的同一个 root SSH 终端执行。在 `/data` 建立临时目录，用你平时的 SSH 文件传输工具将安装包、签名和公钥上传到打印出的目录。RP05 的 `/tmp` 位于内存中，安装包和解包文件均可放在 `/data`。

```sh
RELEASE_DIR=$(mktemp -d /data/xmhub-release.XXXXXX) && printf '%s\n' "$RELEASE_DIR"
```

上传完成后，运行下面整段命令。OpenSSL 会先比对发行公钥，再核验整包签名。看到 `Verified OK` 且解包没有报错，再继续第 2 步。

```sh
(
  set -eu
  cd "${RELEASE_DIR:?请先创建上传目录}"
  expected=b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a
  openssl pkey -pubin -in repository-public.pem -outform DER -out release-public.der
  digest=$(openssl dgst -sha256 release-public.der)
  if [ "${digest##* }" != "$expected" ]; then
    echo '发行公钥指纹不符，已停止。' >&2
    exit 1
  fi
  openssl dgst -sha256 -verify repository-public.pem \
    -signature xmhub-bootstrap.tar.gz.sig xmhub-bootstrap.tar.gz
  mkdir xmhub-deploy
  tar -xzf xmhub-bootstrap.tar.gz -C xmhub-deploy
)
```

## 2. 确认机主账号并预检

运行 `ls /data/plugin/u*.list` 查找 NAS 用户列表。若机主对应的文件是 `u10001.list`，机主 ID 就是 `u10001`。有多个文件时，先确认哪个账号属于机主。把下例中的 ID 换成自己的值，再执行只读预检。

```sh
OWNER_ID='u10001'
cd "$RELEASE_DIR/xmhub-deploy" && sh scripts/deploy.sh preflight --user-id "$OWNER_ID"
```

看到 `Preflight ok=True` 后检查各项结果。首次安装的 `[INFO] trust_anchor` 表示设备尚未固定发行公钥，属于预期。若有 `[FAIL]`，按该行提示处理后重跑。若架构或系统工具出现 `[WARN]`，请先核对机型、`systemctl` 和 `nginx` 是否可用。预检只检查账号 ID 的格式，机主身份需自行确认。

## 3. 安装并设置登录密码

在刚才解开的目录运行安装命令。

```sh
sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog ./catalog
```

首次安装时，在 SSH 终端输入两遍至少 12 个字符的局域网管理密码，输入时屏幕不回显。看到 `[install] ok=True dryRun=False` 表示安装完成。安装器会保存已核对的发行公钥，供以后升级验签。`packages=9` 表示目录有九款插件，各插件按需安装。

## 4. 打开市场，安装第一个插件

1. 在同一局域网的浏览器里打开 `https://<NAS-IP>:18443`，将 `<NAS-IP>` 换成 NAS 的实际内网地址。首次遇到自签证书提示时，按下方方法核对证书，再输入机主 ID 和刚设的密码。也可在小米智能存储客户端登录机主账号，从应用列表打开「社区插件市场」。
2. 在「设备管家」卡片点 **安装**。从 Hub 1.2.0 起，NAS 从项目 Release 下载这一个插件并核对签名，完成后点 **打开插件** 查看设备状态。离线时，从能联网的设备下载对应的 `.mihub` 附件，在市场右上角的 **自定义安装 → 手动安装** 中选择文件，核对预览中的插件名称和版本后确认。每个附件都自带签名，只需上传一个文件。早先的 v1.1.0 Release 将插件包内置在 Hub 安装包中。[插件 Release 附件](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases)
3. 想从小米客户端直接进入时，在已安装卡片底部、「打开插件」旁的 **更多操作** 菜单选择 **固定到原生入口**。返回小米客户端即可点击新图标，需要移除图标时在同一菜单选择 **取消固定原生入口**。

确认能打开插件后，可删除第 1 步打印的临时上传目录以释放空间。已安装的 Hub 和插件保存在 `/data/plugin/`。

## 首次安装常见问题

| 遇到的情况 | 怎么处理 |
| --- | --- |
| 公钥指纹不符、签名验证失败，或安装器报告 `TRUST_ANCHOR_FINGERPRINT_MISMATCH` | 停在当前步骤。向维护者核实发行公钥指纹，按第 1 步从固定入口取得公钥，再从同一版本下载安装包和签名，在新的空目录重新验签。正式包会自行复核内置指纹。 |
| 安装器报告 `LAN_PASSWORD_REQUIRED` | 通过交互式 root SSH 登录 NAS，回到已验签的解包目录执行第 3 步，在终端提示输入密码时完成设置。 |
| 浏览器提示证书不受信任 | 在已信任的 NAS SSH 终端运行 `openssl x509 -in /data/plugin/plugin-hub/tls/lan-cert.pem -noout -fingerprint -sha256`。与浏览器证书详情里的 SHA-256 证书指纹逐字节核对，一致后才继续。这枚指纹标识本机 HTTPS 服务，第 1 步的发行公钥指纹用于验证安装包。 |
| 安装成功，但浏览器打不开登录页 | 确认电脑连在同一局域网，地址使用 HTTPS、NAS 当前 IP 和端口 `18443`。在 SSH 中用 `systemctl status xiaomi-plugin-hub.service` 查看服务状态和局域网监听错误。 |
| 小米客户端没有「社区插件市场」 | 确认当前登录的是安装时指定的 NAS 机主账号。可先从局域网浏览器登录，确认市场已安装并能打开。 |
| 市场里能打开插件，小米客户端却没有图标或点不开 | 在插件卡片「更多操作」里核对是否已固定。Windows 客户端可能仍使用旧启动清单，完全退出并重新打开客户端，再试一次。 |

仍需排查时，可从市场右上角菜单选择「导出诊断信息」。默认不含日志，文件可在本地预览。页面无法打开时可用 [SSH 诊断导出命令](DEPLOYMENT.md#4-只读白名单诊断导出)。现有安装的升级、修复和数据保留规则见[维护手册](DEPLOYMENT.md#3-升级修复换钥与受控卸载)。
