# Docker 控制台（`dockerctl`）专项安全规范

本文件定义第一方插件 **Docker 控制台（`dockerctl`）** 独有的权限模型、原厂资源保护边界、编排安全契约与外部资源生命周期原则。全仓通用认证、会话与确认原则见 `docs/SECURITY_ARCHITECTURE.md`，小米 NAS 宿主机与固件 Docker 限制见 `docs/RUNTIME_CONSTRAINTS.md`。

## 1. 双模式权限模型与授权边界

由于 `dockerctl` 直接对接宿主机 Docker Daemon，具备触及宿主机系统资源的潜力，本插件将运行能力划分为**普通编排模式**与 **宿主级权限模式**（当前已完成代码实现与离线/CI 测试验证，待 RP05 真机回归），两者具有不同的信任边界：

| 维度 | 普通编排模式（默认基线） | 宿主级权限模式（P1 已实现，待 RP05 实机验收） |
| --- | --- | --- |
| 默认状态 | 启用 | 关闭（`DISABLED`） |
| 权限授予方式 | 随正常管理会话可用 | 须经机主通过 `root SSH` 带外明确授权 |
| Compose 安全限制 | 严格限制危险配置与宿主机暴露 | 放宽普通编排边界以允许宿主级能力（按影响分组展示并须知情确认） |
| 项目主动破坏原厂资源 | 禁止（含 `miot_central`、`/data/docker`、`/nas/pool0/*/bak`） | 禁止（含 `miot_central`、`/data/docker`、`/nas/pool0/*/bak`） |
| 容器自身的宿主机能力 | 受限于普通编排隔离边界 | 取决于实际授予的宿主级能力 |
| 安全保护承诺 | 在受控编排边界内提供隔离保护 | 不承诺超出实际隔离能力的容器行为约束 |

### 三层授权职责与宿主级三态契约（已实现离线/CI 基线）

面向单机主确需部署依赖高权限能力（如 `host` 网络、宿主机设备直通、高危内核能力、超出常规数据池的宿主机路径挂载或执行非官方可信摘要的宿主二进制）的场景，授权体系严格分为三层，各自解决不同问题、互不替代：

1. **普通管理认证**：确认当前请求来自合法机主管理会话。
2. **`root SSH` 宿主级授权（`DISABLED → PENDING → ENABLED`）**：
   - 状态持久化于 `/data/backup/plugins/dockerctl/state/host-privilege.json`（`0600` 私有文件，符号链接、异常权限或损坏 JSON 均 fail-closed 回落为 `DISABLED`）；服务端与 CLI 每次实时从磁盘读取状态，无需重启服务即可生效。
   - **Web 端仅可发起申请与撤销**：`POST /api/host-privilege/request` 生成 10 分钟（600 秒）单次随机挑战码并切换至 `PENDING`；`POST /api/host-privilege/revoke` 可一键撤销回 `DISABLED`；HTTP 接口严禁提供将状态置为 `ENABLED` 的入口。
   - **`root SSH` CLI 独占提权**：`python3 /data/plugin/dockerctl/current/server.py host-privilege <status|approve|enable|revoke>`（`approve` 与 `enable` 严格校验 `os.geteuid() == 0`；默认持久化直至手动撤销或 `cleanMode=config/all` 清理 `state/`，亦支持可选 `--ttl-hours <N>` 定时自动过期）。
3. **具体高影响操作确认**：处于 `ENABLED` 时，触发越出普通边界的 Compose 部署或非官方摘要自定义 Compose 二进制安装将返回 `409 HOST_PRIVILEGE_CONFIRM_REQUIRED`，附带按真实能力分组的 `findings` 清单与隔离边界提示；仅当请求携带 `confirmHostPrivilege: true` 且**在后台加锁执行前实时复核宿主机状态仍为 `ENABLED`** 后方可执行（首次 `409` 不得创建目录、候选配置或后台任务）。

