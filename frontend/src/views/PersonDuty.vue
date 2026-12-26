<script setup>
import {
  ref,
  computed,
  onMounted,
  onBeforeUnmount,
  watch,
  nextTick,
} from "vue";
import dayjs from "dayjs";
import * as echarts from "echarts";
import { ElMessage } from "element-plus";
import { statsApi } from "@/api/schedule";
import { useAuthStore } from "@/stores/auth";

const authStore = useAuthStore();
const canEdit = computed(() => authStore.canEdit);

const loading = ref(false);
const selectedId = ref(null);
const employeeData = ref(null);
const exporting = ref(false);

// 人员列表：从当前员工 + 排班历史中获取（包括已删除的）
const allPersons = ref([]);

// 统计模式：按月/按年/累计（与 Stats.vue 一致，移除自定义区间避免计算错误）
const statMode = ref("monthly");
const currentYear = ref(dayjs().year());
const currentMonth = ref(dayjs());
const monthPickerValue = computed({
  get: () => currentMonth.value.toDate(),
  set: (d) => {
    if (d) currentMonth.value = dayjs(d);
  },
});
const yearPickerValue = computed({
  get: () => dayjs().year(currentYear.value).toDate(),
  set: (d) => {
    if (d) currentYear.value = dayjs(d).year();
  },
});

const modeOptions = [
  { value: "monthly", label: "按月" },
  { value: "yearly", label: "按年" },
  { value: "cumulative", label: "累计" },
];

const periodLabel = computed(() => {
  if (statMode.value === "monthly")
    return currentMonth.value.format("YYYY 年 M 月");
  if (statMode.value === "yearly") return `${currentYear.value} 年`;
  return employeeData.value?.period_range || "累计统计";
});

const employees = computed(() => allPersons.value);

// 人员下拉只显示姓名：统计口径是「这个人」的全部记录（含历史各组）。
// 同名多 id（早期物理删除后重建的同名账号）已在后端按姓名整合成一条主记录
// （merged_count），因此这里不会再出现同一个名字重复两条的情况。
// 状态用颜色 + 文案区分：已删除 / 在值班 / 未分组 / 不值班。
function personState(emp) {
  if (!emp) return { label: "", cls: "pill-neutral" };
  if (emp.deleted) return { label: "已删除", cls: "pill-danger" };
  if (emp.state === 1 && emp.group_name)
    return { label: "在值班", cls: "pill-success" };
  if (emp.state === 1) return { label: "未分组", cls: "pill-warning" };
  return { label: "不值班", cls: "pill-neutral" };
}

// ===== 频率统计（与 Stats.vue 完全一致的逻辑和配色）=====
const freqTypes = ref(["workday", "weekend", "holiday"]);
function toggleFreqType(type) {
  const idx = freqTypes.value.indexOf(type);
  if (idx > -1) {
    if (freqTypes.value.length > 1) freqTypes.value.splice(idx, 1);
  } else {
    freqTypes.value.push(type);
  }
}
const customFreqLabel = computed(() => {
  const map = {
    workday: "工作日(含调休补班)",
    weekend: "周末",
    holiday: "节假日",
  };
  return freqTypes.value.map((t) => map[t]).join("+") + "频率";
});

function customFreq(row) {
  const eligibleMap = {
    workday: "eligible_workday",
    weekend: "eligible_weekend",
    holiday: "eligible_holiday",
  };
  let eligible = 0,
    count = 0;
  for (const t of freqTypes.value) {
    eligible += row[eligibleMap[t]] || 0;
    count += row[t] || 0;
  }
  if (!count || !eligible) return "-";
  return (eligible / count).toFixed(1);
}

// 频率公式文本：X天统计 / Y天值班
function freqFormula(row) {
  const eligibleMap = {
    workday: "eligible_workday",
    weekend: "eligible_weekend",
    holiday: "eligible_holiday",
  };
  let eligible = 0,
    count = 0;
  for (const t of freqTypes.value) {
    eligible += row[eligibleMap[t]] || 0;
    count += row[t] || 0;
  }
  return `${eligible}天统计 / ${count}天值班`;
}

// 概览卡片的频率公式
function overviewFreqFormula(type) {
  const o = employeeData.value?.overview;
  if (!o) return "";
  const map = {
    workday: { eligible: "eligible_workday", count: "workday" },
    weekend: { eligible: "eligible_weekend", count: "weekend" },
    holiday: { eligible: "eligible_holiday", count: "holiday" },
    total: { eligible: "eligible_total", count: "total_duty_days" },
  };
  const m = map[type];
  if (!m) return "";
  return `${o[m.eligible] || 0}天统计 / ${o[m.count] || 0}天值班`;
}

// 月度明细排序（与 Stats.vue 一致的配色）
const sortKey = ref("month");
const sortOrder = ref("asc");
function toggleSort(key) {
  if (sortKey.value === key) {
    sortOrder.value = sortOrder.value === "asc" ? "desc" : "asc";
  } else {
    sortKey.value = key;
    sortOrder.value = "desc";
  }
}
const sortedMonthlyTrend = computed(() => {
  if (!employeeData.value?.monthly_trend) return [];
  const list = [...employeeData.value.monthly_trend];
  const order = sortOrder.value === "asc" ? 1 : -1;
  const getVal = (item) => {
    if (sortKey.value === "freq") {
      const f = customFreq(item);
      // 频率 = 统计天数/值班天数，值越小越频繁
      // 从未值班(count=0)视为最不频繁(Infinity)，升序排最后，降序排最前
      return f === "-" ? Infinity : parseFloat(f);
    }
    return item[sortKey.value] || 0;
  };
  list.sort((a, b) => {
    const va = getVal(a),
      vb = getVal(b);
    if (va === Infinity && vb === Infinity) return 0;
    if (va === Infinity) return order;
    if (vb === Infinity) return -order;
    if (typeof va === "string" || typeof vb === "string") {
      return va < vb ? -order : va > vb ? order : 0;
    }
    return (va - vb) * order;
  });
  return list;
});
const sortColors = {
  workday: "#217b57",
  weekend: "#335c96",
  holiday: "#b6333a",
  total: "#ad6c1a",
  freq: "#3f4bd0",
};
function sortIconHtml(key) {
  if (sortKey.value !== key) return '<span style="color:#cfd4dd">⇅</span>';
  const color = sortColors[key] || "#3f4bd0";
  return sortOrder.value === "asc"
    ? `<span style="color:${color};font-weight:bold">↑</span>`
    : `<span style="color:${color};font-weight:bold">↓</span>`;
}
function sortHeaderClass(key) {
  return sortKey.value === key ? "font-bold" : "";
}

