'use strict';

/* Avalon v3.5 Zero-Dependency Pure-JS ISO/IEC 18004 QR Code SVG Generator (web/qr-svg.js)
 * Supports Byte mode Versions 1..20 (up to 666 bytes @ ECC-M, 858 bytes @ ECC-L),
 * effortlessly encoding avalon-pair://v1/... keys (typically 250-450 bytes).
 * Strict CSP compliant: document.createElementNS only, zero inline styles, zero HTML injection.
 */
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';

  // GF(256) arithmetic with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
  const GF_EXP = new Uint8Array(512);
  const GF_LOG = new Uint8Array(256);
  (() => {
    let x = 1;
    for (let i = 0; i < 255; i++) {
      GF_EXP[i] = x;
      GF_LOG[x] = i;
      x <<= 1;
      if (x & 0x100) x ^= 0x11d;
    }
    for (let i = 255; i < 512; i++) {
      GF_EXP[i] = GF_EXP[i - 255];
    }
  })();

  function gfMul(a, b) {
    if (a === 0 || b === 0) return 0;
    return GF_EXP[GF_LOG[a] + GF_LOG[b]];
  }

  const RS_POLY_CACHE = new Map();
  function rsGeneratorPoly(ecCount) {
    if (RS_POLY_CACHE.has(ecCount)) return RS_POLY_CACHE.get(ecCount);
    let poly = new Uint8Array([1]);
    for (let i = 0; i < ecCount; i++) {
      const next = new Uint8Array(poly.length + 1);
      const factor = GF_EXP[i];
      for (let j = 0; j < poly.length; j++) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], factor);
      }
      poly = next;
    }
    RS_POLY_CACHE.set(ecCount, poly);
    return poly;
  }

  function rsComputeRemainder(data, ecCount) {
    const gen = rsGeneratorPoly(ecCount);
    const rem = new Uint8Array(ecCount);
    for (let i = 0; i < data.length; i++) {
      const factor = data[i] ^ rem[0];
      for (let j = 0; j < ecCount - 1; j++) {
        rem[j] = rem[j + 1] ^ gfMul(gen[j + 1], factor);
      }
      rem[ecCount - 1] = gfMul(gen[ecCount], factor);
    }
    return rem;
  }

  // Alignment pattern centers for Versions 1..20 (ISO/IEC 18004 Annex E)
  const ALIGNMENT_CENTERS = Object.freeze([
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
    [6, 30, 54],
    [6, 32, 58],
    [6, 34, 62],
    [6, 26, 46, 66],
    [6, 26, 48, 70],
    [6, 26, 50, 74],
    [6, 30, 54, 78],
    [6, 30, 56, 82],
    [6, 30, 58, 86],
    [6, 34, 62, 90],
  ]);

  // RS block tables for Versions 1..20: [ecPerBlock, g1Count, g1Data, g2Count, g2Data]
  // Verified against ISO/IEC 18004 Table 9.
  const RS_BLOCKS = Object.freeze({
    L: [
      null,
      [7, 1, 19, 0, 0],
      [10, 1, 34, 0, 0],
      [15, 1, 55, 0, 0],
      [20, 1, 80, 0, 0],
      [26, 1, 108, 0, 0],
      [18, 2, 68, 0, 0],
      [20, 2, 78, 0, 0],
      [24, 2, 97, 0, 0],
      [30, 2, 116, 0, 0],
      [18, 2, 68, 2, 69],
      [20, 4, 81, 0, 0],
      [24, 2, 92, 2, 93],
      [26, 4, 107, 0, 0],
      [30, 3, 115, 1, 116],
      [22, 5, 87, 1, 88],
      [24, 5, 98, 1, 99],
      [28, 1, 107, 5, 108],
      [30, 5, 120, 1, 121],
      [28, 3, 113, 4, 114],
      [28, 3, 107, 5, 108],
    ],
    M: [
      null,
      [10, 1, 16, 0, 0],
      [16, 1, 28, 0, 0],
      [26, 1, 44, 0, 0],
      [18, 2, 32, 0, 0],
      [24, 2, 43, 0, 0],
      [16, 4, 27, 0, 0],
      [18, 4, 31, 0, 0],
      [22, 2, 38, 2, 39],
      [22, 3, 36, 2, 37],
      [26, 4, 43, 1, 44],
      [30, 1, 50, 4, 51],
      [22, 6, 36, 2, 37],
      [22, 8, 37, 1, 38],
      [24, 4, 40, 5, 41],
      [24, 5, 41, 5, 42],
      [28, 7, 45, 3, 46],
      [28, 10, 46, 1, 47],
      [26, 9, 43, 4, 44],
      [26, 3, 44, 11, 45],
      [26, 3, 41, 13, 42],
    ],
    Q: [
      null,
      [13, 1, 13, 0, 0],
      [22, 1, 22, 0, 0],
      [18, 2, 17, 0, 0],
      [26, 2, 24, 0, 0],
      [18, 2, 15, 2, 16],
      [24, 4, 19, 0, 0],
      [18, 2, 14, 4, 15],
      [22, 4, 18, 2, 19],
      [20, 4, 16, 4, 17],
      [24, 6, 19, 2, 20],
      [28, 4, 22, 4, 23],
      [26, 4, 20, 6, 21],
      [24, 8, 20, 4, 21],
      [20, 11, 16, 5, 17],
      [30, 5, 24, 7, 25],
      [24, 15, 19, 2, 20],
      [28, 1, 22, 15, 23],
      [28, 17, 22, 1, 23],
      [26, 17, 21, 4, 22],
      [30, 15, 24, 5, 25],
    ],
    H: [
      null,
      [17, 1, 9, 0, 0],
      [28, 1, 16, 0, 0],
      [22, 2, 13, 0, 0],
      [16, 4, 9, 0, 0],
      [22, 2, 11, 2, 12],
      [28, 4, 15, 0, 0],
      [26, 4, 13, 1, 14],
      [26, 4, 14, 2, 15],
      [24, 4, 12, 4, 13],
      [28, 6, 15, 2, 16],
      [24, 3, 12, 8, 13],
      [28, 7, 14, 4, 15],
      [22, 12, 11, 4, 12],
      [24, 11, 12, 5, 13],
      [24, 11, 12, 7, 13],
      [30, 3, 15, 13, 16],
      [28, 2, 14, 17, 15],
      [28, 2, 14, 19, 15],
      [26, 9, 13, 16, 14],
      [28, 15, 15, 10, 16],
    ],
  });

  // Format indicator bits for ECC levels: L=01, M=00, Q=11, H=10
  const ECC_FORMAT_BITS = Object.freeze({L: 1, M: 0, Q: 3, H: 2});

  function totalDataCodewords(version, ecc) {
    const spec = RS_BLOCKS[ecc]?.[version];
    if (!spec) return 0;
    return spec[1] * spec[2] + spec[3] * spec[4];
  }

  function byteCapacity(version, ecc) {
    const totalBytes = totalDataCodewords(version, ecc);
    const headerBits = version <= 9 ? 12 : 20; // 4-bit mode + 8/16-bit length
    return Math.floor((totalBytes * 8 - headerBits) / 8);
  }

  function selectVersionAndEcc(byteLen, preferredEcc = 'M') {
    const norm = ['L', 'M', 'Q', 'H'].includes(String(preferredEcc || '').toUpperCase())
      ? String(preferredEcc).toUpperCase()
      : 'M';
    for (let v = 1; v <= 20; v++) {
      if (byteLen <= byteCapacity(v, norm)) return {version: v, ecc: norm};
    }
    if (norm !== 'L') {
      for (let v = 1; v <= 20; v++) {
        if (byteLen <= byteCapacity(v, 'L')) return {version: v, ecc: 'L'};
      }
    }
    throw new RangeError(`QR payload too large (${byteLen} bytes > 858 bytes limit)`);
  }

  function utf8Bytes(text) {
    const str = String(text ?? '');
    if (typeof TextEncoder === 'function') {
      return new TextEncoder().encode(str);
    }
    const out = [];
    for (let i = 0; i < str.length; i++) {
      let code = str.charCodeAt(i);
      if (code < 0x80) {
        out.push(code);
      } else if (code < 0x800) {
        out.push(0xc0 | (code >> 6), 0x80 | (code & 0x3f));
      } else if ((code & 0xfc00) === 0xd800 && i + 1 < str.length && (str.charCodeAt(i + 1) & 0xfc00) === 0xdc00) {
        code = 0x10000 + (((code & 0x3ff) << 10) | (str.charCodeAt(++i) & 0x3ff));
        out.push(
          0xf0 | (code >> 18),
          0x80 | ((code >> 12) & 0x3f),
          0x80 | ((code >> 6) & 0x3f),
          0x80 | (code & 0x3f),
        );
      } else {
        out.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 0x3f), 0x80 | (code & 0x3f));
      }
    }
    return new Uint8Array(out);
  }

  function buildCodewords(bytes, version, ecc) {
    const totalData = totalDataCodewords(version, ecc);
    const totalBits = totalData * 8;
    const bitBuf = [];
    const pushBits = (val, len) => {
      for (let i = len - 1; i >= 0; i--) bitBuf.push((val >>> i) & 1);
    };

    // Byte mode indicator (0100) + character count indicator
    pushBits(0b0100, 4);
    pushBits(bytes.length, version <= 9 ? 8 : 16);
    for (let i = 0; i < bytes.length; i++) pushBits(bytes[i], 8);

    // Terminator (up to 4 zero bits)
    const term = Math.min(4, totalBits - bitBuf.length);
    for (let i = 0; i < term; i++) bitBuf.push(0);
    // Pad to byte boundary
    while (bitBuf.length % 8 !== 0) bitBuf.push(0);

    const dataBytes = new Uint8Array(totalData);
    const usedBytes = bitBuf.length / 8;
    for (let i = 0; i < usedBytes; i++) {
      let b = 0;
      for (let j = 0; j < 8; j++) b = (b << 1) | bitBuf[i * 8 + j];
      dataBytes[i] = b;
    }
    const pads = [0xec, 0x11];
    for (let i = usedBytes; i < totalData; i++) {
      dataBytes[i] = pads[(i - usedBytes) & 1];
    }

    // Split into RS blocks & interleave data + EC codewords
    const [ecPerBlock, g1Count, g1Data, g2Count, g2Data] = RS_BLOCKS[ecc][version];
    const dataBlocks = [];
    const ecBlocks = [];
    let offset = 0;
    for (let b = 0; b < g1Count; b++) {
      const slice = dataBytes.subarray(offset, offset + g1Data);
      offset += g1Data;
      dataBlocks.push(slice);
      ecBlocks.push(rsComputeRemainder(slice, ecPerBlock));
    }
    for (let b = 0; b < g2Count; b++) {
      const slice = dataBytes.subarray(offset, offset + g2Data);
      offset += g2Data;
      dataBlocks.push(slice);
      ecBlocks.push(rsComputeRemainder(slice, ecPerBlock));
    }

    const maxDataLen = Math.max(g1Data, g2Data);
    const totalCodewords = totalData + (g1Count + g2Count) * ecPerBlock;
    const out = new Uint8Array(totalCodewords);
    let idx = 0;
    for (let col = 0; col < maxDataLen; col++) {
      for (let b = 0; b < dataBlocks.length; b++) {
        if (col < dataBlocks[b].length) out[idx++] = dataBlocks[b][col];
      }
    }
    for (let col = 0; col < ecPerBlock; col++) {
      for (let b = 0; b < ecBlocks.length; b++) {
        out[idx++] = ecBlocks[b][col];
      }
    }
    return out;
  }

  function computeFormatBits(ecc, mask) {
    const data = (ECC_FORMAT_BITS[ecc] << 3) | (mask & 7);
    let rem = data;
    for (let i = 0; i < 10; i++) {
      rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
    }
    return ((data << 10) | rem) ^ 0x5412;
  }

  function computeVersionBits(version) {
    let rem = version;
    for (let i = 0; i < 12; i++) {
      rem = (rem << 1) ^ ((rem >>> 11) * 0x1f25);
    }
    return (version << 12) | rem;
  }

  function createMatrix(size) {
    return {
      size,
      modules: new Uint8Array(size * size),
      isFunc: new Uint8Array(size * size),
    };
  }

  function setFunctionModule(mat, x, y, dark) {
    if (x < 0 || y < 0 || x >= mat.size || y >= mat.size) return;
    const i = y * mat.size + x;
    mat.modules[i] = dark ? 1 : 0;
    mat.isFunc[i] = 1;
  }

  function drawFinder(mat, cx, cy) {
    for (let dy = -4; dy <= 4; dy++) {
      for (let dx = -4; dx <= 4; dx++) {
        const dist = Math.max(Math.abs(dx), Math.abs(dy));
        const dark = dist !== 2 && dist !== 4;
        setFunctionModule(mat, cx + dx, cy + dy, dark);
      }
    }
  }

  function drawAlignment(mat, cx, cy) {
    for (let dy = -2; dy <= 2; dy++) {
      for (let dx = -2; dx <= 2; dx++) {
        const dist = Math.max(Math.abs(dx), Math.abs(dy));
        setFunctionModule(mat, cx + dx, cy + dy, dist !== 1);
      }
    }
  }

  function drawFormatBits(mat, ecc, mask) {
    const bits = computeFormatBits(ecc, mask);
    const s = mat.size;
    for (let i = 0; i <= 5; i++) setFunctionModule(mat, 8, i, ((bits >>> i) & 1) !== 0);
    setFunctionModule(mat, 8, 7, ((bits >>> 6) & 1) !== 0);
    setFunctionModule(mat, 8, 8, ((bits >>> 7) & 1) !== 0);
    setFunctionModule(mat, 7, 8, ((bits >>> 8) & 1) !== 0);
    for (let i = 9; i < 15; i++) setFunctionModule(mat, 14 - i, 8, ((bits >>> i) & 1) !== 0);

    for (let i = 0; i < 8; i++) setFunctionModule(mat, s - 1 - i, 8, ((bits >>> i) & 1) !== 0);
    for (let i = 8; i < 15; i++) setFunctionModule(mat, 8, s - 15 + i, ((bits >>> i) & 1) !== 0);
    setFunctionModule(mat, 8, s - 8, true); // dark module
  }

  function drawVersionBits(mat, version) {
    if (version < 7) return;
    const bits = computeVersionBits(version);
    const s = mat.size;
    for (let i = 0; i < 18; i++) {
      const dark = ((bits >>> i) & 1) !== 0;
      const a = s - 11 + (i % 3);
      const b = Math.floor(i / 3);
      setFunctionModule(mat, a, b, dark);
      setFunctionModule(mat, b, a, dark);
    }
  }

  function drawFunctionPatterns(mat, version, ecc) {
    const s = mat.size;
    // Timing patterns
    for (let i = 0; i < s; i++) {
      setFunctionModule(mat, 6, i, (i & 1) === 0);
      setFunctionModule(mat, i, 6, (i & 1) === 0);
    }
    // Finder patterns + separators
    drawFinder(mat, 3, 3);
    drawFinder(mat, s - 4, 3);
    drawFinder(mat, 3, s - 4);
    // Alignment patterns
    const centers = ALIGNMENT_CENTERS[version] || [];
    for (let i = 0; i < centers.length; i++) {
      for (let j = 0; j < centers.length; j++) {
        const isCorner = (i === 0 && j === 0)
          || (i === 0 && j === centers.length - 1)
          || (i === centers.length - 1 && j === 0);
        if (!isCorner) drawAlignment(mat, centers[i], centers[j]);
      }
    }
    // Reserve format & version areas
    drawFormatBits(mat, ecc, 0);
    drawVersionBits(mat, version);
  }

  function drawCodewords(mat, codewords) {
    const s = mat.size;
    let bitIdx = 0;
    const totalBits = codewords.length * 8;
    for (let right = s - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < s; vert++) {
        for (let j = 0; j < 2; j++) {
          const x = right - j;
          const upward = (((right + 1) & 2) === 0);
          const y = upward ? (s - 1 - vert) : vert;
          const pos = y * s + x;
          if (!mat.isFunc[pos]) {
            let dark = 0;
            if (bitIdx < totalBits) {
              dark = (codewords[bitIdx >>> 3] >>> (7 - (bitIdx & 7))) & 1;
              bitIdx++;
            }
            mat.modules[pos] = dark;
          }
        }
      }
    }
  }

  function maskInvert(mask, x, y) {
    switch (mask) {
      case 0: return ((x + y) & 1) === 0;
      case 1: return (y & 1) === 0;
      case 2: return x % 3 === 0;
      case 3: return (x + y) % 3 === 0;
      case 4: return ((Math.floor(y / 2) + Math.floor(x / 3)) & 1) === 0;
      case 5: return ((x * y) % 2) + ((x * y) % 3) === 0;
      case 6: return ((((x * y) % 2) + ((x * y) % 3)) & 1) === 0;
      case 7: return ((((x + y) % 2) + ((x * y) % 3)) & 1) === 0;
      default: return false;
    }
  }

  function applyMask(mat, mask) {
    const s = mat.size;
    for (let y = 0; y < s; y++) {
      for (let x = 0; x < s; x++) {
        const pos = y * s + x;
        if (!mat.isFunc[pos] && maskInvert(mask, x, y)) {
          mat.modules[pos] ^= 1;
        }
      }
    }
  }

  function penaltyScore(mat) {
    const s = mat.size;
    const m = mat.modules;
    let score = 0;

    // Rule 1: adjacent modules in row/col of same color
    for (let y = 0; y < s; y++) {
      let runColor = m[y * s];
      let runLen = 1;
      for (let x = 1; x < s; x++) {
        const c = m[y * s + x];
        if (c === runColor) {
          runLen++;
          if (runLen === 5) score += 3;
          else if (runLen > 5) score += 1;
        } else {
          runColor = c;
          runLen = 1;
        }
      }
    }
    for (let x = 0; x < s; x++) {
      let runColor = m[x];
      let runLen = 1;
      for (let y = 1; y < s; y++) {
        const c = m[y * s + x];
        if (c === runColor) {
          runLen++;
          if (runLen === 5) score += 3;
          else if (runLen > 5) score += 1;
        } else {
          runColor = c;
          runLen = 1;
        }
      }
    }

    // Rule 2: 2x2 blocks of same color
    for (let y = 0; y < s - 1; y++) {
      const row = y * s;
      const next = (y + 1) * s;
      for (let x = 0; x < s - 1; x++) {
        const c = m[row + x];
        if (c === m[row + x + 1] && c === m[next + x] && c === m[next + x + 1]) {
          score += 3;
        }
      }
    }

    // Rule 3: finder-like 1:1:3:1:1 patterns flanked by 4 light modules
    for (let y = 0; y < s; y++) {
      const row = y * s;
      for (let x = 0; x <= s - 11; x++) {
        const p0 = m[row + x], p1 = m[row + x + 1], p2 = m[row + x + 2], p3 = m[row + x + 3],
          p4 = m[row + x + 4], p5 = m[row + x + 5], p6 = m[row + x + 6], p7 = m[row + x + 7],
          p8 = m[row + x + 8], p9 = m[row + x + 9], p10 = m[row + x + 10];
        if ((p0 && !p1 && p2 && p3 && p4 && !p5 && p6 && !p7 && !p8 && !p9 && !p10)
            || (!p0 && !p1 && !p2 && !p3 && p4 && !p5 && p6 && p7 && p8 && !p9 && p10)) {
          score += 40;
        }
      }
    }
    for (let x = 0; x < s; x++) {
      for (let y = 0; y <= s - 11; y++) {
        const p0 = m[y * s + x], p1 = m[(y + 1) * s + x], p2 = m[(y + 2) * s + x], p3 = m[(y + 3) * s + x],
          p4 = m[(y + 4) * s + x], p5 = m[(y + 5) * s + x], p6 = m[(y + 6) * s + x], p7 = m[(y + 7) * s + x],
          p8 = m[(y + 8) * s + x], p9 = m[(y + 9) * s + x], p10 = m[(y + 10) * s + x];
        if ((p0 && !p1 && p2 && p3 && p4 && !p5 && p6 && !p7 && !p8 && !p9 && !p10)
            || (!p0 && !p1 && !p2 && !p3 && p4 && !p5 && p6 && p7 && p8 && !p9 && p10)) {
          score += 40;
        }
      }
    }

    // Rule 4: balance of dark vs light modules
    let darkCount = 0;
    for (let i = 0; i < m.length; i++) darkCount += m[i];
    const total = s * s;
    const k = Math.floor(Math.abs(darkCount * 20 - total * 10) / total);
    score += k * 10;
    return score;
  }

  function encode(text, opts = {}) {
    const bytes = utf8Bytes(text);
    const {version, ecc} = selectVersionAndEcc(bytes.length, opts.ecc || 'M');
    const size = version * 4 + 17;
    const codewords = buildCodewords(bytes, version, ecc);
    const mat = createMatrix(size);
    drawFunctionPatterns(mat, version, ecc);
    drawCodewords(mat, codewords);

    let bestMask = 0;
    let bestScore = Infinity;
    for (let mask = 0; mask < 8; mask++) {
      applyMask(mat, mask);
      drawFormatBits(mat, ecc, mask);
      const sc = penaltyScore(mat);
      if (sc < bestScore) {
        bestScore = sc;
        bestMask = mask;
      }
      applyMask(mat, mask);
    }
    applyMask(mat, bestMask);
    drawFormatBits(mat, ecc, bestMask);

    return {
      version,
      ecc,
      mask: bestMask,
      size,
      byteLength: bytes.length,
      modules: mat.modules,
      get(x, y) {
        if (x < 0 || y < 0 || x >= size || y >= size) return false;
        return mat.modules[y * size + x] === 1;
      },
    };
  }

  function buildPathData(qr, quietZone = 4) {
    const s = qr.size;
    const m = qr.modules;
    const q = Math.max(2, Number(quietZone) || 4);
    const segs = [];
    for (let y = 0; y < s; y++) {
      const row = y * s;
      let x = 0;
      while (x < s) {
        if (!m[row + x]) {
          x++;
          continue;
        }
        let run = 1;
        while (x + run < s && m[row + x + run]) run++;
        segs.push(`M${x + q} ${y + q}h${run}v1h-${run}z`);
        x += run;
      }
    }
    return segs.join('');
  }

  function renderSvg(text, opts = {}) {
    const qr = encode(text, opts);
    const quiet = Math.max(2, Number(opts.quietZone ?? 4));
    const dim = qr.size + quiet * 2;
    const pxSize = Math.max(96, Math.min(512, Number(opts.size || 180)));

    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('xmlns', SVG_NS);
    svg.setAttribute('viewBox', `0 0 ${dim} ${dim}`);
    svg.setAttribute('width', String(pxSize));
    svg.setAttribute('height', String(pxSize));
    svg.setAttribute('shape-rendering', 'crispEdges');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', String(opts.label || `Avalon 配对二维码 (V${qr.version}-${qr.ecc})`));
    svg.setAttribute('class', String(opts.className || 'v35-qr-svg'));
    svg.setAttribute('data-qr-version', String(qr.version));
    svg.setAttribute('data-qr-ecc', qr.ecc);
    svg.setAttribute('data-qr-size', String(qr.size));

    const bgColor = String(opts.bgColor || '#FFFFFF');
    const fgColor = String(opts.fgColor || '#11131A');

    const bg = document.createElementNS(SVG_NS, 'rect');
    bg.setAttribute('x', '0');
    bg.setAttribute('y', '0');
    bg.setAttribute('width', String(dim));
    bg.setAttribute('height', String(dim));
    bg.setAttribute('rx', '2');
    bg.setAttribute('fill', bgColor);
    bg.setAttribute('class', 'v35-qr-bg');
    svg.append(bg);

    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', buildPathData(qr, quiet));
    path.setAttribute('fill', fgColor);
    path.setAttribute('class', 'v35-qr-fg');
    svg.append(path);
    return svg;
  }

  function getCapacity(version, ecc = 'M') {
    const v = Number(version);
    const e = String(ecc || 'M').toUpperCase();
    if (!Number.isInteger(v) || v < 1 || v > 20 || !RS_BLOCKS[e]) return 0;
    return byteCapacity(v, e);
  }

  window.AvalonQR = Object.freeze({
    encode,
    renderSvg,
    getCapacity,
  });
})();
