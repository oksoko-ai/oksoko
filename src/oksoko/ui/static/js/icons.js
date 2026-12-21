import {percentLabel} from "./i18n.js";

const NS = "http://www.w3.org/2000/svg";

function el(tag, attrs = {}, ...children) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value != null && value !== false) node.setAttribute(key, String(value));
  }
  for (const child of children) {
    if (child) node.append(child);
  }
  return node;
}

const shapes = {
  jobs: () => [
    el("path", {d: "m3 6 1.4 1.4L7 4.8M10 6h10m-17 6 1.4 1.4L7 10.8M10 12h10m-17 6 1.4 1.4L7 16.8M10 18h10"}),
  ],
  history: () => [
    el("circle", {cx: 12, cy: 12, r: 8}),
    el("path", {d: "M12 7v5l3 2"}),
  ],
  chat: () => [
    el("path", {d: "M5 6.5A2.5 2.5 0 0 1 7.5 4h9A2.5 2.5 0 0 1 19 6.5v6A2.5 2.5 0 0 1 16.5 15H10l-4.2 3.2A.5.5 0 0 1 5 17.8z"}),
    el("path", {d: "M9 9.5h6"}),
    el("path", {d: "M9 12.2h3.8"}),
  ],
  folder: () => [
    el("path", {d: "M3.5 7A2 2 0 0 1 5.5 5H9l2 2h7.5a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"}),
  ],
  cpu: () => [
    el("rect", {x: 7, y: 7, width: 10, height: 10, rx: 2}),
    el("rect", {x: 10, y: 10, width: 4, height: 4, rx: .6}),
    el("path", {d: "M9.5 4v3M14.5 4v3M9.5 17v3M14.5 17v3M4 9.5h3M4 14.5h3M17 9.5h3M17 14.5h3"}),
  ],
  settings: () => [
    el("circle", {cx: 12, cy: 12, r: 3}),
    el("path", {d: "M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 .92-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51.92H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"}),
  ],
  send: () => [
    el("path", {d: "M12 19V5"}),
    el("path", {d: "M6.5 10.5 12 5l5.5 5.5"}),
  ],
  plus: () => [
    el("path", {d: "M12 5v14M5 12h14"}),
  ],
  sun: () => [
    el("circle", {cx: 12, cy: 12, r: 4}),
    el("path", {d: "M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6 7 7M17 17l1.4 1.4M5.6 18.4 7 17M17 7l1.4-1.4"}),
  ],
  moon: () => [
    el("path", {d: "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"}),
  ],
  lock: () => [
    el("rect", {x: 5, y: 11, width: 14, height: 9, rx: 2}),
    el("path", {d: "M8 11V8a4 4 0 0 1 8 0v3"}),
  ],
  external: () => [
    el("path", {d: "M14 5h5v5"}),
    el("path", {d: "M10 14 19 5"}),
    el("path", {d: "M18 13.5V18a1.5 1.5 0 0 1-1.5 1.5H6A1.5 1.5 0 0 1 4.5 18V7.5A1.5 1.5 0 0 1 6 6h4.5"}),
  ],
  qr: () => [
    el("rect", {x: 4, y: 4, width: 6, height: 6, rx: 1}),
    el("rect", {x: 14, y: 4, width: 6, height: 6, rx: 1}),
    el("rect", {x: 4, y: 14, width: 6, height: 6, rx: 1}),
    el("path", {d: "M14 14h2.5v2.5H14zM18.5 14H20v2M14 19h2M18 18h2v2h-2z"}),
  ],
  check: () => [
    el("path", {d: "M5 12.5 9.5 17 19 7.5"}),
  ],
  refresh: () => [
    el("path", {d: "M20 11a8 8 0 0 0-14.3-4.8L4 8"}),
    el("path", {d: "M4 4v4h4"}),
    el("path", {d: "M4 13a8 8 0 0 0 14.3 4.8L20 16"}),
    el("path", {d: "M20 20v-4h-4"}),
  ],
  shield: () => [
    el("path", {d: "M12 3.5 5 6.5v5.2c0 4.2 3 7.4 7 8.8 4-1.4 7-4.6 7-8.8V6.5z"}),
    el("path", {d: "M9.2 12.2 11 14l3.8-4"}),
  ],
  spark: () => [
    el("path", {d: "M12 3.5 14 9l5.5 2-5.5 2-2 5.5-2-5.5-5.5-2L10 9z"}),
  ],
  arrowRight: () => [
    el("path", {d: "M5 12h14"}),
    el("path", {d: "M13 6.5 18.5 12 13 17.5"}),
  ],
  logo: () => [
    el("path", {fill: "var(--copper-bright, #A46442)", stroke: "none", d: "M202.50 474.50 C206.50 491.50 202.50 511.50 194.20 529.00 C190.20 537.50 185.80 543.50 186.40 547.80 C186.80 550.20 189.80 551.80 191.80 553.20 C180.00 573.50 161.50 596.50 143.50 616.00 C147.80 580.50 158.00 540.50 174.50 507.50 C183.50 489.50 193.80 480.20 202.50 474.50 Z"}),
    el("path", {fill: "currentColor", stroke: "none", d: "M33.10 266.93 C35.45 260.61 35.50 253.61 40.82 248.01 C47.43 241.06 56.71 237.96 66.07 237.32 C100.18 234.98 133.10 256.07 150.15 284.92 C169.02 316.85 178.02 361.15 181.66 397.97 C183.40 414.50 184.20 428.50 184.60 441.00 C188.80 429.50 193.00 413.50 197.20 393.00 C201.80 370.00 206.20 359.00 208.38 343.86 C210.46 315.30 214.36 284.76 208.02 255.90 C203.48 235.22 188.24 202.54 161.88 207.69 C152.03 209.61 146.28 217.90 143.31 226.82 C136.67 219.64 131.46 214.32 121.98 210.62 C132.62 198.01 150.11 198.84 164.11 193.33 C141.76 183.88 117.07 183.94 95.36 195.23 C88.61 198.74 83.04 206.62 76.33 209.35 C68.37 212.59 59.65 213.36 51.76 217.16 C33.19 226.08 21.39 248.02 33.10 266.93 Z"}),
    el("path", {fill: "currentColor", stroke: "none", d: "M478.85 262.87 C492.85 266.46 507.51 266.83 519.73 275.46 C509.30 280.83 499.61 284.91 489.87 291.86 C466.65 256.08 405.97 293.29 382.26 310.60 C364.79 323.36 348.63 337.80 333.24 351.59 C330.32 354.20 328.00 357.99 325.19 360.35 C304.73 377.47 287.82 395.54 273.73 413.14 C260.50 429.50 250.20 443.50 241.00 456.50 C266.50 441.50 296.00 426.50 330.39 407.51 C354.03 392.60 381.39 377.33 410.60 365.05 C421.11 360.62 432.30 357.03 443.25 353.83 C451.40 351.46 460.45 350.81 468.14 347.10 C473.85 344.36 478.72 339.40 483.87 335.72 C508.04 318.46 537.02 303.62 567.51 305.65 C588.95 307.08 603.61 315.14 603.54 337.99 C622.05 322.90 605.02 297.98 588.25 290.24 C582.51 287.59 575.17 287.12 569.77 284.28 C566.53 282.60 564.32 276.98 561.64 274.35 C556.02 268.86 549.02 264.52 541.85 261.39 C521.85 252.67 498.70 256.17 478.85 262.87 Z"}),
    el("path", {fill: "currentColor", stroke: "none", d: "M377.09 57.52 C380.88 57.73 385.13 55.19 389.87 53.42 C402.68 48.59 416.53 45.73 430.08 48.86 C422.62 56.94 410.37 62.42 402.02 70.87 C390.23 82.79 382.22 97.36 374.04 111.80 C373.69 110.76 373.73 103.34 372.80 102.60 C370.95 101.11 362.99 107.01 361.33 107.90 C351.31 113.32 341.57 120.01 333.34 127.96 C307.79 152.67 290.22 183.88 275.69 214.31 C272.69 220.59 271.07 227.64 268.30 233.68 C251.44 270.41 241.49 305.98 234.44 336.34 C226.40 370.50 219.20 407.50 214.00 439.50 C226.00 421.50 242.00 398.50 260.11 373.67 C272.12 349.47 286.46 322.83 304.86 292.81 C313.08 279.42 320.82 263.39 330.43 249.78 C348.56 224.09 371.01 195.32 393.12 171.76 C397.09 167.52 402.84 163.74 406.82 158.57 C414.91 148.08 416.44 132.57 421.71 120.50 C434.42 91.41 470.43 46.75 505.19 45.69 C512.28 45.47 519.98 47.19 525.30 52.09 C526.02 52.75 528.52 56.75 529.28 56.89 C529.77 56.99 529.75 55.63 530.25 55.72 C528.54 32.82 505.44 24.32 485.23 28.07 C479.68 29.10 474.05 31.88 468.55 32.59 C467.09 32.78 447.56 24.33 440.00 24.04 C416.50 23.11 390.91 39.46 377.09 57.52 Z"}),
  ],
};

