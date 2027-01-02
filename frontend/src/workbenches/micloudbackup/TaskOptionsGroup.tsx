import { PreferenceGroup, PreferenceSwitchRow } from '../../components/PreferenceGroup';

export interface TaskOptionsGroupProps {
  fieldId: (suffix: string) => string;
  taskType: string;
  taskTypeLabel: (taskType: string) => string;
  isRecorder: boolean;
  isNote: boolean;
  isContact: boolean;
  isSms: boolean;
  isCalllog: boolean;
  isDrive: boolean;
  enabled: boolean;
  setEnabled: (value: boolean) => void;
  metadataSidecar: boolean;
  setMetadataSidecar: (value: boolean) => void;
  audioTagBackfillMp3: boolean;
  setAudioTagBackfillMp3: (value: boolean) => void;
  realtimeEnabled: boolean;
  setRealtimeEnabled: (value: boolean) => void;
  xmpSidecar: boolean;
  setXmpSidecar: (value: boolean) => void;
  exifBackfillJpeg: boolean;
  setExifBackfillJpeg: (value: boolean) => void;
}

export function TaskOptionsGroup({
  fieldId,
  taskType,
  taskTypeLabel,
  isRecorder,
  isNote,
  isContact,
  isSms,
  isCalllog,
  isDrive,
  enabled,
  setEnabled,
  metadataSidecar,
  setMetadataSidecar,
  audioTagBackfillMp3,
  setAudioTagBackfillMp3,
  realtimeEnabled,
  setRealtimeEnabled,
  xmpSidecar,
  setXmpSidecar,
  exifBackfillJpeg,
  setExifBackfillJpeg,
}: TaskOptionsGroupProps) {
  return (
    <div className="mcb-field">
      <PreferenceGroup recessed>
        <PreferenceSwitchRow
          id={fieldId('enabled')}
          title="启用此任务（自动触发）"
          description="开启后按定时计划自动执行同步"
          checked={enabled}
          onChange={setEnabled}
        />

        {isRecorder ? (
          <>
            <PreferenceSwitchRow
              id={fieldId('rec-json')}
              testId="mcb-rec-json-checkbox"
              title="生成无损 JSON 伴随文件"
              description="在音频旁写入 <原文件名>.json 白名单元数据，不修改原始音频字节"
              ariaLabel="生成无损 JSON 伴随文件（<原文件名>.json，默认关闭）"
              checked={metadataSidecar}
              onChange={setMetadataSidecar}
            />
            <PreferenceSwitchRow
              id={fieldId('rec-id3')}
              testId="mcb-rec-id3-checkbox"
              title="为缺少标签的 MP3 补写 ID3v2.3 标签"
              description="默认关闭；仅对不含 ID3v2 头部的有效 MP3 生效"
              ariaLabel="为缺少标签的 MP3 补写 ID3v2.3 标签（默认关闭）"
              checked={audioTagBackfillMp3}
              onChange={setAudioTagBackfillMp3}
            />
          </>
        ) : isNote || isContact || isSms ? (
          <PreferenceSwitchRow
            id={fieldId('realtime')}
            testId={`mcb-${taskType}-realtime-checkbox`}
            title="开启实时事件触发"
            description={`云端${taskTypeLabel(taskType)}变化后约 60 秒自动同步，保留定时计划兜底`}
            ariaLabel={`开启实时事件触发（云端${taskTypeLabel(taskType)}变化后约 60 秒自动同步，默认关闭）`}
            checked={realtimeEnabled}
            onChange={setRealtimeEnabled}
          />
        ) : isCalllog ? null : isDrive ? (
          <PreferenceSwitchRow
            id={fieldId('drive-realtime')}
            testId="mcb-drive-realtime-checkbox"
            title="开启实时事件触发"
            description="云端云盘变化后约 60 秒自动同步，保留定时计划兜底"
            ariaLabel="开启实时事件触发（云端云盘变化后约 60 秒自动同步，默认关闭）"
            checked={realtimeEnabled}
            onChange={setRealtimeEnabled}
          />
        ) : (
          <>
            <PreferenceSwitchRow
              id={fieldId('album-realtime')}
              testId="mcb-realtime-checkbox"
              title="开启实时事件触发"
              description="云端相册变化后约 60 秒自动同步，保留定时计划兜底"
              ariaLabel="开启实时事件触发（云端相册变化后约 60 秒自动同步，默认关闭）"
              checked={realtimeEnabled}
              onChange={setRealtimeEnabled}
            />
            <PreferenceSwitchRow
              id={fieldId('album-xmp')}
              testId="mcb-xmp-checkbox"
              title="生成无损 XMP 伴随文件"
              description="与原文件并排写入 <原文件名>.xmp 元数据，不修改原文件字节"
              ariaLabel="生成无损 XMP 伴随文件（<原文件名>.xmp，默认关闭）"
              checked={xmpSidecar}
              onChange={setXmpSidecar}
            />
            <PreferenceSwitchRow
              id={fieldId('album-exif')}
              testId="mcb-exif-checkbox"
              title="为缺少拍摄时间的 JPEG 补写 EXIF"
              description="补写 DateTimeOriginal（默认关闭；不修改视频 / HEIC / RAW）"
              ariaLabel="为缺少拍摄时间的 JPEG 补写 EXIF DateTimeOriginal（默认关闭）"
              checked={exifBackfillJpeg}
              onChange={setExifBackfillJpeg}
            />
          </>
        )}
      </PreferenceGroup>

      {isRecorder && metadataSidecar ? (
        <p className="mcb-field-hint">
          在音频文件旁写入录音时间、时长、分类、联系人/号码与备注等白名单元数据，不包含任何加密字段，也不修改原始音频字节。
        </p>
      ) : null}
      {isRecorder && audioTagBackfillMp3 ? (
        <p className="hg-modal-warn-box" style={{ margin: 0 }}>
          仅对不含 ID3v2 头部的有效 MP3 生效（自动跳过 M4A / AAC / AMR / WAV 等非 MP3 格式）。改写文件字节会导致本地 SHA-1 与云端不一致，后续去重与深度校验将使用账本记录的落盘 SHA-1（disk_sha1）。
        </p>
      ) : null}
      {!isRecorder && !isCalllog && realtimeEnabled ? (
        <p className="mcb-field-hint">
          {isNote || isContact || isSms
            ? '与云相册/云盘共用单账号小米推送长连接（MiPush）'
            : isDrive
              ? '与云相册共用单账号小米推送长连接（MiPush，监听 micloud.cloud.disk.sync）'
              : '基于小米云原生推送长连接（MiPush）'}
          ，自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
          {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
        </p>
      ) : null}
      {!isRecorder && !isNote && !isContact && !isSms && !isCalllog && !isDrive && xmpSidecar ? (
        <p className="mcb-field-hint">
          与原始媒体文件并排写入拍摄时间、相册名及可用相机/地理信息，不修改原文件字节（保持 SHA-1 不变）。对已有任务仅作用于后续新同步及校验补拉的文件。
        </p>
      ) : null}
      {!isRecorder && !isNote && !isContact && !isSms && !isCalllog && !isDrive && exifBackfillJpeg ? (
        <p className="hg-modal-warn-box" style={{ margin: 0 }}>
          仅对缺少 DateTimeOriginal 的 JPEG 生效（不修改视频/HEIC/RAW）。改写文件字节会导致本地文件 SHA-1 与云端不一致，后续去重将仅依赖本地同步账本。
        </p>
      ) : null}
    </div>
  );
}