围绕上述三层结构，宿主级权限模式遵守以下契约：

- **可信宿主侧状态与带外提权**：网页二次确认仅用于防误操作，不能替代宿主级权限授予；授权状态来源可信宿主侧文件，普通管理会话及普通编排操作均不得自行完成 `PENDING → ENABLED` 或间接篡改授权状态。
- **单一统一审计与不建细粒度权限状态机**：Compose 普通模式与宿主级权限模式共享同一结构化 AST 审计器 `audit_and_rewrite_compose_yaml`，不拆分为两套审计实现，也不为各类能力单独建设权限状态机；正常编排在 `ENABLED` 下仍无需额外确认；宿主级模式放宽仅在审计阶段允许高权限编排配置与安全扩展字段，决不削弱 YAML/JSON 严格解析、未转义 `${...}` 变量插值拦截、`build:` / `env_file:` 拒绝、参数数组执行、子进程敏感环境变量剥离与候选提交锁。
- **可撤销性与存量资源边界**：机主可随时撤销宿主级授权，恢复普通编排模式（`DISABLED`）。宿主级授权以**实际加锁执行前的有效状态**为准：撤销后队列中尚未执行的高权限部署须即时中止并回滚候选文件，已安装的非官方摘要 Compose 引擎亦不得在撤销后继续探测或执行（保留磁盘文件，拒绝执行并返回 `403 COMPOSE_ENGINE_UNTRUSTED`）。对于已经运行的容器及已产生的外部资源变更，其既有权限不会因管理面授权撤销而自动收回，项目不自动停止、删除或销毁存量容器。

## 2. 保护边界与真实隔离能力

为避免对安全能力作出超出技术事实的承诺，必须严格区分以下三类权限范围：

### 2.1 项目自身可控的管理操作红线（两种模式均强制执行）

无论处于普通编排模式还是宿主级权限模式，`dockerctl` 服务端自身发出的管理操作与项目行为必须始终遵守以下约束：

1. **保护原厂核心系统容器（`miot_central`）**：
   - 禁止通过管理接口、批量操作、`container_name` 冒名、`network_mode: container:miot_central` 或 `volumes_from` 操控/停删 `miot_central`，或将其重启策略降级为非 `always`；识别逻辑覆盖名称、多别名及完整/短/前缀 ID。
   - **重启操作边界**：允许在显式确认（`confirmProtectedRestart: true`，否则 `409 PROTECTED_CONTAINER_CONFIRM_REQUIRED`）下重启 `miot_central`。
2. **禁止直接触碰或代管受保护系统与备份路径（规范化真实路径校验）**：
   - 项目不得修改 `/data/docker` 固件原厂分区，也不得枚举、写入或允许 Compose 直接挂载 `/data/docker`（及子路径）与 `/nas/pool0/*/bak`（及子路径）；路径校验同时检查规范化 POSIX 逻辑路径（覆盖 `/nas/pool0/10001/bak`、`..` 等别名）与宿主机 `realpath`/`resolve` 真实路径（拦截指向受保护目录的符号链接），违规一律返回 `403 PROTECTED_HOST_PATH_DENIED`。
   - 对宿主级模式允许的数据池外普通宿主机路径，**严禁代用户自动 `mkdir`**，且审计器会将其统一改写为长语法对象并强制锁定 `bind.create_host_path: false`（同时拒绝显式配置 `bind.create_host_path: true`），防止容器引擎在数据池外自动建目录。
