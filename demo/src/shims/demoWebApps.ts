import { buildLanDirectUrl as build } from '../../../frontend/src/lib/webApps';
export * from '../../../frontend/src/lib/webApps';

// A file:// demo has no hostname; the demo runtime intercepts this reserved host.
export const buildLanDirectUrl: typeof build = (card, hostname) => build(card, hostname || 'example.invalid');
