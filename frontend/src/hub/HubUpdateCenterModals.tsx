import React from 'react';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { UpdateCenterDialog } from '../components/UpdateCenterDialog';
import type { UnifiedUpdateEntry } from '../lib/updateCenterState';
import type { UpdateCenterController } from './useUpdateCenter';

export interface HubUpdateCenterModalsProps {
  marketVisible: boolean;
  updateCenter: UpdateCenterController;
  safeHubIconUrl: (iconRelPath: string) => string;
}

export const HubUpdateCenterModals: React.FC<HubUpdateCenterModalsProps> = ({
  marketVisible,
  updateCenter,
  safeHubIconUrl,
}) => {
  if (!marketVisible) {
    return null;
  }

  return (
    <>
      {updateCenter.updateCenterOpen && (
        <UpdateCenterDialog
          snapshot={updateCenter.updateSnapshot}
          checkingAll={updateCenter.checkingUpdatesAll}
          checkingTargetKey={updateCenter.checkingTargetKey}
          ignoringTargetKey={updateCenter.ignoringTargetKey}
          batchBusy={updateCenter.batchUpdateBusy}
          reconnectingHub={updateCenter.reconnectingHub}
          focusedBatchId={updateCenter.updateCenterFocusBatchId}
          focusedBatchState={updateCenter.updateCenterFocusState}
          onRetryVerifyFocusedBatch={updateCenter.retryVerifyFocusedBatch}
          onClearFocusedBatch={updateCenter.clearFocusedBatch}
          coveredByNestedModal={Boolean(updateCenter.confirmCheckIgnored)}
          iconUrl={safeHubIconUrl}
          onCheckAll={updateCenter.handleCheckAllUpdates}
          onCheckSingle={async (entry: UnifiedUpdateEntry, triggerElementId: string) => {
            updateCenter.requestSingleUpdateCheck(
              entry.item.targetKey,
              entry.item.name,
              entry.item.ignoreRule?.mode ?? null,
              triggerElementId,
            );
          }}
          onSetIgnore={updateCenter.handleSetUpdateIgnore}
          onStartBatch={updateCenter.handleStartBatchUpdate}
          onCancelBatch={updateCenter.handleCancelBatchUpdate}
          onUpdateAutoConfig={updateCenter.handleUpdateAutoConfig}
          autoSaving={updateCenter.autoUpdateSaving}
          autoError={updateCenter.autoUpdateError}
          onClose={updateCenter.closeUpdateCenter}
        />
      )}

      {updateCenter.confirmCheckIgnored && (
        <HyperGlassModal
          isOpen
          modalId="confirm-check-ignored"
          nested={updateCenter.updateCenterOpen}
          triggerElementId={updateCenter.confirmCheckIgnored.triggerElementId}
          ariaLabel="确认取消永久忽略并检查更新"
          closeAriaLabel="关闭确认"
          title="确认取消永久忽略并检查更新？"
          onClose={() => updateCenter.setConfirmCheckIgnored(null)}
          footer={
            <>
              <button
                type="button"
                data-autofocus="true"
                className="hg-btn hg-btn-glass"
                onClick={() => updateCenter.setConfirmCheckIgnored(null)}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                data-testid="hg-confirm-check-ignored-btn"
                onClick={() => {
                  const targetKey = updateCenter.confirmCheckIgnored?.targetKey;
                  updateCenter.setConfirmCheckIgnored(null);
                  if (targetKey) {
                    void updateCenter.executeSingleUpdateCheck(targetKey, true);
                  }
                }}
              >
                确认继续
              </button>
            </>
          }
        >
          <p style={{ margin: 0, color: 'var(--text-primary)', lineHeight: 1.55 }}>
            {updateCenter.confirmCheckIgnored.isHub
              ? '当前 Hub 已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'
              : '当前插件已配置为永久忽略更新，检查更新将取消这一配置，继续吗？'}
          </p>
        </HyperGlassModal>
      )}
    </>
  );
};