3. **保护原厂数据池权限结构**：自动创建的常规绑定目录锚定于 `/nas/pool0/<owner>/data` 既有属主、属组与权限结构。数据池内的绑定挂载也遵守显式的 `bind.create_host_path: false`。会传播挂载事件或更改宿主文件 SELinux 标签的选项须由机主确认。
4. **CLI 执行与环境变量隔离**：调用 Docker / Compose CLI 全程采用参数数组执行（禁止 shell 拼接），并剥离宿主机与服务进程中的敏感环境变量与 `DOCKER_CLI_PLUGINS_EXTRA_DIRS`。
5. **机主直接管理卷与网络**：已认证的机主可创建普通命名卷和 bridge 网络。建卷只接受名称；建网可指定 IPv4 子网、该子网中的网关及 `internal`。服务仅调用 Docker CLI，不执行宿主防火墙或 NAT 命令。删除操作按目标检查运行中和已停止的容器；被占用的资源不能删除，`miot_central` 使用的卷与网络在两种模式下均受保护。Docker 内置网络、Swarm ingress / `docker_gwbridge` 和 NAS 的 `miot_internal` 也受保护。普通用户创建的 `internal` 网络仍按实际占用判断。卸载和两档清理均保留用户卷与网络。

### 2.2 普通编排模式的容器隔离基线（当前已实现）

- **结构化编排审计**：对用户提交的 Compose 定义执行结构化 AST 解析审计，拦截未转义变量插值、非字面量安全选项与危险能力提升。
- **按能力与风险评估，不堆砌应用特例**：普通编排模式应尽量满足常见 Docker 应用需求，其允许范围须根据具体能力本身的风险统一判定，**不得针对特定第三方应用不断积累硬编码安全特例**。
- **卷、网络与挂载隔离**：默认禁止顶层命名卷与网络声明 `external` 接管既有非受管全局资源，命名卷按编排栈命名空间隔离并附加归属标签；宿主机绑定挂载默认锚定于已授权的数据池常规业务目录树内，拦截路径穿越与符号链接逃逸。

### 2.3 宿主级权限模式下的真实信任边界

- 一旦机主经 `root SSH` 明确授予容器宿主级能力（例如暴露 rootful Docker Socket、挂载危险宿主机目录或父级目录、启用特权或高危内核能力），获得这些能力的容器在客观上可能具备接近宿主机 root 的控制权，从而能够绕过 `dockerctl` 接口直接影响 `miot_central`、访问上级目录下的 `bak` 或修改宿主机文件权限。
- 本项目**不宣称**在授予等效 root 能力后仍能绝对限制容器自身行为，也不为此建设复杂的容器运行期行为监控框架或通用沙箱。项目职责是确保自身不主动破坏原厂资源，并在授权与执行前如实揭示权限性质及可能突破的隔离边界，由机主知情决策。

## 3. 部署一致性与外部资源生命周期

- **定义文件原子提交不等于外部资源事务化**：同一编排栈部署串行互斥；更新已有栈时采用候选定义暂存，仅在引擎执行成功后原子切换正式 `compose.yaml`，并在重启后继续保留未确认部署状态供核对。但须明确：**`compose.yaml` 的原子提交不代表 Docker 外部资源变更具备完整事务回滚能力**。若部署中途失败或中断，Docker 引擎可能已创建或修改部分容器、网络或卷；项目负责如实保留可供机主核对的实际状态，不宣称已自动恢复全部外部资源。
- **插件生命周期与受管组件、用户资产解耦**：
  - **默认行为与第一档（`config` / `--clean-config`）**：默认安装、升级、回退与卸载仅管理插件程序、服务与入口资源，完整保留 `/data/backup/plugins/dockerctl/state/`、`/data/backup/plugins/dockerctl/compose/` 与 `/data/plugin/dockerctl/bin/`；勾选第一档 `config` 时仅额外清理 `state/`，仍保留 `compose/` 与受管 Compose 二进制。
  - **第二档显式彻底清理（`all` / `--clean-all`）**：仅在机主显式选择并确认第二档时，在清理 `state/` 的同时一并清理 `/data/backup/plugins/dockerctl/compose` 与 `/data/plugin/dockerctl/bin`。
  - **用户 Docker 资产与数据池永久豁免**：无论任何安装/卸载/清理档位，**严禁自动删除用户的容器、镜像、存储卷、网络或 `/nas/pool0` 用户数据**；主动删除容器、镜像、卷或网络属于独立的用户显式操作。

