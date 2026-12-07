export * from '../../../frontend/src/lib/navigation';

export function detectFrontendHostChannel() {
  return 'lan_browser' as const;
}
