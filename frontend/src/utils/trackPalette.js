// 条线配色：每条线一个稳定色，覆盖网格/条线卡/组序列/排班日历条线标记
// 共用同一套色标（全局唯一来源，页面不得自行复制定义）
export const TRACK_PALETTE = [0, 1, 2, 3, 4, 5].map((i) => ({
  dot: `track-dot-${i}`,
  chip: `track-chip-${i}`,
  solid: `track-solid-${i}`,
}))

// 按条线序号取配色，越界时循环复用（含负数防御）
export function trackPalette(index) {
  return TRACK_PALETTE[((index % TRACK_PALETTE.length) + TRACK_PALETTE.length) % TRACK_PALETTE.length]
}

// 条线色板的实色 CSS 值（用于内联 style，如日历格条线 chip 背景），
// 与 main.css 中 .track-dot-0 ~ .track-dot-5 的色值保持一致。
//
// 【约定】条线色不得使用琥珀/橙黄：琥珀在本系统专表「未安排 / 警示」。
// 覆盖网格的「未安排」默认态就是琥珀虚线，条线若也用琥珀会与它无法区分
// （曾发生过：第 3 条线为琥珀色，与未安排格视觉上完全一样）。
export const TRACK_COLORS = ['#3f4bd0', '#335c96', '#7a3f9c', '#b6333a', '#217b57', '#0f7a8a']

const FORBIDDEN_TRACK_COLORS = ['#ad6c1a', '#8a5218', '#fdf8ee', '#f2d89e']
if (TRACK_COLORS.some((c) => FORBIDDEN_TRACK_COLORS.includes(c.toLowerCase()))) {
  console.error('[trackPalette] 条线色板不得使用琥珀色（会与覆盖网格的「未安排」撞色）', TRACK_COLORS)
}

export function trackColor(index) {
  return TRACK_COLORS[((index % TRACK_COLORS.length) + TRACK_COLORS.length) % TRACK_COLORS.length]
}