// ===== 所有值班记录：日期排序 + 性质筛选 =====
const dutiesSortOrder = ref("asc"); // 日期排序：asc=旧→新（默认升序）
const dayTypeFilterValues = ref([]); // 性质筛选：空数组=全部（el-table 多选过滤）

const filteredSortedDuties = computed(() => {
  let all = [...(employeeData.value?.all_duties || [])];
  if (dayTypeFilterValues.value.length > 0) {
    const set = new Set(dayTypeFilterValues.value);
    all = all.filter((d) => set.has(d.day_type));
  }
  return dutiesSortOrder.value === "asc"
    ? all.sort((a, b) => a.date.localeCompare(b.date))
    : all.sort((a, b) => b.date.localeCompare(a.date));
});

function toggleDutiesSort() {
  dutiesSortOrder.value = dutiesSortOrder.value === "asc" ? "desc" : "asc";
}
// el-table @filter-change 回调：同步外部状态
function onFilterChange(filters) {
  if (filters.day_type !== undefined) {
    dayTypeFilterValues.value = filters.day_type || [];
  }
}
const dayTypeFilters = [
  { text: "工作日(含调休补班)", value: "workday" },
  { text: "周末", value: "weekend" },
  { text: "节假日", value: "holiday" },
];

// ===== 数据加载 =====
async function loadEmployeeData() {
  if (!selectedId.value) {
    employeeData.value = null;
    return;
  }
  loading.value = true;
  try {
    let result;
    if (statMode.value === "monthly") {
      const y = currentMonth.value.year();
      const m = currentMonth.value.month() + 1;
      result = await statsApi.employee(selectedId.value, "monthly", y, m);
    } else if (statMode.value === "yearly") {
      result = await statsApi.employee(
        selectedId.value,
        "yearly",
        currentYear.value,
      );
    } else {
      result = await statsApi.employee(selectedId.value, "cumulative");
    }
    employeeData.value = result;
    dayTypeFilterValues.value = [];
    await nextTick();
    renderCharts();
  } finally {
    loading.value = false;
  }
}

function onEmployeeChange() {
  dayTypeFilterValues.value = [];
  loadEmployeeData();
}

// 月份/年份导航
function prevMonth() {
  currentMonth.value = currentMonth.value.subtract(1, "month");
}
function nextMonth() {
  currentMonth.value = currentMonth.value.add(1, "month");
}
function goThisMonth() {
  currentMonth.value = dayjs();
}
function prevYear() {
  currentYear.value--;
}
function nextYear() {
  currentYear.value++;
}
function goThisYear() {
  currentYear.value = dayjs().year();
}

// ===== ECharts =====
const trendChartRef = ref(null);
const pieChartRef = ref(null);
let trendChart = null;
let pieChart = null;

function renderTrendChart() {
  if (!trendChartRef.value) return;
  if (!trendChart) trendChart = echarts.init(trendChartRef.value);
  const trend = employeeData.value?.monthly_trend || [];
  trendChart.setOption({
    tooltip: { trigger: "axis" },
    legend: { data: ["工作日(含调休补班)", "周末", "节假日", "合计"], top: 0 },
    grid: { left: 36, right: 16, top: 40, bottom: 28 },
    xAxis: {
      type: "category",
      data: trend.map((m) => m.month),
      axisLabel: { fontSize: 11 },
    },
    yAxis: { type: "value", minInterval: 1, axisLabel: { fontSize: 11 } },
    series: [
      {
        name: "工作日(含调休补班)",
        type: "line",
        smooth: true,
        symbol: "circle",
        symbolSize: 6,
        data: trend.map((m) => m.workday),
        itemStyle: { color: "#217b57" },
      },
      {
        name: "周末",
        type: "line",
        smooth: true,
        symbol: "circle",
        symbolSize: 6,
        data: trend.map((m) => m.weekend),
        itemStyle: { color: "#335c96" },
      },
      {
        name: "节假日",
        type: "line",
        smooth: true,
        symbol: "circle",
        symbolSize: 6,
        data: trend.map((m) => m.holiday),
        itemStyle: { color: "#b6333a" },
      },
      {
        name: "合计",
        type: "line",
        smooth: true,
        symbol: "circle",
        symbolSize: 7,
        data: trend.map((m) => m.total),
        itemStyle: { color: "#ad6c1a" },
        lineStyle: { width: 3, type: "dashed" },
      },
    ],
  });
}

function renderPieChart() {
  if (!pieChartRef.value) return;
  if (!pieChart) pieChart = echarts.init(pieChartRef.value);
  const rawData = employeeData.value?.day_type_distribution || [];
  const data = rawData.map((d) => ({
    ...d,
    name: d.name === "工作日" ? "工作日(含调休补班)" : d.name,
  }));
  pieChart.setOption({
    tooltip: { trigger: "item", formatter: "{b}: {c}天 ({d}%)" },
    legend: {
      bottom: 0,
      left: "center",
      itemWidth: 12,
      itemHeight: 12,
      textStyle: { fontSize: 12 },
    },
    series: [
      {
        type: "pie",
        radius: ["35%", "65%"],
        center: ["50%", "45%"],
        avoidLabelOverlap: true,
        label: { show: true, formatter: "{b}: {c}天", fontSize: 12 },
        data,
        color: ["#217b57", "#335c96", "#b6333a"],
      },
    ],
  });
}

function renderCharts() {
  renderTrendChart();
  renderPieChart();
}

function handleResize() {
  trendChart?.resize();
  pieChart?.resize();
}

// ===== PDF 导出 =====
const stateText = (s) => (s === 1 ? "值班中" : s === 0 ? "不值班" : "已删除");

