function makeCoverSvg(bgA: string, bgB: string, accent: string, title: string, subtitle: string): string {
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 320">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="${bgA}"/>
      <stop offset="100%" stop-color="${bgB}"/>
    </linearGradient>
  </defs>
  <rect width="320" height="320" rx="28" fill="url(#g)"/>
  <circle cx="160" cy="140" r="82" fill="none" stroke="${accent}" stroke-width="2.5" opacity="0.55"/>
  <circle cx="160" cy="140" r="56" fill="none" stroke="${accent}" stroke-width="1.5" opacity="0.35"/>
  <circle cx="160" cy="140" r="24" fill="${accent}" opacity="0.85"/>
  <circle cx="160" cy="140" r="8" fill="${bgA}"/>
  <text x="160" y="258" text-anchor="middle" fill="#ffffff" font-family="system-ui, sans-serif" font-size="20" font-weight="600">${title}</text>
  <text x="160" y="284" text-anchor="middle" fill="rgba(255,255,255,0.72)" font-family="system-ui, sans-serif" font-size="13">${subtitle}</text>
</svg>`;
}

export const SONGLOFT_COVER_SVGS: readonly string[] = [
  makeCoverSvg('#1e3a8a', '#0f172a', '#60a5fa', 'Midnight Studio', 'FLAC · 24bit / 96kHz'),
  makeCoverSvg('#065f46', '#064e3b', '#34d399', 'Morning Breeze', 'Hi-Res Lossless'),
  makeCoverSvg('#7c2d12', '#431407', '#fb923c', 'Acoustic Session', 'Warm Analog Cut'),
  makeCoverSvg('#581c87', '#1e1b4b', '#c084fc', 'City Lights FM', 'Master Tape Edition'),
];