## 4. 受管 Compose 引擎与宿主机网络边界

- **受管 Compose 二进制不得成为宿主级授权旁路**：
  - 仓库不捆绑 `docker-compose` 二进制；在线拉取至项目自有目录（`/data/plugin/dockerctl/bin/docker-compose`）时，须使用 HTTPS、系统 CA 校验、SSRF/重定向防护，核验目标二进制匹配当前宿主机架构（RP05 当前为 AArch64）并通过可执行冒烟检查后原子替换。
  - 按来源信任级别划分所需授权边界：

| Compose 二进制来源 | 摘要来源标识 (`digestTrustSource`) | 所需授权模式 | 信任边界说明 |
| --- | --- | --- | --- |
| 官方默认源 / 自定义镜像源（匹配官方可信摘要） | `official_trusted` | 普通编排模式 | 以项目预先锁定的官方 SHA-256 建立完整性与来源信任；无需宿主级二次确认 |
| 自定义 HTTPS 源（用户提供非官方 64 位 SHA-256） | `host_privileged_user_sha256` | 宿主级权限模式 + `confirmHostPrivilege: true` | 下载前拦截：仅校验下载一致性，不能独立证明发布者可信 |
| 自定义 HTTPS 源（用户留空 SHA-256，实际非官方） | `host_privileged_recorded_sha256` | 宿主级权限模式 + `confirmHostPrivilege: true` + `confirmedSha256` | 首次下载后计算实测摘要并经 `409` 返回 `actualSha256` 供确认；二次请求重下载必须携带并匹配 `confirmedSha256` 才记录防篡改，绝不在未绑定确认前执行 `version` 冒烟 |

- **信任校验覆盖完整执行链路**：
  - 安装期执行顺序硬门禁：非官方二进制在确认宿主机实时状态为 `ENABLED`、携带 `confirmHostPrivilege: true` 且（对 `host_privileged_recorded_sha256`）重下载实测 SHA-256 与请求携带的 `confirmedSha256` 一致前，**严禁执行任何目标二进制命令（含 `version` 冒烟）**；若重下载摘要发生变化则拒绝执行并重新返回 `409` 要求核对最新 `actualSha256`；实际落盘置换前须再次复核 `ENABLED`。
  - 探测与执行期实时落盘核验：`_verify_managed_compose_binary` 每次实时计算磁盘二进制 SHA-256，决不在不匹配时自动回写覆盖 `compose-engine-meta.json`。非官方来源二进制仅在 `host-privilege.json` 实时处于 `ENABLED` 且与元数据记录完全一致时才允许执行；一旦撤销回 `DISABLED`，立即拒绝探测与执行（`403 COMPOSE_ENGINE_UNTRUSTED`），同时保留磁盘文件以便重新开启后恢复或由机主手动卸载。
  - 原生与外部路径安全：宿主机原生 Compose 插件与外部已安装的 Compose 引擎均须通过 root 属主、非组/全局可写的系统路径校验，且原生分支直接按已校验的绝对路径 `[native_bin, ...]` 执行，绕过 Docker CLI 插件发现机制并剥离环境变量 `DOCKER_CLI_PLUGINS_EXTRA_DIRS`。
- **验证状态边界**：P0 普通模式收口与 P1 宿主级模式（含三档摘要信任）均已完成代码实现、离线单元测试、HTTP 集成测试及前端构建门禁验证；**真实设备上的完整实机验收（含 RP05 回归）尚待机主授权后执行**。
- **宿主机网络不静默变更**：即使固件 `dockerd` 以 `"iptables": false` 运行，`dockerctl` 也不得在发现容器无法出网时自行修改宿主机防火墙或 NAT 规则；可选 `docker0` 出网 NAT 属于独立、默认关闭且须机主显式授权的能力（见 `docs/RUNTIME_CONSTRAINTS.md`）。