async function exportPDF() {
  if (!canEdit.value) {
    ElMessage.warning("请先登录后再导出");
    return;
  }
  if (
    !employeeData.value ||
    employeeData.value.overview.total_duty_days === 0
  ) {
    ElMessage.warning("当前无数据可导出");
    return;
  }
  exporting.value = true;
  const emp = employeeData.value.employee || {};
  const fileName = `${emp.name || "员工"}_值班报告_${periodLabel.value}.pdf`;
  // 先弹出保存对话框（必须在用户手势同步上下文中调用）
  let fileHandle = null;
  if (window.showSaveFilePicker) {
    try {
      fileHandle = await window.showSaveFilePicker({
        suggestedName: fileName,
        types: [
          { description: "PDF 文件", accept: { "application/pdf": [".pdf"] } },
        ],
      });
    } catch (e) {
      if (e.name === "AbortError") {
        exporting.value = false;
        return;
      }
      fileHandle = null;
    }
  }
  // 遮罩层：在 try 外声明，以便 finally 中一定能移除（避免异常时遮罩永久锁死 UI）
  const overlay = document.createElement("div");
  overlay.style.cssText =
    "position:fixed;inset:0;background:rgba(255,255,255,0.97);z-index:99998;display:flex;align-items:center;justify-content:center;font-size:15px;color:#6f7785;";
  overlay.textContent = "正在生成 PDF 报告，请稍候...";
  document.body.appendChild(overlay);

  try {
    const html2canvasMod = await import("html2canvas");
    const html2canvas = html2canvasMod.default || html2canvasMod;
    const { jsPDF } = await import("jspdf");
    const data = employeeData.value;
    const ov = data.overview;
    const now = dayjs().format("YYYY-MM-DD HH:mm");
    const genDate = now.split(" ")[0];

    // HTML 转义：姓名、组名等字段来自用户输入，而下面是通过 innerHTML 拼装
    // PDF 内容。若不转义，把姓名改成 <img src=x onerror=...> 就能在查看报告时
    // 执行任意脚本（存储型 XSS）。所有动态字段都必须过一遍 esc()。
    const esc = (v) =>
      String(v ?? "").replace(/[&<>"']/g, (c) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[c]);

    const ovFreqFormula = (type) => {
      const map = {
        workday: { eligible: "eligible_workday", count: "workday" },
        weekend: { eligible: "eligible_weekend", count: "weekend" },
        holiday: { eligible: "eligible_holiday", count: "holiday" },
        total: { eligible: "eligible_total", count: "total_duty_days" },
      };
      const m = map[type];
      if (!m) return "";
      return `${ov[m.eligible] || 0}天统计 / ${ov[m.count] || 0}天值班`;
    };
    const calcFreqAndFormula = (row, type) => {
      const eligibleKey = {
        workday: "eligible_workday",
        weekend: "eligible_weekend",
        holiday: "eligible_holiday",
        total: "eligible",
      };
      const countKey = {
        workday: "workday",
        weekend: "weekend",
        holiday: "holiday",
        total: "total",
      };
      const eligible = row[eligibleKey[type]] || 0;
      const count = row[countKey[type]] || 0;
      if (!count || !eligible)
        return { freq: "-", formula: `${eligible}天统计 / ${count}天值班` };
      return {
        freq: `每${(eligible / count).toFixed(1)}天`,
        formula: `${eligible}天统计 / ${count}天值班`,
      };
    };

    // 捕获图表为图片
    const trendImg =
      trendChart?.getDataURL({
        type: "png",
        pixelRatio: 2,
        backgroundColor: "#fff",
      }) || "";
    const pieImg =
      pieChart?.getDataURL({
        type: "png",
        pixelRatio: 2,
        backgroundColor: "#fff",
      }) || "";

    // 月度明细表
    const trendRows = [...(data.monthly_trend || [])]
      .sort((a, b) => a.month.localeCompare(b.month))
      .map((m) => {
        const wf = calcFreqAndFormula(m, "workday"),
          wef = calcFreqAndFormula(m, "weekend");
        const hf = calcFreqAndFormula(m, "holiday"),
          tf = calcFreqAndFormula(m, "total");
        return `<tr>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center">${esc(m.month)}</td><td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center">${m.workday || 0}</td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center;color:#217b57;font-weight:bold">${wf.freq}<br/><span style="font-size:10px;color:#a2a9b6;font-weight:normal">${wf.formula}</span></td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center">${m.weekend || 0}</td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center;color:#335c96;font-weight:bold">${wef.freq}<br/><span style="font-size:10px;color:#a2a9b6;font-weight:normal">${wef.formula}</span></td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center">${m.holiday || 0}</td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center;color:#b6333a;font-weight:bold">${hf.freq}<br/><span style="font-size:10px;color:#a2a9b6;font-weight:normal">${hf.formula}</span></td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center;font-weight:bold">${m.total}</td>
        <td style="padding:4px 3px;border:1px solid #e3e6ec;text-align:center;color:#ad6c1a;font-weight:bold">${tf.freq}<br/><span style="font-size:10px;color:#a2a9b6;font-weight:normal">${tf.formula}</span></td>
      </tr>`;
      })
      .join("");

    const allDuties = [...(data.all_duties || [])].sort((a, b) =>
      a.date.localeCompare(b.date),
    );
    const renderDutyRow = (d) => `<tr>
      <td style="padding:3px 6px;border:1px solid #e3e6ec;text-align:center">${esc(d.date)}</td>
      <td style="padding:3px 6px;border:1px solid #e3e6ec;text-align:center">${esc(d.slot_label || "全天")}</td>
      <td style="padding:3px 6px;border:1px solid #e3e6ec;text-align:center">${d.day_type === "holiday" && d.holiday_name ? esc(d.holiday_name) : esc(dayTypeMap[d.day_type] || d.day_type)}</td>
      <td style="padding:3px 6px;border:1px solid #e3e6ec">${esc(d.group_name || "-")}</td>
      <td style="padding:3px 6px;border:1px solid #e3e6ec">${d.coworkers?.length ? esc(d.coworkers.join("、")) : "单独值班"}</td>
    </tr>`;
    const dutyHeaderHtml = `<thead><tr style="background:#f7f8fa">
      <th style="padding:4px 6px;border:1px solid #e3e6ec;text-align:center">日期</th>
      <th style="padding:4px 6px;border:1px solid #e3e6ec;text-align:center">时段</th>
      <th style="padding:4px 6px;border:1px solid #e3e6ec;text-align:center">性质</th>
      <th style="padding:4px 6px;border:1px solid #e3e6ec;text-align:center">值班组</th>
      <th style="padding:4px 6px;border:1px solid #e3e6ec;text-align:center">同班人员</th>
    </tr></thead>`;

    const wrapperStyle =
      'font-family:"Microsoft YaHei","PingFang SC",sans-serif;color:#1b2028;padding:16px 20px 36px 20px;width:750px';

    // 各 section 独立 HTML
    const sections = [
      // 1. 报告头 + 基本信息
      `<div style="${wrapperStyle}">
        <div style="text-align:center;border-bottom:2px solid #3f4bd0;padding-bottom:10px;margin-bottom:12px">
          <div style="font-size:11px;color:#6f7785;letter-spacing:2px">SHIFT SCHEDULE SYSTEM</div>
          <div style="font-size:20px;font-weight:bold;color:#333ca8;margin:3px 0">个人值班数据报告</div>
          <div style="font-size:11px;color:#6f7785">生成时间：${now}</div>
        </div>
        <table style="width:100%;font-size:13px;margin-bottom:0;border-collapse:collapse">
          <tr><td style="background:#eff1f5;padding:5px 10px;width:90px;font-weight:bold">姓名</td><td style="padding:5px 10px">${esc(emp.name || "-")}</td><td style="background:#eff1f5;padding:5px 10px;width:90px;font-weight:bold">状态</td><td style="padding:5px 10px">${esc(stateText(emp.state))}</td></tr>
          <tr><td style="background:#eff1f5;padding:5px 10px;font-weight:bold">所属组</td><td style="padding:5px 10px">${esc(emp.group_name || "未分组")}</td><td style="background:#eff1f5;padding:5px 10px;font-weight:bold">统计区间</td><td style="padding:5px 10px">${esc(periodLabel.value)}</td></tr>
        </table>
      </div>`,
      // 2. 概览统计卡片
      `<div style="${wrapperStyle}">
        <div style="font-size:14px;font-weight:bold;margin-bottom:8px;border-left:3px solid #3f4bd0;padding-left:8px">概览统计</div>
        <table style="width:100%;font-size:12px;border-collapse:collapse">
          <tr>
            <td style="background:#eef1fe;padding:8px;text-align:center;border:1px solid #c2cbfb"><div style="font-size:10px;color:#6f7785">累计值班</div><div style="font-size:20px;font-weight:bold;color:#333ca8">${ov.total_duty_days}<span style="font-size:11px">天</span></div></td>
            <td style="background:#eef1fe;padding:8px;text-align:center;border:1px solid #c2cbfb"><div style="font-size:10px;color:#6f7785">统计天数</div><div style="font-size:20px;font-weight:bold;color:#333ca8">${ov.eligible_total}<span style="font-size:11px">天</span></div></td>
            <td style="background:#eefaf4;padding:8px;text-align:center;border:1px solid #b0e4cb"><div style="font-size:10px;color:#6f7785">工作日(含调休补班)频率</div><div style="font-size:15px;font-weight:bold;color:#217b57">${ov.freq_workday ? "每" + ov.freq_workday + "天" : "-"}</div><div style="font-size:9px;color:#a2a9b6">${ovFreqFormula("workday")}</div></td>
          </tr>
          <tr>
            <td style="background:#eef1fe;padding:8px;text-align:center;border:1px solid #c2cbfb"><div style="font-size:10px;color:#6f7785">周末频率</div><div style="font-size:15px;font-weight:bold;color:#335c96">${ov.freq_weekend ? "每" + ov.freq_weekend + "天" : "-"}</div><div style="font-size:9px;color:#a2a9b6">${ovFreqFormula("weekend")}</div></td>
            <td style="background:#fdf2f2;padding:8px;text-align:center;border:1px solid #f6cbcb"><div style="font-size:10px;color:#6f7785">节假日频率</div><div style="font-size:15px;font-weight:bold;color:#b6333a">${ov.freq_holiday ? "每" + ov.freq_holiday + "天" : "-"}</div><div style="font-size:9px;color:#a2a9b6">${ovFreqFormula("holiday")}</div></td>
            <td style="background:#fdf8ee;padding:8px;text-align:center;border:1px solid #f2d89e"><div style="font-size:10px;color:#6f7785">综合频率</div><div style="font-size:15px;font-weight:bold;color:#ad6c1a">${ov.frequency ? "每" + ov.frequency + "天" : "-"}</div><div style="font-size:9px;color:#a2a9b6">${ovFreqFormula("total")}</div></td>
          </tr>
        </table>
      </div>`,
    ];

    // 3. 趋势图（如果有）
    if (trendImg) {
      sections.push(`<div style="${wrapperStyle}">
        <div style="font-size:14px;font-weight:bold;margin-bottom:8px;border-left:3px solid #217b57;padding-left:8px">月度值班趋势</div>
        <div style="text-align:center"><img src="${trendImg}" style="max-width:100%;border:1px solid #e3e6ec;border-radius:4px"/></div>
      </div>`);
    }
    // 4. 饼图（如果有）
    if (pieImg) {
      sections.push(`<div style="${wrapperStyle}">
        <div style="font-size:14px;font-weight:bold;margin-bottom:8px;border-left:3px solid #ad6c1a;padding-left:8px">日期性质分布</div>
        <div style="text-align:center"><img src="${pieImg}" style="max-width:100%;border:1px solid #e3e6ec;border-radius:4px"/></div>
      </div>`);
    }
    // 5. 月度明细表
    sections.push(`<div style="${wrapperStyle}">
      <div style="font-size:14px;font-weight:bold;margin-bottom:8px;border-left:3px solid #3f4bd0;padding-left:8px">月度频率明细</div>
      <table style="width:100%;font-size:11px;border-collapse:collapse">
        <thead><tr style="background:#f7f8fa">
          <th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">月份</th><th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">工作日(含调休补班)</th><th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">工作日(含调休补班)频率</th>
          <th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">周末</th><th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">周末频率</th>
          <th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">节假日</th><th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">节假日频率</th>
          <th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">合计</th><th style="padding:5px 3px;border:1px solid #e3e6ec;text-align:center">合计频率</th>
        </tr></thead>
        <tbody>${trendRows}</tbody>
      </table>
    </div>`);
    // 6. 值班记录（分块渲染，每块独立 section 避免 canvas 切片导致文字截断）
    const DUTY_CHUNK_SIZE = 30;
    const dutyTotalPages = Math.ceil(allDuties.length / DUTY_CHUNK_SIZE);
    for (let ci = 0; ci < dutyTotalPages; ci++) {
      const chunk = allDuties.slice(
        ci * DUTY_CHUNK_SIZE,
        (ci + 1) * DUTY_CHUNK_SIZE,
      );
      const chunkRows = chunk.map(renderDutyRow).join("");
      const pageLabel =
        dutyTotalPages > 1 ? `（第${ci + 1}/${dutyTotalPages}页）` : "";
      sections.push(`<div style="${wrapperStyle}">
        <div style="font-size:14px;font-weight:bold;margin-bottom:8px;border-left:3px solid #b6333a;padding-left:8px">所有值班记录（共${allDuties.length}条）${pageLabel}</div>
        <table style="width:100%;font-size:11px;border-collapse:collapse">
          ${dutyHeaderHtml}
          <tbody>${chunkRows}</tbody>
        </table>
      </div>`);
    }

    const html2canvasOpts = {
      scale: 2,
      useCORS: true,
      backgroundColor: "#ffffff",
      width: 750,
      windowWidth: 800,
      logging: false,
    };

    // 逐个 section 渲染：每个 section 独立 canvas，加到 PDF 时自动处理分页
    const pdf = new jsPDF("p", "mm", "a4");
    const pageW = 210,
      pageH = 297;
    const marginX = 15,
      marginTop = 20,
      marginBottom = 25; // 底部留更多空间避免截断
    const contentW = pageW - marginX * 2;
    const contentH = pageH - marginTop - marginBottom;
    let currentY = marginTop;

    for (let si = 0; si < sections.length; si++) {
      // sDiv 在循环内 try-finally 确保移除，避免异常时残留 DOM
      const sDiv = document.createElement("div");
      sDiv.style.cssText =
        "position:fixed;top:0;left:0;width:750px;background:#ffffff;z-index:99997;";
      sDiv.innerHTML = sections[si];
      document.body.appendChild(sDiv);

      try {
        // 等待图片加载
        const imgs = Array.from(sDiv.querySelectorAll("img"));
        await Promise.all(
          imgs.map((img) => {
            if (img.complete && img.naturalWidth > 0) return Promise.resolve();
            return new Promise((resolve) => {
              img.onload = resolve;
              img.onerror = resolve;
              setTimeout(resolve, 2000);
            });
          }),
        );
        await new Promise((r) => setTimeout(r, 100));

        // position:fixed 元素可能被视口高度裁剪，必须同时传入 height 和 windowHeight
        // 确保 html2canvas 捕获完整内容（含底部 padding），避免最后一行文字被截断
        const renderHeight = sDiv.scrollHeight;
        const sCanvas = await html2canvas(sDiv, {
          ...html2canvasOpts,
          height: renderHeight,
          windowHeight: renderHeight + 100,
        });

        const sHeightMm = (sCanvas.height * contentW) / sCanvas.width;
        const imgData = sCanvas.toDataURL("image/jpeg", 0.92);

        if (sHeightMm <= contentH) {
          // 整个 section 能放入当前页
          // 加 5mm 安全余量：html2canvas 亚像素渲染 + jsPDF addImage 缩放可能导致实际略高
          if (currentY + sHeightMm > pageH - marginBottom - 5) {
            pdf.addPage();
            currentY = marginTop;
          }
          pdf.addImage(imgData, "JPEG", marginX, currentY, contentW, sHeightMm);
          currentY += sHeightMm + 3;
        } else {
          // section 太长，需要分页渲染
          // 切片时加入 overlap：下一片回退若干像素重新渲染，避免文字在分页处被截断
          const pxPerMm = sCanvas.width / contentW;
          const OVERLAP_PX = 60; // 约 1-2 行文字高度，确保跨页文字完整
          const SLICE_SAFETY_MM = 5; // 安全余量，防止亚像素渲染导致内容溢出页底
          let srcY = 0;
          while (srcY < sCanvas.height) {
            // 当前页剩余可用高度（mm），减去安全余量
            const availMm = pageH - marginBottom - SLICE_SAFETY_MM - currentY;
            if (availMm < 15) {
              pdf.addPage();
              currentY = marginTop;
            }
            const usableMm = pageH - marginBottom - SLICE_SAFETY_MM - currentY;
            // 剩余空间能容纳的 canvas 像素数（向下取整，确保不超出页面）
            const pxThisPage = Math.floor(usableMm * pxPerMm);
            const remainingPx = sCanvas.height - srcY;
            const srcH = Math.min(pxThisPage, remainingPx);
            if (srcH <= 0) break;
            const pageCanvas = document.createElement("canvas");
            pageCanvas.width = sCanvas.width;
            pageCanvas.height = srcH;
            const ctx = pageCanvas.getContext("2d");
            ctx.drawImage(
              sCanvas,
              0,
              srcY,
              sCanvas.width,
              srcH,
              0,
              0,
              sCanvas.width,
              srcH,
            );
            const sliceHmm = srcH / pxPerMm;
            pdf.addImage(
              pageCanvas.toDataURL("image/jpeg", 0.92),
              "JPEG",
              marginX,
              currentY,
              contentW,
              sliceHmm,
            );
            currentY += sliceHmm + 2;
            srcY += srcH;
            // 还有更多内容：回退 overlap 像素，下一页从重叠处重新渲染，避免文字截断
            if (srcY < sCanvas.height) {
              srcY = Math.max(0, srcY - OVERLAP_PX);
              pdf.addPage();
              currentY = marginTop;
            }
          }
        }
      } finally {
        // 确保临时 DOM 一定被移除，即使 html2canvas 抛错
        if (sDiv.parentNode) document.body.removeChild(sDiv);
      }
    }

    // 保存
    if (fileHandle) {
      try {
        const writable = await fileHandle.createWritable();
        await writable.write(pdf.output("blob"));
        await writable.close();
        ElMessage.success("PDF 报告已导出");
      } catch (e) {
        pdf.save(fileName);
        ElMessage.success("PDF 报告已导出");
      }
    } else {
      pdf.save(fileName);
      ElMessage.success("PDF 报告已导出");
    }
  } catch (e) {
    console.error("PDF export error:", e);
    ElMessage.error("导出失败：" + (e?.message || "未知错误"));
  } finally {
    // 确保遮罩层一定被移除，避免异常时锁死 UI
    if (overlay.parentNode) document.body.removeChild(overlay);
    exporting.value = false;
  }
}

onMounted(async () => {
  // 加载所有人员列表（包括已删除但有值班记录的），但不自动选中——等用户手动选择
  try {
    allPersons.value = await statsApi.employeesWithHistory();
  } catch (e) {
    allPersons.value = [];
  }
  window.addEventListener("resize", handleResize);
});

onBeforeUnmount(() => {
  window.removeEventListener("resize", handleResize);
  trendChart?.dispose();
  pieChart?.dispose();
});

watch(selectedId, () => {
  trendChart?.dispose();
  pieChart?.dispose();
  trendChart = null;
  pieChart = null;
});

watch(statMode, () => {
  if (selectedId.value) loadEmployeeData();
});
watch(currentMonth, () => {
  if (statMode.value === "monthly" && selectedId.value) loadEmployeeData();
});
watch(currentYear, () => {
  if (statMode.value === "yearly" && selectedId.value) loadEmployeeData();
});

function freqDescription(freq) {
  if (!freq || freq === 0) return "-";
  return `每${freq.toFixed(1)}天`;
}

const dayTypeMap = {
  workday: "工作日",
  weekend: "周末",
  holiday: "节假日",
  vacation: "调休补班",
};
function dayTypeLabel(t) {
  return dayTypeMap[t] || t;
}
function dayTypeColor(t) {
  return (
    {
      workday: "bg-gray-100 text-gray-600",
      weekend: "bg-blue-100 text-blue-700",
      holiday: "bg-red-100 text-red-600",
    }[t] || ""
  );
}
function weekdayLabel(dateStr) {
  const d = dayjs(dateStr);
  const names = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
  return names[d.day()];
}
</script>

<template>
  <div class="page">
    <!-- 头部 -->
    <div class="page-head">
      <div>
        <h1 class="page-title">个人查询</h1>
        <p class="page-desc">查询单个人员的值班历史、趋势与统计分析</p>
      </div>
      <button
        v-if="
          canEdit &&
          employeeData &&
          employeeData.overview &&
          employeeData.overview.total_duty_days > 0
        "
        class="btn-ghost"
        :disabled="exporting"
        @click="exportPDF"
      >
        <el-icon><Download /></el-icon>
        <span v-if="!exporting">导出报告</span>
        <span v-else>导出中...</span>
      </button>
    </div>

    <!-- 人员搜索 + 统计模式 + 周期导航 -->
    <div class="toolbar">
      <el-select
        v-model="selectedId"
        filterable
        clearable
        placeholder="搜索选择人员"
        size="small"
        style="width: 220px"
        :fit-input-width="false"
        popper-class="person-select-popper"
        @change="onEmployeeChange"
        @clear="
          selectedId = null;
          employeeData = null;
        "
      >
        <el-option
          v-for="emp in employees"
          :key="emp.id"
          :label="emp.name"
          :value="emp.id"
        >
          <div class="flex items-center gap-1.5 w-full">
            <span
              class="text-[13px]"
              :class="emp.deleted ? 'text-[#8a909b]' : 'text-[#3f4652]'"
            >{{ emp.name }}</span>
            <span
              v-if="!emp.deleted && emp.group_name"
              class="text-[11px] truncate max-w-[96px]"
              style="color: var(--color-faint)"
            >{{ emp.group_name }}</span>
            <span
              class="ml-auto pill"
              :class="personState(emp).cls"
            >{{ personState(emp).label }}</span>
            <span
              v-if="emp.merged_count > 0"
              class="pill pill-info"
              :title="`已按姓名整合 ${emp.merged_count} 条同名旧记录（历史账号），统计合并展示`"
            >含{{ emp.merged_count }}条旧记录</span>
          </div>
        </el-option>
      </el-select>

      <div class="seg">
        <button
          v-for="opt in modeOptions"
          :key="opt.value"
          class="seg-item"
          :class="statMode === opt.value ? 'seg-item-active' : ''"
          @click="statMode = opt.value"
        >
          {{ opt.label }}
        </button>
      </div>

      <!-- 月份导航 -->
      <template v-if="statMode === 'monthly'">
        <div class="divider-v"></div>
        <button class="btn-ghost px-2" @click="prevMonth"><el-icon><ArrowLeft /></el-icon></button>
        <span class="num text-[13px] font-semibold min-w-[96px] text-center" style="color: var(--color-text)">
          {{ currentMonth.format("YYYY 年 M 月") }}
        </span>
        <button class="btn-ghost px-2" @click="nextMonth"><el-icon><ArrowRight /></el-icon></button>
        <button class="btn-ghost" @click="goThisMonth">本月</button>
        <el-date-picker
          v-model="monthPickerValue"
          type="month"
          format="YYYY 年 M 月"
          placeholder="跳转"
          :clearable="false"
          size="small"
          style="width: 128px"
        />
      </template>

      <!-- 年份导航 -->
      <template v-if="statMode === 'yearly'">
        <div class="divider-v"></div>
        <button class="btn-ghost px-2" @click="prevYear"><el-icon><ArrowLeft /></el-icon></button>
        <span class="num text-[13px] font-semibold min-w-[72px] text-center" style="color: var(--color-text)">{{ currentYear }} 年</span>
        <button class="btn-ghost px-2" @click="nextYear"><el-icon><ArrowRight /></el-icon></button>
        <button class="btn-ghost" @click="goThisYear">本年</button>
        <el-date-picker
          v-model="yearPickerValue"
          type="year"
          format="YYYY 年"
          placeholder="跳转"
          :clearable="false"
          size="small"
          style="width: 108px"
        />
      </template>

      <div class="ml-auto text-xs" style="color: var(--color-muted)">
        当前区间 <span class="font-medium" style="color: var(--color-text-secondary)">{{ periodLabel }}</span>
      </div>
    </div>

    <!-- 数据区 -->
    <div v-loading="loading">
      <template v-if="employeeData && employeeData.overview">
        <!-- Sticky 员工信息条 -->
        <div class="card px-3.5 py-2.5 mb-3 sticky top-0 z-10 flex items-center justify-between flex-wrap gap-3" style="box-shadow: 0 4px 12px -8px rgba(16,20,26,0.18)">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="text-[15px] font-semibold" style="color: var(--color-text)">{{ employeeData.employee?.name }}</span>
            <span class="pill" :class="personState(employeeData.employee).cls">{{ personState(employeeData.employee).label }}</span>
            <span
              v-if="employeeData.employee?.merged_count > 0"
              class="pill pill-info"
              :title="`已按姓名整合 ${employeeData.employee.merged_count} 条同名旧记录（编号 ${(employeeData.employee.merged_ids || []).join('、')}），历史统计已合并`"
            >已整合 {{ employeeData.employee.merged_count }} 条同名旧记录</span>
            <span class="text-xs" style="color: var(--color-muted)">
              当前组 <span class="font-medium" style="color: var(--color-text-secondary)">{{ employeeData.employee?.group_name || "未分组" }}</span>
            </span>
            <span class="text-xs" style="color: var(--color-muted)">
              共 <span class="num font-semibold" style="color: var(--color-text-secondary)">{{ employeeData.duty_days?.length || 0 }}</span> 天值班
            </span>
          </div>
          <div class="text-xs" style="color: var(--color-muted)">
            {{ periodLabel }}
          </div>
          <!-- 历史组轨迹：换过组的人能看到自己待过哪些组、各从何时到何时；
               统计口径是「这个人」的全部值班，不因换组而分段 -->
          <div
            v-if="employeeData.group_history?.length"
            class="w-full flex items-center gap-1.5 flex-wrap pt-1.5"
            style="border-top: 1px dashed var(--color-border)"
          >
            <span class="text-xs" style="color: var(--color-muted)">组轨迹</span>
            <span
              v-for="gh in employeeData.group_history"
              :key="gh.group_name"
              class="pill pill-neutral whitespace-nowrap"
            >
              {{ gh.group_name }}
              <span class="num opacity-60">{{ gh.first_date }} ~ {{ gh.last_date }}</span>
            </span>
          </div>
        </div>

        <template v-if="employeeData.overview.total_duty_days > 0">
          <!-- 概览数字 -->
          <div class="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-2.5 mb-3">
            <div class="metric">
              <div class="metric-label">累计值班</div>
              <div class="metric-value">{{ employeeData.overview.total_duty_days }}</div>
              <div class="metric-sub">天</div>
            </div>
            <div class="metric">
              <div class="metric-label">统计天数</div>
              <div class="metric-value">{{ employeeData.overview.eligible_total }}</div>
              <div class="metric-sub">{{ employeeData.monthly_trend?.length || 0 }} 个月累计</div>
            </div>
            <div class="metric">
              <div class="metric-label">工作日(含调休补班)频率</div>
              <div class="metric-value" style="color: #217b57">{{ freqDescription(employeeData.overview.freq_workday) }}</div>
              <div class="metric-sub">{{ overviewFreqFormula("workday") }}</div>
            </div>
            <div class="metric">
              <div class="metric-label">周末频率</div>
              <div class="metric-value" style="color: #335c96">{{ freqDescription(employeeData.overview.freq_weekend) }}</div>
              <div class="metric-sub">{{ overviewFreqFormula("weekend") }}</div>
            </div>
            <div class="metric">
              <div class="metric-label">节假日频率</div>
              <div class="metric-value" style="color: #b6333a">{{ freqDescription(employeeData.overview.freq_holiday) }}</div>
              <div class="metric-sub">{{ overviewFreqFormula("holiday") }}</div>
            </div>
            <div class="metric">
              <div class="metric-label">综合频率</div>
              <div class="metric-value" style="color: #ad6c1a">{{ freqDescription(employeeData.overview.frequency) }}</div>
              <div class="metric-sub">{{ overviewFreqFormula("total") }}</div>
            </div>
          </div>

          <!-- 图表区 -->
          <div class="grid grid-cols-1 lg:grid-cols-[1.6fr_1fr] gap-3 mb-3">
            <div class="card p-3.5">
              <div class="section-title mb-2">月度值班趋势</div>
              <div ref="trendChartRef" style="width: 100%; height: 280px"></div>
            </div>
            <div class="card p-3.5">
              <div class="section-title mb-2">日期性质分布</div>
              <div ref="pieChartRef" style="width: 100%; height: 280px"></div>
            </div>
          </div>

          <!-- 月度频率明细表格 -->
          <div class="card mb-3">
            <div class="flex items-center justify-between px-3.5 py-2.5 flex-wrap gap-3" style="border-bottom: 1px solid var(--color-border)">
              <div class="section-title">月度频率明细</div>
              <div class="flex items-center gap-2 text-xs" style="color: var(--color-muted)">
                <span>频率计算</span>
                <div class="seg">
                  <button
                    v-for="opt in [
                      { value: 'workday', label: '工作日(含调休补班)', color: '#217b57' },
                      { value: 'weekend', label: '周末', color: '#335c96' },
                      { value: 'holiday', label: '节假日', color: '#b6333a' },
                    ]"
                    :key="opt.value"
                    class="seg-item"
                    :class="freqTypes.includes(opt.value) ? 'seg-item-active' : 'opacity-50'"
                    @click="toggleFreqType(opt.value)"
                  >
                    <span class="inline-block w-1.5 h-1.5 rounded-full mr-1 align-middle" :style="{ backgroundColor: opt.color }"></span>{{ opt.label }}
                  </button>
                </div>
              </div>
            </div>
            <el-table :data="sortedMonthlyTrend" style="width: 100%" size="small" max-height="520">
              <el-table-column prop="month" width="100">
                <template #header>
                  <span class="cursor-pointer select-none" :class="sortHeaderClass('month')" @click="toggleSort('month')">月份 <span v-html="sortIconHtml('month')"></span></span>
                </template>
                <template #default="{ row }">
                  <span class="num font-medium">{{ row.month }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="group_name" label="当时所在组" width="130" align="center">
                <template #default="{ row }">
                  <span class="text-xs" style="color: var(--color-text-secondary)">{{ row.group_name || "-" }}</span>
                </template>
              </el-table-column>
              <el-table-column align="center">
                <template #header>
                  <span class="cursor-pointer select-none" :class="sortHeaderClass('workday')" @click="toggleSort('workday')">工作日(含调休补班) <span v-html="sortIconHtml('workday')"></span></span>
                </template>
                <template #default="{ row }">
                  <span class="num" :class="sortKey === 'workday' ? 'font-semibold' : ''" :style="sortKey === 'workday' ? 'color: #217b57' : ''">{{ row.workday || 0 }}</span>
                </template>
              </el-table-column>
              <el-table-column align="center">
                <template #header>
                  <span class="cursor-pointer select-none" :class="sortHeaderClass('weekend')" @click="toggleSort('weekend')">周末 <span v-html="sortIconHtml('weekend')"></span></span>
                </template>
                <template #default="{ row }">
                  <span class="num" :class="sortKey === 'weekend' ? 'font-semibold' : ''" :style="sortKey === 'weekend' ? 'color: #335c96' : ''">{{ row.weekend || 0 }}</span>
                </template>
              </el-table-column>
              <el-table-column align="center">
                <template #header>
                  <span class="cursor-pointer select-none" :class="sortHeaderClass('holiday')" @click="toggleSort('holiday')">节假日 <span v-html="sortIconHtml('holiday')"></span></span>
                </template>
                <template #default="{ row }">
                  <span class="num" :class="sortKey === 'holiday' ? 'font-semibold' : ''" :style="sortKey === 'holiday' ? 'color: #b6333a' : ''">{{ row.holiday || 0 }}</span>
                </template>
              </el-table-column>
              <el-table-column align="center">
                <template #header>
                  <span class="cursor-pointer select-none" :class="sortHeaderClass('total')" @click="toggleSort('total')">合计 <span v-html="sortIconHtml('total')"></span></span>
                </template>
                <template #default="{ row }">
                  <span class="num font-semibold" :style="sortKey === 'total' ? 'color: #ad6c1a' : 'color: var(--color-text)'">{{ row.total }}</span>
                </template>
              </el-table-column>
              <el-table-column align="center" min-width="140">
                <template #header>
                  <span class="cursor-pointer select-none" :class="sortHeaderClass('freq')" @click="toggleSort('freq')">{{ customFreqLabel }} <span v-html="sortIconHtml('freq')"></span></span>
                </template>
                <template #default="{ row }">
                  <span class="num text-[13px] font-semibold" style="color: var(--color-primary)">
                    {{ customFreq(row) === "-" ? "-" : `每${customFreq(row)}天` }}
                  </span>
                  <div class="text-[10px]" style="color: var(--color-faint)">
                    {{ freqFormula(row) }}
                  </div>
                </template>
              </el-table-column>
            </el-table>
          </div>

          <!-- 所有值班记录（日期可排序 + 性质可筛选） -->
          <div class="card">
            <div class="flex items-center justify-between px-3.5 py-2.5" style="border-bottom: 1px solid var(--color-border)">
              <div class="section-title">所有值班记录</div>
              <div class="text-xs" style="color: var(--color-muted)">
                共 <span class="num font-semibold" style="color: var(--color-text-secondary)">{{ filteredSortedDuties.length }}</span> 条
              </div>
            </div>
            <el-table
              :data="filteredSortedDuties"
              style="width: 100%"
              size="small"
              max-height="520"
              @filter-change="onFilterChange"
            >
              <el-table-column label="日期" prop="date" width="120">
                <template #header>
                  <span class="cursor-pointer select-none flex items-center gap-1" @click="toggleDutiesSort">
                    日期
                    <span :style="`color:${dutiesSortOrder === 'asc' ? '#217b57' : '#3f4bd0'};font-weight:bold`">
                      {{ dutiesSortOrder === "asc" ? "↑" : "↓" }}
                    </span>
                  </span>
                </template>
                <template #default="{ row }">
                  <span class="num font-medium">{{ row.date }}</span>
                </template>
              </el-table-column>
              <el-table-column label="星期" width="80" align="center">
                <template #default="{ row }">
                  <span class="text-xs" style="color: var(--color-muted)">{{ weekdayLabel(row.date) }}</span>
                </template>
              </el-table-column>
              <el-table-column
                label="性质"
                prop="day_type"
                column-key="day_type"
                width="132"
                align="center"
                :filters="dayTypeFilters"
                :filter-method="(value, row) => row.day_type === value"
              >
                <template #default="{ row }">
                  <!-- 节假日直接以节日名展示（如「清明节」），不再重复写「节假日」 -->
                  <span v-if="row.day_type === 'holiday' && row.holiday_name" class="day-badge day-badge-holiday">{{ row.holiday_name }}</span>
                  <span v-else class="day-badge" :class="'day-badge-' + row.day_type">{{ dayTypeLabel(row.day_type) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="时段" width="90" align="center">
                <template #default="{ row }">
                  <span class="pill pill-neutral">{{ row.slot_label || "全天" }}</span>
                </template>
              </el-table-column>
              <el-table-column label="值班组" prop="group_name" width="140">
                <template #default="{ row }">
                  <span class="font-medium">{{ row.group_name || "-" }}</span>
                </template>
              </el-table-column>
              <el-table-column label="同班人员">
                <template #default="{ row }">
                  <span v-if="row.coworkers.length === 0" class="text-xs" style="color: var(--color-faint)">单独值班</span>
                  <span v-else style="color: var(--color-text-secondary)">{{ row.coworkers.join("、") }}</span>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </template>

        <!-- 无数据 -->
        <div v-else class="card p-14 text-center">
          <el-icon size="28" class="mb-2" style="color: var(--color-faint)"><DataAnalysis /></el-icon>
          <div class="text-[13px] mb-1" style="color: var(--color-text-secondary)">该区间暂无值班数据</div>
          <div class="text-xs" style="color: var(--color-faint)">请切换其他时间段或选择其他人员</div>
        </div>
      </template>

      <!-- 未选择人员 -->
      <div v-else-if="!loading" class="card p-14 text-center">
        <el-icon size="28" class="mb-2" style="color: var(--color-faint)"><UserFilled /></el-icon>
        <div class="text-[13px]" style="color: var(--color-text-secondary)">请从上方选择一位人员查看值班分析</div>
      </div>
    </div>
  </div>
</template>
