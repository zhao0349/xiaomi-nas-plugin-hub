/**
 * Minimal zero-dependency ISO-18004 QR Code matrix generator (Versions 1..10, EC Level M, Byte mode).
 * Used to render real server-issued OAuth QR URLs as inline SVG without external image requests.
 */

// Total EC-M data codewords per version 1..10
const EC_M_DATA_CODEWORDS: readonly number[] = [0, 16, 28, 44, 64, 86, 108, 124, 154, 182, 216];

// EC-M Reed-Solomon block layouts: [ecBytesPerBlock, group1Blocks, group1DataBytes, group2Blocks, group2DataBytes]
const EC_M_BLOCK_SPEC: readonly (readonly [number, number, number, number, number])[] = [
  [0, 0, 0, 0, 0],
  [10, 1, 16, 0, 0], // v1
  [16, 1, 28, 0, 0], // v2
  [26, 1, 44, 0, 0], // v3
  [18, 2, 32, 0, 0], // v4
  [24, 2, 43, 0, 0], // v5
  [16, 4, 27, 0, 0], // v6
  [18, 4, 31, 0, 0], // v7
  [22, 2, 38, 2, 39], // v8
  [22, 3, 36, 2, 37], // v9
  [26, 4, 43, 1, 44], // v10
];

const ALIGNMENT_POSITIONS: readonly (readonly number[])[] = [
  [],
  [],
  [6, 18],
  [6, 22],
  [6, 26],
  [6, 30],
  [6, 34],
  [6, 22, 38],
  [6, 24, 42],
  [6, 26, 46],
  [6, 28, 50],
];

