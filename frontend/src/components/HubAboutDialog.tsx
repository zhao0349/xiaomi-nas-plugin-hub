import { useEffect, useState } from 'react';
import marketIcon from '../../../assets/icons/hub-store.svg?inline';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';
import { PreferenceGroup, PreferenceRow } from './PreferenceGroup';

interface Props {
  isOpen?: boolean;
  apiUrl: string;
  currentVersion?: string;
  buildHeaders: (json?: boolean, csrf?: boolean) => Record<string, string>;
  onAuthExpired: (message: string) => void;
  onClose: () => void;
}

const author = 'zhao0349';
const authorUrl = `https://github.com/${author}`;
const project = 'xiaomi-nas-plugin-hub';

export function HubAboutDialog({
  isOpen = true,
  apiUrl,
  currentVersion,
  buildHeaders,
  onAuthExpired,
  onClose,
}: Props) {
  const [loadedVersion, setLoadedVersion] = useState<string>(currentVersion || '');
  const [loading, setLoading] = useState<boolean>(!currentVersion);

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    if (currentVersion) {
      setLoadedVersion(currentVersion);
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    fetch(apiUrl, {
      method: 'GET',
      headers: buildHeaders(false, false),
      credentials: 'same-origin',
      cache: 'no-store',
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 401) {
          if (!controller.signal.aborted) {
            onAuthExpired('登录会话已失效，请重新登录。');
          }
          return;
        }
        const result = await response.json().catch(() => null);
        if (!controller.signal.aborted && response.ok && result?.ok && typeof result.currentVersion === 'string') {
          setLoadedVersion(result.currentVersion);
        }
      })
      .catch(() => {
        // Keep graceful fallback version message when offline
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [apiUrl, buildHeaders, currentVersion, isOpen, onAuthExpired]);

  return (
    <HyperGlassModal
      isOpen={isOpen}
      modalId="hub-about"
      triggerElementId="hubMoreMenuBtn"
      closeButtonAutoFocus
      ariaLabel="关于 Xiaomi NAS Plugin Hub"
      closeAriaLabel="关闭关于"
      onClose={onClose}
      title={
        <span className="hub-about-identity">
          <img src={marketIcon} width={54} height={54} alt="" />
          <span>Xiaomi NAS Plugin Hub
            <small>
              {loadedVersion
                ? `当前 Hub 版本 ${loadedVersion}`
                : loading
                  ? '正在读取 Hub 版本…'
                  : 'Hub 版本暂不可用'}
            </small>
          </span>
        </span>
      }
    >
      <PreferenceGroup className="hub-about-details" recessed>
        <PreferenceRow
          title="作者"
          value={(
            <a href={authorUrl} target="_blank" rel="noopener noreferrer">
              <span>{author}</span><HyperGlassIcon name="open-external" size={13} />
            </a>
          )}
        />
        <PreferenceRow
          title="开源地址"
          value={(
            <a href={`${authorUrl}/${project}`} target="_blank" rel="noopener noreferrer">
              <span>github.com/<wbr />{author}/<wbr />{project}</span><HyperGlassIcon name="open-external" size={13} />
            </a>
          )}
        />
        <PreferenceRow
          title="开源协议"
          value={<code>GPL-v3-only</code>}
        />
      </PreferenceGroup>
    </HyperGlassModal>
  );
}
