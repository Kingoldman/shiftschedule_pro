// 日期性质展示元数据（前端唯一来源，与后端 models/track.py 的 DAY_TYPE_LABELS 对齐）
// 规则版本/条线相关的日期性质展示统一从这里取，避免多处手抄
export const DAY_TYPE_META = [
  { value: 'workday', label: '工作日', color: 'day-badge day-badge-workday' },
  { value: 'weekend', label: '周末', color: 'day-badge day-badge-weekend' },
  { value: 'holiday', label: '法定节假日', color: 'day-badge day-badge-holiday' },
  { value: 'vacation', label: '调休补班', color: 'day-badge day-badge-vacation' },
]

export const DAY_TYPE_LABELS = Object.fromEntries(
  DAY_TYPE_META.map((x) => [x.value, x.label])
)

export function dayTypeLabel(dt) {
  return DAY_TYPE_LABELS[dt] || dt
}

/** 性质对应的点色（用于日历小圆点、图例等纯色场景） */
export const DAY_TYPE_DOT = {
  workday: 'bg-gray-400',
  weekend: 'bg-sky-500',
  holiday: 'bg-red-500',
  vacation: 'bg-amber-500',
}
