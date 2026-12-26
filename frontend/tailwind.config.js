/** @type {import('tailwindcss').Config} */
// 全站色板：石墨中性底 + 单一靛蓝强调 + 三个语义色（绿/琥珀/红）+ 一个信息蓝。
// 设计原则：
//   1. 中性色承担 90% 的界面，靛蓝只用于「当前选中 / 主操作 / 链接」。
//   2. 语义色只在表达状态时出现（成功 / 警告 / 危险），不参与装饰。
//   3. 保留 blue/gray/amber/red/green/slate 等常用别名并统一映射到新色板，
//      任何遗留的旧类名都会自动落到新体系，不会出现半新半旧的杂色。
const graphite = {
  50: '#f7f8fa',
  100: '#eff1f5',
  200: '#e3e6ec',
  300: '#cfd4dd',
  400: '#a2a9b6',
  500: '#6f7785',
  600: '#565e6b',
  700: '#3f4652',
  800: '#2b313b',
  900: '#1b2028',
  950: '#10141a',
}

const indigo = {
  50: '#eef1fe',
  100: '#dfe4fd',
  200: '#c2cbfb',
  300: '#9aa8f6',
  400: '#6f80ee',
  500: '#4f5fe4',
  600: '#3f4bd0',
  700: '#333ca8',
  800: '#2b3286',
  900: '#262d6c',
  950: '#161a40',
}

const moss = {
  50: '#eefaf4',
  100: '#d6f2e3',
  200: '#b0e4cb',
  300: '#7fd0ac',
  400: '#4cb689',
  500: '#2e9a6d',
  600: '#217b57',
  700: '#1c6247',
  800: '#1a4f3b',
  900: '#174132',
  950: '#0a2319',
}

const ochre = {
  50: '#fdf8ee',
  100: '#f9edcf',
  200: '#f2d89e',
  300: '#e9bd66',
  400: '#dfa23c',
  500: '#cc8a22',
  600: '#ad6c1a',
  700: '#8a5218',
  800: '#71431a',
  900: '#5f391a',
  950: '#351d0a',
}

const brick = {
  50: '#fdf2f2',
  100: '#fbe3e3',
  200: '#f6cbcb',
  300: '#eea5a5',
  400: '#e27474',
  500: '#d04b4f',
  600: '#b6333a',
  700: '#972a31',
  800: '#7e272d',
  900: '#6b252a',
  950: '#380f12',
}

const steel = {
  50: '#eff5fb',
  100: '#dbe8f5',
  200: '#bcd3ec',
  300: '#92b6de',
  400: '#6493ca',
  500: '#4275b4',
  600: '#335c96',
  700: '#2b4b7a',
  800: '#274065',
  900: '#243755',
  950: '#16233a',
}

export default {
  content: ['./index.html', './src/**/*.{vue,js,ts,jsx,tsx}'],
  theme: {
    extend: {
      colors: {
        brand: indigo,
        // 历史类名统一重映射：选中态/主色一律走靛蓝，中性走石墨
        blue: indigo,
        indigo: indigo,
        violet: indigo,
        purple: indigo,
        sky: steel,
        teal: moss,
        green: moss,
        emerald: moss,
        amber: ochre,
        yellow: ochre,
        orange: ochre,
        red: brick,
        rose: brick,
        gray: graphite,
        slate: graphite,
        neutral: graphite,
      },
      fontFamily: {
        display: ['Manrope', 'Noto Sans SC', 'system-ui', 'sans-serif'],
        sans: ['Manrope', 'Noto Sans SC', 'system-ui', 'sans-serif'],
        mono: ['JetBrains Mono', 'ui-monospace', 'Consolas', 'monospace'],
      },
      fontSize: {
        '2xs': ['11px', { lineHeight: '16px' }],
      },
    },
  },
  plugins: [],
}