export function svgIcon(name, size = 18) {
  const build = shapes[name] ?? shapes.spark;
  const isLogo = name === "logo";
  return el("svg", {
    class: "icon icon-" + name,
    width: size,
    height: size,
    viewBox: isLogo ? "0 0 640 640" : "0 0 24 24",
    fill: "none",
    stroke: isLogo ? "none" : "currentColor",
    "stroke-width": isLogo ? null : 1.85,
    "stroke-linecap": isLogo ? null : "round",
    "stroke-linejoin": isLogo ? null : "round",
    "aria-hidden": "true",
    focusable: "false",
  }, ...build());
}

export function quotaRing(pct, statusClass = "ok", label = "") {
  const clamped = Math.max(0, Math.min(100, Number.isFinite(pct) ? pct : 0));
  const reading = percentLabel(clamped);
  const radius = 27;
  const circumference = 2 * Math.PI * radius;
  const offset = circumference * (1 - clamped / 100);
  const svg = el("svg", {
    class: "quota-ring-svg",
    width: 68,
    height: 68,
    viewBox: "0 0 68 68",
    "aria-hidden": "true",
  },
  el("circle", {
    class: "quota-ring-track",
    cx: 34,
    cy: 34,
    r: radius,
    fill: "none",
    "stroke-width": 5.5,
  }),
  el("circle", {
    class: "quota-ring-fill",
    cx: 34,
    cy: 34,
    r: radius,
    fill: "none",
    "stroke-width": 5.5,
    "stroke-linecap": "round",
    "stroke-dasharray": circumference.toFixed(2),
    "stroke-dashoffset": offset.toFixed(2),
    transform: "rotate(-90 34 34)",
  }));
  const value = document.createElement("span");
  value.className = "quota-ring-value";
  value.textContent = reading;
  const wrap = document.createElement("div");
  wrap.className = "quota-ring " + statusClass;
  wrap.setAttribute("role", "img");
  wrap.setAttribute("aria-label", label ? `${label} · ${reading}` : reading);
  wrap.append(svg, value);
  return wrap;
}
