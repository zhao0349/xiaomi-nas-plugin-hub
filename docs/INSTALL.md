# 首次安装社区插件市场

本指南面向已取得 `root` SSH 权限的小米 NAS 机主。从同一份正式 Release 获取安装包后，按下面步骤在 NAS 上完成验签、安装社区市场并设置登录密码，即可从浏览器或小米客户端打开第一个插件。若需从源码自建离线目录，请参阅[部署手册](DEPLOYMENT.md#打包与离线构建目录)。

## 先确认设备和客户端

目前实机验证围绕 **小米 NAS RP05（ARM64）** 开展，安装与运行需要系统自带 Python 3.10+、OpenSSL、systemd 与 Nginx；若计划启用 Docker 控制台、Motrix 或 qBittorrent，还需先开启 NAS 的 Docker 服务。

| 环境 | 已验证的范围 |
| --- | --- |
| RP05 固件 `1.0.9.464` | 已验证签名安装、修复及普通重启后的恢复；Windows 小米智能存储 `1.0.9.212` 可从原厂市场进入社区应用，也可首击直开已固定的插件。 |
| RP05 固件 `1.0.10.499` | 已在既有设备上验证市场升级、局域网密码登录，以及普通重启后 Hub、全部九款第一方插件和外源样板的自动恢复；空白设备上的首次公钥引导及整机固件 OTA 后的自动恢复仍待实机验证。 |
| 局域网浏览器、小米手机客户端 | 浏览器已验证登录、重置密码与工作台导航；实体手机已验证固定插件、点图标直达工作台及取消固定，Android 小米 App `1.0.10.531` 另已实测 NVR 录像回放与下载。 |

其余机型与固件版本暂未实机验证；各功能在不同入口和版本下的详细覆盖边界，见[验收基线](VALIDATION.md#rp05-实机覆盖与边界)和 [NVR 多端记录](NVR_API_CONTRACT.md#已测设备与客户端条件)。

## 1. 下载并核对签名

先前往 [GitHub 稳定版页面](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/latest)（国内访问不便也可在 [Gitee 镜像首页](https://gitee.com/zhao0349/xiaomi-nas-plugin-hub)点「下载 Hub 稳定版」），确认发布标签为 `vX.Y.Z` 后，从同一版本下成对下载安装包 `xmhub-bootstrap.tar.gz` 与分离签名 `xmhub-bootstrap.tar.gz.sig`。

首次验签还需额外下载项目的长期发行公钥 `repository-public.pem`。这枚公钥只需下载核对一次即可保留复用——Hub 装好后会将它固定在本机，后续在线升级都会沿用这枚公钥校验。下面提供的命令会自动比对公钥的 SHA-256 指纹；当然，初次信任仍取决于你获取本指南与公钥的渠道，如有需要也可另行向维护者核对指纹。[从 GitHub 下载发行公钥](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/repository-public.pem) · [从 Gitee 下载同一公钥](https://gitee.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.1.0/repository-public.pem)

接下来请在 NAS 的同一个 root SSH 终端里操作。因为 RP05 的 `/tmp` 位于内存中、空间有限，建议直接在 `/data` 下创建临时目录存放安装包和解包文件，并通过你习惯的 SFTP/SCP 工具将下载好的安装包、签名和公钥上传到打印出的目录路径：

```sh
RELEASE_DIR=$(mktemp -d /data/xmhub-release.XXXXXX) && printf '%s\n' "$RELEASE_DIR"
```

上传完成后，一次粘贴运行以下整段命令。OpenSSL 会先验证公钥指纹，再核对安装包分离签名；只有看到 `Verified OK` 且解压没有报错，再继续执行第 2 步。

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

运行 `ls /data/plugin/u*.list` 查看 NAS 上的用户登记文件：若机主对应的是 `u10001.list`，则机主 ID 为 `u10001`；若存在多个用户文件，请先核对其中哪一个属于机主本人。确认无误后，只把下面命令中 `OWNER_ID='u10001'` 引号里的 `u10001` 换成你的机主 ID，先执行一次只读预检：

```sh
OWNER_ID='u10001'
cd "$RELEASE_DIR/xmhub-deploy" && sh scripts/deploy.sh preflight --user-id "$OWNER_ID"
```

终端输出 `Preflight ok=True` 时，请一并浏览各项检查细节。其中首次安装看到 `[INFO] trust_anchor` 代表本机尚未固定发行公钥，属于正常提示；若出现 `[FAIL]`，请按对应提示排除后再重跑；若系统架构或工具检查提示 `[WARN]`，则需先确认当前机型以及 `systemctl`、`nginx` 是否就绪。需要注意，预检仅校验账号 ID 的格式是否合法，账号归属仍需机主自行核实。

## 3. 安装并设置登录密码

确认预检通过后，直接在刚才解开的目录执行安装命令：

```sh
sh scripts/deploy.sh install --user-id "$OWNER_ID" --catalog ./catalog
```

如果是首次安装，SSH 终端会提示你连续输入两次不少于 12 个字符的局域网管理密码（输入过程中屏幕不回显）。看到 `[install] ok=True dryRun=False` 即表明部署成功，此时安装器已将发行公钥作为信任锚固定在设备上以供日后升级验签；输出中的 `packages=9` 表示目录内置九款第一方插件，各插件稍后在市场中按需安装即可。

## 4. 打开市场，安装第一个插件

1. **打开社区插件市场**：在同一局域网内的电脑或手机浏览器访问 `https://<NAS-IP>:18443`（把 `<NAS-IP>` 替换成 NAS 的内网 IP）。首次访问遇到浏览器提示自签证书不受信任时，请按下方常见问题核对指纹无误后再放行，然后用机主 ID 和刚设置的密码登录；你也可以直接打开小米智能存储客户端并登录机主账号，从官方应用列表中点击「社区插件市场」进入。
2. **安装并打开插件**：进入「设备管家」卡片点击 **安装**。自 Hub 1.2.0 起，NAS 会实时从对应插件的 Release 拉取安装包、核对签名后完成部署，装好后点 **打开插件** 即可查看硬件遥测与硬盘状态。如果处于离线环境，可以先在联网设备上从官方 Release 下载对应插件的 `.mihub` 附件，再从市场右上角的 **自定义安装 → 手动安装** 上传，核对预览中的插件名称和版本后再点确认安装——官方发布的每个 `.mihub` 附件都自带签名，只需上传单个文件即可，无需拆包（仅最早的 `v1.1.0` 发布包曾将全部插件内置在一起）。[插件 Release 附件](https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases)
3. **固定到小米客户端（可选）**：若习惯直接从小米桌面或客户端应用列表打开某款插件，只需在该插件已安装卡片底部「打开插件」旁打开 **更多操作** 菜单，点 **固定到原生入口**，返回小米客户端即可看到新图标；日后不想要这个快捷入口时，在同一菜单里选择 **取消固定原生入口** 即可移除。

确认第一款插件可以正常打开后，就可以顺手删除第 1 步创建的临时上传目录以释放 `/data` 空间；已装好的 Hub 本体和插件均已妥善存放在 `/data/plugin/` 中。

## 首次安装常见问题

| 遇到的情况 | 怎么处理 |
| --- | --- |
| 公钥指纹不符、签名验证失败，或安装器提示 `TRUST_ANCHOR_FINGERPRINT_MISMATCH` | 请立即停在当前步骤不要继续。向维护者重新确认发行公钥指纹后，按第 1 步从固定入口下载公钥，并从同一版本重新成对获取安装包和签名，在新建的空目录里重新验签（正式安装包也会在运行前复核内置指纹）。 |
| 安装器提示 `LAN_PASSWORD_REQUIRED` | 说明是在非交互环境中触发了首次安装：请改用交互式 root SSH 登录 NAS，回到已验签的解包目录重新执行第 3 步，并在终端提示时输入管理密码。 |
| 浏览器提示 HTTPS 证书不受信任 | 在已确认信任的 NAS root SSH 终端执行 `openssl x509 -in /data/plugin/plugin-hub/tls/lan-cert.pem -noout -fingerprint -sha256`，将输出的 SHA-256 指纹与浏览器证书详情页里的指纹逐字节比对一致后再继续。需要注意，这枚指纹只标识本机局域网 HTTPS 服务，第 1 步用到的发行公钥指纹则用于验证安装包。 |
| 安装成功，但浏览器打不开登录页 | 请检查电脑是否与 NAS 处于同一局域网、地址是否用了 `https://`、端口是否为 `18443` 以及内网 IP 是否正确；若仍无法访问，可在 SSH 运行 `systemctl status xiaomi-plugin-hub.service` 查看服务运行状态与监听错误日志。 |
| 小米客户端内找不到「社区插件市场」 | 先确认小米客户端当前登录的是安装时 `--user-id` 指定的机主账号，不要用家人或子账号登录；同时可先用局域网浏览器登录市场，核对 Hub 本身已安装并正常启动。 |
| 市场里能正常打开插件，小米客户端里却没有图标或点不开 | 请回到市场内该插件卡片的「更多操作」确认已开启固定入口；如果是小米 Windows 客户端，由于桌面端会缓存启动清单，先完全退出并重新打开客户端后再点即可。 |

若以上仍未能定位问题，可以从市场右上角菜单点击「导出诊断信息」（默认不包含任何日志且支持本地先预览，绝不会自动上传），或在页面无法打开时通过 [SSH 诊断导出命令](DEPLOYMENT.md#4-只读白名单诊断导出)生成排障快照；日常升级、故障修复与数据保留边界请参阅[维护手册](DEPLOYMENT.md#3-升级修复换钥与受控卸载)。
