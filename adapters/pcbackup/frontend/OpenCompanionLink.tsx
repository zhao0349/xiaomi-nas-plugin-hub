import { useState } from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';

export function OpenCompanionLink() {
  const [requested, setRequested] = useState(false);
  return (
    <>
      <a
        className="hg-btn hg-btn-sm"
        href="xmhub-pcbackup://open"
        onClick={() => setRequested(true)}
      >
        <HyperGlassIcon name="open-external" size={14} />
        打开 Windows 伴侣
      </a>
      {requested && (
        <small role="status">
          如有提示，请允许打开伴侣。网页无法确认启动结果。若未弹出窗口，可从解压目录手动启动。
        </small>
      )}
    </>
  );
}
