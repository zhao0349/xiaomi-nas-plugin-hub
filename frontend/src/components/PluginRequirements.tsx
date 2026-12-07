import { buildPluginMetadataRows, type ExtensionMetadata } from '../lib/pluginCardState';

export function PluginRequirements({ official = false, extension }: {
  official?: boolean;
  extension?: ExtensionMetadata | null;
}) {
  const { fields, sourceUrl } = buildPluginMetadataRows(extension, official);
  return <>
    {fields.map(([label, value]) => <div className="hg-plugin-info-row" key={label}><span>{label}</span><strong>{value}</strong></div>)}
    {sourceUrl && <div className="hg-plugin-info-row">
      <span>插件源码</span><a href={sourceUrl} target="_blank" rel="noopener noreferrer">{sourceUrl}</a>
    </div>}
  </>;
}