// GF(256) with primitive polynomial 0x11d
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) {
      x ^= 0x11d;
    }
  }
  for (let i = 255; i < 512; i++) {
    GF_EXP[i] = GF_EXP[i - 255];
  }
})();

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function buildGeneratorPoly(degree: number): Uint8Array {
  let poly: Uint8Array = new Uint8Array([1]);
  for (let i = 0; i < degree; i++) {
    const next = new Uint8Array(poly.length + 1);
    const factor = GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

function rsRemainder(data: Uint8Array, ecCount: number): Uint8Array {
  const gen = buildGeneratorPoly(ecCount);
  const work = new Uint8Array(data.length + ecCount);
  work.set(data, 0);
  for (let i = 0; i < data.length; i++) {
    const coef = work[i];
    if (coef !== 0) {
      for (let j = 0; j < gen.length; j++) {
        work[i + j] ^= gfMul(gen[j], coef);
      }
    }
  }
  return work.slice(data.length);
}

const UTF8_ENCODER = new TextEncoder();

function chooseVersion(byteLen: number): number | null {
  for (let v = 1; v <= 10; v++) {
    const countBits = v <= 9 ? 8 : 16;
    const overheadBits = 4 + countBits;
    const capacityBits = EC_M_DATA_CODEWORDS[v] * 8;
    if (overheadBits + byteLen * 8 <= capacityBits) {
      return v;
    }
  }
  return null;
}

function encodeDataCodewords(bytes: Uint8Array, version: number): Uint8Array {
  const totalBytes = EC_M_DATA_CODEWORDS[version];
  const bits: number[] = [];
  const pushBits = (value: number, bitLen: number) => {
    for (let i = bitLen - 1; i >= 0; i--) {
      bits.push((value >>> i) & 1);
    }
  };
  // Byte mode indicator (0100)
  pushBits(0b0100, 4);
  pushBits(bytes.length, version <= 9 ? 8 : 16);
  for (const b of bytes) {
    pushBits(b, 8);
  }
  const maxBits = totalBytes * 8;
  const terminatorLen = Math.min(4, maxBits - bits.length);
  for (let i = 0; i < terminatorLen; i++) {
    bits.push(0);
  }
  while (bits.length % 8 !== 0) {
    bits.push(0);
  }
  const out = new Uint8Array(totalBytes);
  let byteIdx = 0;
  for (let i = 0; i < bits.length; i += 8) {
    let val = 0;
    for (let j = 0; j < 8; j++) {
      val = (val << 1) | bits[i + j];
    }
    out[byteIdx++] = val;
  }
  const pads = [0xec, 0x11];
  let padIdx = 0;
  while (byteIdx < totalBytes) {
    out[byteIdx++] = pads[padIdx & 1];
    padIdx++;
  }
  return out;
}

function buildFinalCodewordBits(data: Uint8Array, version: number): number[] {
  const [ecLen, g1Count, g1DataLen, g2Count, g2DataLen] = EC_M_BLOCK_SPEC[version];
  const dataBlocks: Uint8Array[] = [];
  const ecBlocks: Uint8Array[] = [];
  let offset = 0;
  for (let b = 0; b < g1Count; b++) {
    const slice = data.slice(offset, offset + g1DataLen);
    offset += g1DataLen;
    dataBlocks.push(slice);
    ecBlocks.push(rsRemainder(slice, ecLen));
  }
  for (let b = 0; b < g2Count; b++) {
    const slice = data.slice(offset, offset + g2DataLen);
    offset += g2DataLen;
    dataBlocks.push(slice);
    ecBlocks.push(rsRemainder(slice, ecLen));
  }

  const interleaved: number[] = [];
  const maxDataLen = Math.max(g1DataLen, g2DataLen);
  for (let i = 0; i < maxDataLen; i++) {
    for (const blk of dataBlocks) {
      if (i < blk.length) interleaved.push(blk[i]);
    }
  }
  for (let i = 0; i < ecLen; i++) {
    for (const ec of ecBlocks) {
      interleaved.push(ec[i]);
    }
  }

  const bits: number[] = [];
  for (const b of interleaved) {
    for (let bit = 7; bit >= 0; bit--) {
      bits.push((b >>> bit) & 1);
    }
  }
  return bits;
}

function drawFinderPattern(
  modules: boolean[][],
  isFunction: boolean[][],
  row: number,
  col: number,
  size: number,
): void {
  for (let dy = -1; dy <= 7; dy++) {
    for (let dx = -1; dx <= 7; dx++) {
      const y = row + dy;
      const x = col + dx;
      if (y < 0 || y >= size || x < 0 || x >= size) continue;
      const dist = Math.max(Math.abs(dx - 3), Math.abs(dy - 3));
      const dark = dx >= 0 && dx <= 6 && dy >= 0 && dy <= 6 && dist !== 2;
      modules[y][x] = dark;
      isFunction[y][x] = true;
    }
  }
}

function drawAlignmentPattern(
  modules: boolean[][],
  isFunction: boolean[][],
  cy: number,
  cx: number,
): void {
  for (let dy = -2; dy <= 2; dy++) {
    for (let dx = -2; dx <= 2; dx++) {
      const dark = Math.max(Math.abs(dx), Math.abs(dy)) !== 1;
      modules[cy + dy][cx + dx] = dark;
      isFunction[cy + dy][cx + dx] = true;
    }
  }
}

function setupFunctionPatterns(version: number): {
  modules: boolean[][];
  isFunction: boolean[][];
  size: number;
} {
  const size = version * 4 + 17;
  const modules: boolean[][] = Array.from({ length: size }, () => Array<boolean>(size).fill(false));
  const isFunction: boolean[][] = Array.from({ length: size }, () => Array<boolean>(size).fill(false));

  // Timing patterns
  for (let i = 0; i < size; i++) {
    const dark = i % 2 === 0;
    modules[6][i] = dark;
    isFunction[6][i] = true;
    modules[i][6] = dark;
    isFunction[i][6] = true;
  }

  // Three finder patterns + separators
  drawFinderPattern(modules, isFunction, 0, 0, size);
  drawFinderPattern(modules, isFunction, 0, size - 7, size);
  drawFinderPattern(modules, isFunction, size - 7, 0, size);

  // Dark module
  modules[size - 8][8] = true;
  isFunction[size - 8][8] = true;

  // Alignment patterns
  const align = ALIGNMENT_POSITIONS[version];
  for (let i = 0; i < align.length; i++) {
    for (let j = 0; j < align.length; j++) {
      const skipTopLeft = i === 0 && j === 0;
      const skipTopRight = i === 0 && j === align.length - 1;
      const skipBottomLeft = i === align.length - 1 && j === 0;
      if (!skipTopLeft && !skipTopRight && !skipBottomLeft) {
        drawAlignmentPattern(modules, isFunction, align[i], align[j]);
      }
    }
  }

  // Reserve format info areas (written after masking)
  for (let i = 0; i < 9; i++) {
    if (i !== 6) {
      isFunction[8][i] = true;
      isFunction[i][8] = true;
    }
  }
  for (let i = 0; i < 8; i++) {
    isFunction[8][size - 1 - i] = true;
  }
  for (let i = 0; i < 7; i++) {
    isFunction[size - 1 - i][8] = true;
  }

  // Version info areas for version >= 7
  if (version >= 7) {
    let rem = version;
    for (let i = 0; i < 12; i++) {
      rem = (rem << 1) ^ ((rem >>> 11) * 0x1f25);
    }
    const verBits = (version << 12) | rem;
    for (let i = 0; i < 18; i++) {
      const dark = ((verBits >>> i) & 1) === 1;
      const a = Math.floor(i / 3);
      const b = size - 11 + (i % 3);
      modules[a][b] = dark;
      isFunction[a][b] = true;
      modules[b][a] = dark;
      isFunction[b][a] = true;
    }
  }

  return { modules, isFunction, size };
}

function drawCodewords(
  modules: boolean[][],
  isFunction: boolean[][],
  codewordBits: number[],
): void {
  const size = modules.length;
  let bitIdx = 0;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let vert = 0; vert < size; vert++) {
      for (let j = 0; j < 2; j++) {
        const x = right - j;
        const upward = ((right + 1) & 2) === 0;
        const y = upward ? size - 1 - vert : vert;
        if (!isFunction[y][x]) {
          modules[y][x] = bitIdx < codewordBits.length ? codewordBits[bitIdx] === 1 : false;
          bitIdx++;
        }
      }
    }
  }
}

