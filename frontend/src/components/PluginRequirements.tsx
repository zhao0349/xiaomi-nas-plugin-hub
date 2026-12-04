import type { ExtensionMetadata } from '../lib/pluginCardState';

const firstPartyUsage: Record<string, [string, string]> = {
  '115sync': ['需要 115 开放平台 App ID 和已授权的 115 账号。', '已验证插件状态和无效 App ID 提示，真实账号的上传、下载和续传待验。'],
  aliyundrivesync: ['需要阿里云盘开放平台 App ID 和已授权的阿里云盘账号。', '已验证插件状态和无效 App ID 提示，真实账号的上传、下载和续传待验。'],
  webdav: ['需要 NAS 可访问的 WebDAV 服务地址和账号。', '已在 RP05 与测试服务间验证文件上传、下载及内容一致性，外部第三方服务待验。'],
  nvr: ['需要 NAS 可访问的摄像机视频流和有可用空间的录像目录。', 'RP05 已验证录像、回看和导出。运动检测效果受目标大小、光照及摄像机关键帧间隔影响。'],
  pcbackup: ['需要 Windows x64 备份伴侣、两端网络互通及电脑上已授权的源目录。', '已验证配对、增量备份、断点续传及从 NAS 还原文件。'],
  devicemanager: ['部分传感器读数取决于 NAS 硬件与固件。', 'RP05 已验证风扇转速和存储容量采样。'],
  dockerctl: ['需要运行中的 Docker 引擎。', 'RP05 已验证容器、卷与网络管理，自定义 Compose 引擎须由机主另行授权。'],
  motrix: ['需要 NAS 可访问的下载来源和可写的下载目录。', 'RP05 已验证下载、暂停、恢复和完成。'],
  qbittorrent: ['需要可用的种子来源、网络和可写的下载目录。', 'RP05 已验证下载、暂停、恢复和完成。'],
};

export function PluginRequirements({ id, official, extension }: {
  id: string;
  official: boolean;
  extension?: ExtensionMetadata | null;
}) {
  const usage = official ? firstPartyUsage[id] : undefined;
  const fields: [string, string][] = [];
  if (usage) fields.push(['使用条件', usage[0]], ['已测范围', usage[1]]);
  if (extension) fields.push(['作者', extension.author], ['许可', extension.license],
    ['运行条件', `Hub ${extension.minHubVersion} 或更高版本 · ${extension.architecture === 'any' ? '架构无关' : extension.architecture}`]);
  return <>
    {fields.map(([label, value]) => <div className="hg-plugin-info-row" key={label}><span>{label}</span><strong>{value}</strong></div>)}
    {extension?.source?.startsWith('https://') && <div className="hg-plugin-info-row">
      <span>插件源码</span><a href={extension.source} target="_blank" rel="noopener noreferrer">{extension.source}</a>
    </div>}
  </>;
}
