# 上游与调查基线

调查日期：2026-11-06。以下为本次远程源码读取返回的基线，不代表设备安装版本。开始导入前确认提交仍可获取，记录使用版本及许可结论。

| 上游 | 调查提交 | 用途 |
| --- | --- | --- |
| [lvmaple/minas_plugin](https://github.com/lvmaple/minas_plugin) | 3f53223f5325742cc48876ffd1f786c066e5603d | sysmon、dockerctl、pcbackup、motrix 业务与部署参考 |
| [nijez/xiaomi-nas-plugin-market](https://github.com/nijez/xiaomi-nas-plugin-market) | 8cce2f1340ab07221072abad272beee5e0f9c715 | 社区市场、签名目录、bundle-v1 安装管理 |

## 已读关键资料

- [市场 README](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/README.md)：RP05 验证范围、云盘授权要求、候选版限制。
- [市场构建说明](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/BUILD.md)：ARM64、签名身份和构建依赖。
- [包定义](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-community-app-store/scripts/build_repository.py)、[manifest schema](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-community-app-store/schemas/manifest-v1.schema.json)。
- [注册脚本](https://github.com/nijez/xiaomi-nas-plugin-market/blob/8cce2f1340ab07221072abad272beee5e0f9c715/projects/xiaomi-community-app-store/deploy/register_plugin.py)：合并条目及 ID 检查；原子替换文件不等于跨进程锁。
- [PC 备份说明](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-pcbackup/README.md)：客户端桥接、状态迁移和重启恢复。
- [Motrix 说明](https://github.com/lvmaple/minas_plugin/blob/3f53223f5325742cc48876ffd1f786c066e5603d/xiaomi-nas-plugin-motrix/README.md)：容器、Unix socket 代理与恢复锁。

## 默认配置调查

| 插件 | 数字 ID | 声明端口 |
| --- | --- | --- |
| sysmon | 98 | 9301 |
| dockerctl | 97 | 9302 |
| pcbackup | 96 | 9303 |
| motrix | 95 | 8080 |
| communitystore | 11002 | 18119 |
| devicemanager | 11001 | 18080 |
| 115sync | 1000 | 18115 |
| aliyundrivesync | 1002 | 18117 |
| webdav | 11003 | 18120 |
| qbittorrent | 11004 | 18122 |

这里只比较元数据和包定义，不包含所有内部监听、容器映射、设备已占用端口。不得据此宣布完全无冲突。

## 许可与来源

本次没有完成许可证审计，未授予上游代码任何新许可证。本仓库暂不添加覆盖全仓库的 LICENSE。M0 核对仓库级许可、各组件许可、图标及二进制再分发条件；缺少明确授权时记录为该组件导入/分发阻塞，继续其他独立工作，不视为自动允许复制。复用后保留原作者、许可证、NOTICE 和来源提交，分别记录本项目改动。

## 已知限制

市场当前为测试发布；qB 未完成维护者真机下载验收，WebDAV 为候选版；云盘需要各自获批应用。minas_plugin 的部分测试和部署记录仅证明上游环境。上述记录不构成本项目设备兼容性结论。
