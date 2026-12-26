# 首次安装社区插件市场

本指南面向已取得 `root` SSH 权限的小米 NAS 机主。通过下方的一键引导命令，设备会自动完成版本获取、官方公钥验签、机主账号识别与部署，并引导你设置局域网登录密码；如果 NAS 处于离线环境或需要逐项核对附件，也可展开文末的离线手工安装步骤，或参阅[部署手册](DEPLOYMENT.md#打包与离线构建目录)从源码自建目录。

## 先确认设备和客户端

目前实机验证围绕 **小米 NAS RP05（ARM64）** 开展，安装与运行需要系统自带 Python 3.10+、OpenSSL、systemd 与 Nginx；若计划启用 Docker 控制台、Motrix 或 qBittorrent，还需先开启 NAS 的 Docker 服务。

| 环境 | 已验证的范围 |
| --- | --- |
| RP05 固件 `1.0.9.464` | 已验证签名安装、修复及普通重启后的恢复；Windows 小米智能存储 `1.0.9.212` 可从原厂市场进入社区应用，也可首击直开已固定的插件。 |
| RP05 固件 `1.0.10.499` | 已在既有设备上验证市场升级、局域网密码登录，以及普通重启后 Hub、原有九款第一方插件和外源样板的自动恢复；空白设备上的首次公钥引导及整机固件 OTA 后的自动恢复仍待实机验证。 |
| 局域网浏览器、小米手机客户端 | 浏览器已验证登录、重置密码与工作台导航；实体手机已验证固定插件、点图标直达工作台及取消固定，Android 小米 App `1.0.10.531` 另已实测 NVR 录像回放与下载。 |

其余机型与固件版本暂未实机验证；各功能在不同入口和版本下的详细覆盖边界，见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)和 [NVR 多端记录](NVR_API_CONTRACT.md#已测设备与客户端条件)。

## 1. 一键在线安装

以 `root` 身份通过 SSH 登录小米 NAS 后，复制并运行下面任意一条命令（国内网络优先推荐 CNB 镜像）：

```sh
# 国内网络推荐（CNB 镜像直连）
curl -fsSL https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/git/raw/main/install.sh | sh

# GitHub 原链备选
curl -fsSL https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/main/install.sh | sh
```

命令执行期间会自动完成以下工作，你只需按终端提示确认或输入密码即可：

1. **多源测速与官方签名核验**：脚本内嵌项目长期发行公钥及指纹 `b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a`，会并发探测 CNB 镜像、公共 GitHub 加速前缀和 GitHub 原链，拉取稳定版清单 `hub-release.json` 与 `xmhub-bootstrap.tar.gz`，核对字节数、SHA-256 摘要与 ECDSA 分离签名无误后才安全解压到 `/data` 临时目录。
2. **识别机主账号**：当 `/data/plugin/` 下只有一个 `u*.list` 账号文件时会自动选用；若存在多个用户文件，终端会列出编号菜单供选择；对于已装过官方原版且配置一致的设备，已装低于目标版本时会自动平滑升级（保留原有插件与配置），已在最新稳定版时可按需选择是否执行修复。
3. **设置局域网管理密码**：首次安装会通过 `/dev/tty` 提示连续输入两次至少 12 个字符的密码（输入不回显）。若长度不足或两次输入不一致，会提示重试。请使用 UTF-8 终端，尤其是密码含中文时。
4. **清理与收尾摘要**：部署并通过 `/healthz` 健康检查后自动清理临时文件，在终端打印本机局域网面板地址 `https://<NAS-IP>:18443` 以及本机自签 HTTPS 证书（`lan-cert.pem`）的 SHA-256 指纹，供浏览器首次访问时直接比对。

如果需要传入额外参数（例如显式指定账号、安装指定版本、强制只走某一线路或直接执行修复），可以采用 `curl -fsSL <脚本地址> | sh -s -- [参数]` 的写法：

| 常用参数 | 说明 |
| --- | --- |
| `--user-id u10001` | 显式指定机主账号 ID，跳过自动识别与选择菜单 |
| `--version 1.6.0` | 安装指定版本的稳定版 Release，而不是追踪当前最新稳定版 |
| `--channel auto \| cnb \| github` | 限定下载渠道（默认 `auto` 自动探测并回退） |
| `--repair` | 本机已安装目标版本时直接执行修复，不再询问确认 |
| `--dry-run` | 执行下载、验签与预演检查，但不对设备写入任何改动 |

<details>
<summary>如果提示缺少 <code>curl</code>：改用系统自带 Python 3 直接拉起安装</summary>

RP05 原生自带 Python 3.12 且包含标准 TLS 证书库，遇到精简环境缺少 `curl` 时，可直接粘贴下面这条命令：

```sh
# 国内网络推荐（CNB 镜像直连）
python3 -I -X utf8 -c "import subprocess,urllib.request;s=urllib.request.urlopen('https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/git/raw/main/install.sh').read();subprocess.run(['/bin/sh','-s'],input=s,check=True)"

# GitHub 原链备选
python3 -I -X utf8 -c "import subprocess,urllib.request;s=urllib.request.urlopen('https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/main/install.sh').read();subprocess.run(['/bin/sh','-s'],input=s,check=True)"
```

如需附加参数，只需把列表里的 `['/bin/sh','-s']` 改为 `['/bin/sh','-s','--','--user-id','u10001']` 即可。

</details>

## 2. 打开市场，安装第一个插件

1. **打开社区插件市场**：在同一局域网内的电脑或手机浏览器访问安装结束时打印的地址 `https://<NAS-IP>:18443`。首次访问遇到浏览器提示自签证书不受信任时，核对浏览器证书详情页里的 SHA-256 指纹与终端刚打印的指纹一致后再放行，然后用机主 ID 和刚设置的密码登录；你也可以直接打开小米智能存储客户端并登录机主账号，从官方应用列表中点击「社区插件市场」进入（无需处理浏览器证书提示）。
2. **安装并打开插件**：进入「设备管家」卡片点击 **安装**。自 Hub 1.2.0 起，NAS 会实时从对应插件的 Release 拉取安装包、核对签名后完成部署，装好后点 **打开插件** 即可查看硬件遥测与硬盘状态。如果处于离线环境，可以先在联网设备上从官方滚动 `plugins` Release（或历史单插件 Release）下载对应插件的 `.mihub` 附件，再从市场右上角的 **自定义安装 → 手动安装** 上传，核对预览中的插件名称和版本后再点确认安装——官方发布的每个 `.mihub` 附件都自带签名，只需上传单个文件即可，无需拆包（仅最早的 `v1.1.0` 发布包曾将全部插件内置在一起）。[GitHub 插件 Releases](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases) · [CNB 插件 Releases](https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/releases)
3. **固定到小米客户端（可选）**：若习惯直接从小米桌面或客户端应用列表打开某款插件，只需在该插件已安装卡片底部「打开插件」旁打开 **更多操作** 菜单，点 **固定到原生入口**，返回小米客户端即可看到新图标；日后不想要这个快捷入口时，在同一菜单里选择 **取消固定原生入口** 即可移除。

<a id="1-下载并核对签名"></a>
## 离线安装与手工核验签名

<details>
<summary>NAS 无法连接外网，或需要手工分步核对公钥指纹与安装包签名时展开</summary>

1. **获取安装包与发行公钥**：先前往 [GitHub 稳定版页面](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/latest)（或 [CNB 镜像稳定版](https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/releases/latest)），确认发布标签为 `vX.Y.Z` 后，从同一版本下成对下载安装包 `xmhub-bootstrap.tar.gz` 与分离签名 `xmhub-bootstrap.tar.gz.sig`。首次验签还需取得项目的长期发行公钥 `repository-public.pem`（Hub 装好后会将它固定在本机供后续在线升级复用；初次信任取决于你获取本指南与公钥的渠道，如有需要也可另行向维护者核对指纹）：[从 GitHub 下载发行公钥](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/repository-public.pem) · [从 CNB 下载同一公钥](https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/releases/download/v1.1.0/repository-public.pem)。
2. **上传到 `/data` 临时目录并核对签名**：因为 RP05 的 `/tmp` 位于内存中且空间有限，建议在 NAS 的 `root SSH` 终端创建 `/data` 下的临时目录，通过 SFTP/SCP 将上述 3 个文件上传到打印出的目录路径：

   ```sh
   RELEASE_DIR=$(mktemp -d /data/xmhub-release.XXXXXX) && printf '%s\n' "$RELEASE_DIR"
   ```

   上传完成后粘贴运行下面命令，确认公钥指纹匹配且分离签名输出 `Verified OK`：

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

3. **执行部署**：在刚才的 SSH 终端运行下方命令。括号内的环境设置只对本次部署生效，兼容 v1.6.0 等尚未自行补齐 `sbin` 目录的离线包，避免找不到 `/usr/sbin/nginx`。安装器会自动识别机主账号并使用同级 `./catalog` 目录，如需明确指定可在 `install` 后加 `--user-id u10001 --catalog ./catalog`。

   ```sh
   (
     set -eu
     cd "${RELEASE_DIR:?请先创建上传目录}/xmhub-deploy"
     export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
     unset PYTHONHOME PYTHONPATH PYTHONIOENCODING
     export PYTHONUTF8=1 PYTHONNOUSERSITE=1
     sh scripts/deploy.sh preflight
     sh scripts/deploy.sh install
   )
   ```

   首次安装时终端会提示连续输入两次至少 12 个字符的局域网管理密码（输错可当场重试）。看到 `[install] ok=True dryRun=False` 后即可执行 `rm -rf "$RELEASE_DIR"` 释放临时空间，再回到上方第 2 步打开市场。

</details>

## 首次安装常见问题

| 遇到的情况 | 怎么处理 |
| --- | --- |
| 脚本提示 `NON_OFFICIAL_TRUST_ANCHOR` | 说明这台设备此前使用自建签名目录部署过 Hub（本机固定的公钥并非官方发行公钥）。为防止信任锚冲突，一键脚本不会覆盖它；请继续使用原先的构建目录执行 `sh scripts/deploy.sh upgrade`。 |
| 公钥指纹不符、签名验证失败，或安装器提示 `TRUST_ANCHOR_FINGERPRINT_MISMATCH` | 请立即停在当前步骤不要继续。向维护者重新确认发行公钥指纹后，如走离线流程请从固定入口重新取得公钥，并从同一版本重新成对获取安装包和签名后在新建空目录中重新验签（正式安装包在运行前也会复核内置指纹）。 |
| 安装器提示 `LAN_PASSWORD_REQUIRED` | 请使用支持隐藏输入的交互式 root SSH 终端，看到输入提示后再键入密码。遇到编码错误时，把 SSH 客户端或密码文件切换为 UTF-8 后重试。若提示无法恢复回显，请先在当前终端执行 `reset`。 |
| 使用 `--lan-password-stdin` 时未读到密码 | 在交互终端请去掉该参数，按提示输入密码。使用 `curl … \| sh` 时标准输入已被脚本占用，也不要加该参数。自动安装请先把脚本保存到本机，再用 `sh install.sh --lan-password-stdin` 从受保护的文件或管道传入一行 UTF-8 密码。 |
| 浏览器提示 HTTPS 证书不受信任 | 先对照安装完成时终端打印的 SHA-256 指纹与浏览器证书详情页里的指纹是否逐字节一致；若需要事后重新查看，可在已确认信任的 NAS root SSH 终端执行 `openssl x509 -in /data/plugin/plugin-hub/tls/lan-cert.pem -noout -fingerprint -sha256`。需要注意，这枚指纹只标识本机局域网 HTTPS 服务，安装包验签使用的则是官方发行公钥指纹。 |
| 安装成功，但浏览器打不开登录页 | 请检查电脑是否与 NAS 处于同一局域网、地址是否用了 `https://`、端口是否为 `18443` 以及内网 IP 是否正确；若仍无法访问，可在 SSH 运行 `systemctl status xiaomi-plugin-hub.service` 查看服务运行状态与监听错误日志。 |
| 小米客户端内找不到「社区插件市场」 | 先确认小米客户端当前登录的是安装时绑定的机主账号，不要用家人或子账号登录；同时可先用局域网浏览器登录市场，核对 Hub 本身已安装并正常启动。 |
| 市场里能正常打开插件，小米客户端里却没有图标或点不开 | 请回到市场内该插件卡片的「更多操作」确认已开启固定入口；如果是小米 Windows 客户端，由于桌面端会缓存启动清单，先完全退出并重新打开客户端后再点即可。 |

若以上仍未能定位问题，可以从市场右上角菜单点击「导出诊断信息」（默认不包含任何日志且支持本地先预览，绝不会自动上传），或在页面无法打开时通过 [SSH 诊断导出命令](DEPLOYMENT.md#4-只读白名单诊断导出)生成排障快照；日常升级、故障修复与数据保留边界请参阅[维护手册](DEPLOYMENT.md#3-升级修复换钥与受控卸载)。