function applyMask(modules: boolean[][], isFunction: boolean[][], mask: number): void {
  const size = modules.length;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      if (isFunction[y][x]) continue;
      let invert = false;
      switch (mask) {
        case 0:
          invert = (x + y) % 2 === 0;
          break;
        case 1:
          invert = y % 2 === 0;
          break;
        case 2:
          invert = x % 3 === 0;
          break;
        case 3:
          invert = (x + y) % 3 === 0;
          break;
        case 4:
          invert = (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0;
          break;
        case 5:
          invert = ((x * y) % 2) + ((x * y) % 3) === 0;
          break;
        case 6:
          invert = (((x * y) % 2) + ((x * y) % 3)) % 2 === 0;
          break;
        default:
          invert = (((x + y) % 2) + ((x * y) % 3)) % 2 === 0;
          break;
      }
      if (invert) {
        modules[y][x] = !modules[y][x];
      }
    }
  }
}

function drawFormatBits(modules: boolean[][], mask: number): void {
  const size = modules.length;
  // EC Level M = 00
  const data = mask;
  let rem = data;
  for (let i = 0; i < 10; i++) {
    rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
  }
  const bits = ((data << 10) | rem) ^ 0x5412;

  for (let i = 0; i <= 5; i++) {
    modules[i][8] = ((bits >>> i) & 1) === 1;
  }
  modules[7][8] = ((bits >>> 6) & 1) === 1;
  modules[8][8] = ((bits >>> 7) & 1) === 1;
  modules[8][7] = ((bits >>> 8) & 1) === 1;
  for (let i = 9; i < 15; i++) {
    modules[8][14 - i] = ((bits >>> i) & 1) === 1;
  }

  for (let i = 0; i < 8; i++) {
    modules[8][size - 1 - i] = ((bits >>> i) & 1) === 1;
  }
  for (let i = 8; i < 15; i++) {
    modules[size - 15 + i][8] = ((bits >>> i) & 1) === 1;
  }
}

function computePenalty(modules: boolean[][]): number {
  const size = modules.length;
  let penalty = 0;

  // Rule 1: 5+ same-color in row/col
  for (let y = 0; y < size; y++) {
    let runColor = modules[y][0];
    let runLen = 1;
    for (let x = 1; x < size; x++) {
      if (modules[y][x] === runColor) {
        runLen++;
      } else {
        if (runLen >= 5) penalty += 3 + (runLen - 5);
        runColor = modules[y][x];
        runLen = 1;
      }
    }
    if (runLen >= 5) penalty += 3 + (runLen - 5);
  }
  for (let x = 0; x < size; x++) {
    let runColor = modules[0][x];
    let runLen = 1;
    for (let y = 1; y < size; y++) {
      if (modules[y][x] === runColor) {
        runLen++;
      } else {
        if (runLen >= 5) penalty += 3 + (runLen - 5);
        runColor = modules[y][x];
        runLen = 1;
      }
    }
    if (runLen >= 5) penalty += 3 + (runLen - 5);
  }

  // Rule 2: 2x2 same color blocks
  for (let y = 0; y < size - 1; y++) {
    for (let x = 0; x < size - 1; x++) {
      const c = modules[y][x];
      if (modules[y][x + 1] === c && modules[y + 1][x] === c && modules[y + 1][x + 1] === c) {
        penalty += 3;
      }
    }
  }

  // Rule 4: dark ratio deviation from 50%
  let darkCount = 0;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      if (modules[y][x]) darkCount++;
    }
  }
  const k = Math.floor(Math.abs(darkCount * 20 - size * size * 10) / (size * size));
  penalty += k * 10;
  return penalty;
}

/**
 * Encodes `text` (UTF-8 Byte mode, Versions 1..10, EC Level M) into a square QR module matrix.
 * Returns null if `text` is empty or exceeds Version 10 EC-M capacity (213 bytes).
 */
export function encodeQrMatrix(text: string): boolean[][] | null {
  if (!text) {
    return null;
  }
  const bytes = UTF8_ENCODER.encode(text);
  const version = chooseVersion(bytes.length);
  if (version === null) {
    return null;
  }

  const data = encodeDataCodewords(bytes, version);
  const bits = buildFinalCodewordBits(data, version);
  const { modules: baseModules, isFunction } = setupFunctionPatterns(version);
  drawCodewords(baseModules, isFunction, bits);

  let bestPenalty = Number.POSITIVE_INFINITY;
  let bestModules = baseModules;
  for (let mask = 0; mask < 8; mask++) {
    const candidate = baseModules.map((row) => [...row]);
    applyMask(candidate, isFunction, mask);
    drawFormatBits(candidate, mask);
    const p = computePenalty(candidate);
    if (p < bestPenalty) {
      bestPenalty = p;
      bestModules = candidate;
    }
  }
  return bestModules;
}

export function buildQrSvgPath(matrix: boolean[][]): string {
  const parts: string[] = [];
  for (let row = 0; row < matrix.length; row += 1) {
    const line = matrix[row];
    for (let col = 0; col < line.length; col += 1) {
      if (line[col]) {
        parts.push(`M${col} ${row}h1v1h-1z`);
      }
    }
  }
  return parts.join('');
}
