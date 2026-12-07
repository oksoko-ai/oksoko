// QR byte mode, error correction level L, versions 1–10, mask 0.
const layouts = [
  [7, [19]], [10, [34]], [15, [55]], [20, [80]], [26, [108]],
  [18, [68, 68]], [20, [78, 78]], [24, [97, 97]], [30, [116, 116]],
  [18, [68, 68, 69, 69]],
];
const alignment = [[], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34],
  [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50]];

function multiply(left, right) {
  let result = 0;
  for (let bit = 7; bit >= 0; bit--) {
    result = (result << 1) ^ ((result >>> 7) * 0x11d);
    result ^= ((right >>> bit) & 1) * left;
  }
  return result;
}

function parity(block, count) {
  const divisor = Array(count).fill(0);
  divisor[count - 1] = 1;
  let root = 1;
  for (let power = 0; power < count; power++) {
    for (let j = 0; j < count; j++) {
      divisor[j] = multiply(divisor[j], root) ^ (divisor[j + 1] || 0);
    }
    root = multiply(root, 2);
  }
  const result = Array(count).fill(0);
  for (const value of block) {
    const factor = result.shift() ^ value;
    result.push(0);
    divisor.forEach((coefficient, i) => { result[i] ^= multiply(coefficient, factor); });
  }
  return result;
}

function codewords(bytes, lengths, correction, version) {
  const capacity = lengths.reduce((sum, length) => sum + length, 0);
  const bits = [];
  const write = (value, length) => {
    for (let i = length - 1; i >= 0; i--) bits.push((value >>> i) & 1);
  };
  write(4, 4);
  write(bytes.length, version < 10 ? 8 : 16);
  for (const byte of bytes) write(byte, 8);
  write(0, Math.min(4, capacity * 8 - bits.length));
  write(0, (8 - bits.length % 8) % 8);
  const data = [];
  for (let i = 0; i < bits.length; i += 8) {
    data.push(bits.slice(i, i + 8).reduce((word, bit) => (word << 1) | bit, 0));
  }
  for (let pad = 0; data.length < capacity; pad++) data.push(pad % 2 ? 0x11 : 0xec);
  let offset = 0;
  const blocks = lengths.map(length => {
    const block = data.slice(offset, offset + length);
    offset += length;
    return block;
  });
  const checks = blocks.map(block => parity(block, correction));
  const output = [];
  for (const group of [blocks, checks]) {
    for (let i = 0; i < Math.max(...group.map(block => block.length)); i++) {
      for (const block of group) if (i < block.length) output.push(block[i]);
    }
  }
  return output;
}

export function qrMatrix(value) {
  const bytes = new TextEncoder().encode(value);
  const index = layouts.findIndex(([, lengths], i) =>
    bytes.length + (i === 9 ? 3 : 2) <= lengths.reduce((sum, length) => sum + length, 0));
  if (index < 0) return null;
  const version = index + 1;
  const size = version * 4 + 17;
  const modules = Array.from({length: size}, () => Array(size).fill(null));
  const set = (x, y, dark) => {
    if (x >= 0 && y >= 0 && x < size && y < size) modules[y][x] = Boolean(dark);
  };

  for (let i = 0; i < size; i++) {
    set(i, 6, i % 2 === 0);
    set(6, i, i % 2 === 0);
  }
  for (const [x, y] of [[3, 3], [size - 4, 3], [3, size - 4]]) {
    for (let dy = -4; dy <= 4; dy++) {
      for (let dx = -4; dx <= 4; dx++) {
        const radius = Math.max(Math.abs(dx), Math.abs(dy));
        set(x + dx, y + dy, radius !== 2 && radius !== 4);
      }
    }
  }
  const centers = alignment[index];
  for (const y of centers) {
    for (const x of centers) {
      const last = centers.at(-1);
      if ((x === 6 && (y === 6 || y === last)) || (y === 6 && x === last)) continue;
      for (let dy = -2; dy <= 2; dy++) {
        for (let dx = -2; dx <= 2; dx++) {
          set(x + dx, y + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
        }
      }
    }
  }
  const format = 0x77c4;
  const formatBit = i => (format >>> i) & 1;
  for (let i = 0; i < 6; i++) set(8, i, formatBit(i));
  set(8, 7, formatBit(6));
  set(8, 8, formatBit(7));
  set(7, 8, formatBit(8));
  for (let i = 9; i < 15; i++) set(14 - i, 8, formatBit(i));
  for (let i = 0; i < 8; i++) set(size - 1 - i, 8, formatBit(i));
  for (let i = 8; i < 15; i++) set(8, size - 15 + i, formatBit(i));
  set(8, size - 8, true);

  if (version >= 7) {
    let remainder = version;
    for (let i = 0; i < 12; i++) remainder = (remainder << 1) ^ ((remainder >>> 11) * 0x1f25);
    const versionBits = (version << 12) | remainder;
    for (let i = 0; i < 18; i++) {
      const a = size - 11 + i % 3;
      const b = Math.floor(i / 3);
      set(a, b, (versionBits >>> i) & 1);
      set(b, a, (versionBits >>> i) & 1);
    }
  }
  const [correction, lengths] = layouts[index];
  const data = codewords(bytes, lengths, correction, version);
  let position = 0;
  let upward = true;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right--;
    for (let row = 0; row < size; row++) {
      const y = upward ? size - 1 - row : row;
      for (let x = right; x >= right - 1; x--) {
        if (modules[y][x] !== null) continue;
        const bit = (data[position >>> 3] >>> (7 - position % 8)) & 1;
        set(x, y, bit ^ ((x + y) % 2 === 0));
        position++;
      }
    }
    upward = !upward;
  }
  return modules;
}

export function qr(value, label) {
  const modules = qrMatrix(value);
  if (!modules) return null;
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  svg.setAttribute("class", "qr");
  svg.setAttribute("viewBox", `-4 -4 ${modules.length + 8} ${modules.length + 8}`);
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", label);
  svg.setAttribute("shape-rendering", "crispEdges");
  const background = document.createElementNS(namespace, "rect");
  background.setAttribute("x", "-4");
  background.setAttribute("y", "-4");
  background.setAttribute("width", String(modules.length + 8));
  background.setAttribute("height", String(modules.length + 8));
  background.setAttribute("fill", "#fff");
  const path = document.createElementNS(namespace, "path");
  const squares = [];
  modules.forEach((row, y) => row.forEach((dark, x) => {
    if (dark) squares.push(`M${x} ${y}h1v1h-1z`);
  }));
  path.setAttribute("d", squares.join(""));
  path.setAttribute("fill", "#000");
  svg.append(background, path);
  return svg;
}
