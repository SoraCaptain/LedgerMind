# Frontend 手机网页版适配计划

> 目标：手机浏览器访问（局域网 `:5173` dev / `:8501` nginx）获得原生 App 般的移动端体验。
> 策略：**单代码库 + Tailwind 响应式断点（CSS-first）**，不做独立移动站点。
> 断点约定：`md`（768px）以下 = 移动端。

## 现状问题清单

| 问题 | 位置 |
|------|------|
| 固定 224px 侧边栏 + `ml-56` 内容偏移，手机上内容被挤掉 | `AppShell.tsx` / `Sidebar.tsx` |
| 8 列交易表格横向溢出 | `transactions.tsx` |
| `grid-cols-4` 统计卡在手机上过窄 | `dashboard.tsx` / `reports.tsx` |
| 账户/账本/仪表盘全部 table 布局 | `accounts.tsx` / `ledgers.tsx` / `account-detail.tsx` |
| `h-screen` 在移动端键盘弹出/地址栏收起时布局错乱 | `AppShell.tsx` / `chat.tsx` |
| 输入框 font-size < 16px → iOS 聚焦自动放大页面 | 全部表单 |
| 无 safe-area 处理（iPhone 刘海/小白条遮挡） | 全局 |
| 无 theme-color / PWA manifest，浏览器 Chrome 感强 | `index.html` |

---

## Phase 1 — 全局基础（基础设施）

1. **`index.html`**
   - viewport 加 `viewport-fit=cover`
   - 加 `<meta name="theme-color" content="#0F172A">`、`apple-mobile-web-app-capable`
2. **`index.css`**
   - `html` 加 `overscroll-behavior: none`（防橡皮筋带出空白）
   - `-webkit-tap-highlight-color: transparent`
   - 所有 `input/select/textarea` 设 `font-size: 16px`（防 iOS 聚焦缩放）——用 `@layer base` 全局规则
   - 工具类：`.pt-safe` / `.pb-safe`（`env(safe-area-inset-*)`）备用
3. **高度单位**：`h-screen` → `h-dvh`（`AppShell`、`chat.tsx`），解决移动端动态视口问题（Tailwind 3.4+ 原生支持 `dvh`；若版本不支持则 `style` 内联 `100dvh`）

## Phase 2 — 导航壳改造（核心，一次改动全局生效）

**移动端：底部 Tab 栏（Bottom Tab Bar），桌面端：保留现有侧边栏。**

`AppShell.tsx` 重构：
```
<div class="flex h-dvh">
  <Sidebar class="hidden md:flex" />        <!-- 桌面侧边栏 -->
  <div class="flex-1 flex flex-col min-w-0"> <!-- 移动端去掉 ml-56 → md:ml-56 -->
    <TopBar />            <!-- 移动端精简：标题 + LedgerSwitcher 收缩为图标/省略 -->
    <main class="flex-1 overflow-auto p-4 md:p-6 pb-20 md:pb-6" />  <!-- 给底栏留空间 -->
    <BottomNav class="md:hidden fixed bottom-0 inset-x-0" />  <!-- 新组件 -->
  </div>
</div>
```

**BottomNav 设计（新组件 `components/layout/BottomNav.tsx`）**：
- 5 个 Tab：`仪表盘 / 记账明细 / 账户 / AI 对话 / 更多`
- 「更多」点开上滑 Sheet（底部抽屉）：Reports、Ledgers、Budgets + LedgerSwitcher
- 图标改用已装的 `lucide-react`（替换现有 emoji，底栏下划线/高亮态与 Sidebar 一致）
- `pb-safe` 处理 iPhone 小白条；高度 ~56px
- 路由切换时 `main` 自动滚回顶部（scroll restoration）

## Phase 3 — 各页面响应式（表格 → 卡片列表）

通用手法：表格保留在 `md:` 以上；移动端换渲染分支（同一数据，两种 DOM）。
封装一个 `MobileList` 模式（不强行抽组件，页面内 `hidden md:block` + `md:hidden` 两段 JSX，简单直接）。

| 页面 | 移动端方案 |
|------|-----------|
| `dashboard.tsx` | `grid-cols-2 md:grid-cols-4`；InfoTable → 两行卡片（名称+类型 / 余额+币种）；Recent txns → 单行卡片（标题/类型徽章 + 金额右对齐 + 次行时间） |
| `transactions.tsx` | 日期分组已存在，直接沿用分组结构；组内每笔 → 卡片（title+account 上行、金额+时间右对齐下行、外币/汇率灰色小字）；筛选区改为可折叠（`<details>` 或图标展开），4 个 Select 换行 2×2；Add 表单 `grid-cols-1 md:grid-cols-2` |
| `accounts.tsx` | 表格 → 卡片（名称+类型徽章 / 余额右对齐 + 备注）；dnd-kit 已用 PointerSensor，移动端可拖，但卡片上加明显 drag handle；Add 表单 `grid-cols-1 md:grid-cols-2` |
| `ledgers.tsx` | 4 列小表 → 卡片（名称+币种 / 激活+删除按钮右对齐）；激活中的 ledger 显示高亮边框 |
| `reports.tsx` | stat 卡 `grid-cols-2 md:grid-cols-4`；recharts `ResponsiveContainer` 本身自适应，仅需调 XAxis 字号/倾斜；图表高度 300 → 移动端 240 |
| `chat.tsx` | 基本已适配；输入栏容器加 `pb-safe`；建议 grid 已有 `sm:grid-cols-2` 保持；消息气泡 `max-w-[85%]` |
| `account-detail.tsx` | 同 transactions：表格 → 卡片；明细页顶部余额数字加大居中 |

**触控规范（全页面统一检查）**：
- 可点击元素最小 44×44px（现有 `text-xs` 的删除/激活按钮要加大点击区）
- 删除按钮从 `🗑` emoji 换 lucide 图标 + 更大热区

## Phase 4 — PWA（可选，二期）

- `manifest.json`（name/icons/display: standalone/background: #0F172A）
- 图标 192/512（可用现有 💰 logo 简单生成）
- 效果：加到主屏幕后全屏运行、无浏览器地址栏
- Service worker 暂不做（离线缓存对记账工具价值低、复杂度高）

## 验证方式

1. Chrome DevTools 设备模拟（iPhone SE / Pixel 7 / iPad）过全部 7 个路由
2. 真机：手机连同一 Wi-Fi 访问 `http://<jetson-ip>:5173`（`vite --host 0.0.0.0` 已配置）
3. 重点回归：iOS Safari 键盘弹出（chat 输入）、Android 地址栏收起（dashboard 滚动）
4. 桌面回归：≥768px 布局与现状完全一致

## 实施顺序与工作量

| 阶段 | 预估 | 风险 |
|------|------|------|
| Phase 1 | 小 | 低 |
| Phase 2 | 中 | 中（导航重构，需回归桌面） |
| Phase 3 | 大（7 个页面逐个改） | 低（纯展示层） |
| Phase 4 | 小 | 低 |

预计一次会话可完成 Phase 1–3；Phase 4 单独一次。
