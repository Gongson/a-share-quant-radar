# 大盘 · 行业 · 个股三层量化雷达

一个统一的大盘—行业—个股量化看板：**一份 Tushare 原始快照、一套共享预处理与因子底座、一个每日调度任务**，驱动三层决策视图：

1. **大盘层**：26 项指标 → T/H/F/V/R、市场状态与风险闸门，只回答“能不能做”；
2. **行业层**：43 项指标 → 当日最多 5 个锁定方向，回答“往哪里看”；
3. **个股层**：在锁定方向的候选池内计算 31 项指标，通过 E4/E5 后按综合分取 Top 20，回答“具体选谁”。

> 当前状态：**已上线**。新站 [https://gongson.github.io/a-share-quant-radar/](https://gongson.github.io/a-share-quant-radar/) 已于 2026-12-30 完成首次生产构建（run `52735404502`，build/deploy 均成功），数据日 2026-12-29；公开仓库为 [Gongson/a-share-quant-radar](https://github.com/Gongson/a-share-quant-radar)。每日北京时间 07:00 由单一工作流自动更新。原型权重与门槛**未回测校准**，仅用于研究与观察，不构成投资建议。

## 系统链路

```text
Tushare / 巨潮（仅抓取阶段调用）
        │
        ▼  run_fetch.py（每个接口/参数只抓一次）
核心行情 ─ 成员关系 ─ 财务/预期 ─ 交易事件/筹码 ─ 市场上下文
        │
        ▼  统一快照（data/cache/*.pkl.gz，带 asOf 校验）
行业层选方向（最多 5 个，不补位）
        │  direction_members → 候选池
        ▼
候选上下文（公告 / major_news / 审计）
        │
        ▼  build_dashboard.py
大盘 26 项 + 行业 43 项 + 个股 31 项 → data/unified_dashboard.json
        │
        ├─ server.mjs：本地动态预览
        └─ build_static.py：dist/ 静态站 → GitHub Pages
```

计算模块全部是纯计算，不调用 Tushare；抓取层与计算层分离，任一抓取阶段失败即停止调度，不会发布不完整快照。

## 目录

```text
quant-radar/
  docs/
    DATA_DICTIONARY.md   # 统一口径、接口、字段、预处理、schema、验收
    WIREFRAME.md         # 页面布局与交互规格
  pipeline/
    tushare_client.py         # 限速、重试、Token 读取（支持 TUSHARE_TOKEN 环境变量）
    source_registry.py        # 接口/来源登记
    manifest.py / preprocess.py / base_panel.py
    fetch_core_market.py      # 全市场 1,000 日核心行情、复权、估值、资金、涨跌停
    fetch_membership.py       # 申万成员 + 概念 + 近 25 日成员
    fetch_financials.py       # 财务指标/三表/预告/快报/主营分项/report_rc
    fetch_events.py           # 龙虎榜、机构席位 250 日、大宗、筹码
    fetch_market_context.py   # 两融、宽基指数、估值、期货、公募持仓
    fetch_candidate_context.py# 巨潮公告、major_news、候选审计
    run_fetch.py              # 统一抓取阶段
    market_scoring.py / market_aggregation.py   # 大盘 26 项、T/H/F/V/R、风险闸门
    industry_layer.py         # 行业 43 项、方向准入、最多 5 方向
    stock_layer.py            # 个股 31 项、E4/E5、Top20（A/D 仅参考）
    build_dashboard.py        # 三层聚合为统一 JSON
    run_daily.py              # 每日唯一入口：抓取 → 选方向 → 候选 → 看板 → 静态站
    build_report.py / build_static.py
  public/                     # 原生静态前端（深色三层雷达）
  server.mjs                  # 本地服务器（8794）
  tests/                      # 119 项 Python 测试
  data/                       # 运行产物（不提交），仅 unified_demo.json 入库
  .github/workflows/daily-pages.yml
```

## 本地运行

```powershell
cd quant-radar

# 完整每日入口（抓取 + 计算 + 导出）；需要 TUSHARE_TOKEN 环境变量
python -m pipeline.run_daily

# 不重新抓取，仅用已有缓存重算/重新导出
python -m pipeline.run_daily --reuse-inputs

# 仅构建静态站（默认拒绝 demo / smoke / 非生产快照）
python -m pipeline.build_static --dashboard data/unified_dashboard.json --out dist

# 本地预览：优先读取 data/unified_dashboard.json，不存在时回退 unified_demo.json
node server.mjs
# http://127.0.0.1:8794 ; 接口 /api/health、/api/dashboard、POST /api/refresh
```

依赖见 `pipeline/requirements.txt`（numpy / pandas / pyarrow）。`TUSHARE_TOKEN` 可来自环境变量或本地 `.env`（不入库）。

## 每日自动化

`.github/workflows/daily-pages.yml`：

- `schedule: "0 23 * * *"` = 北京时间每天 **07:00**；另有 `workflow_dispatch`（可传 `core_days`，或选择复用缓存仅调试）。
- 单一任务入口 `python -m pipeline.run_daily`，抓取阶段只执行一次。
- 首次生产运行（2026-12-30，run `52735404502`）build 与 deploy 均成功，完整耗时约 37 分钟；核心/成员抓取并发为 16，Tushare 总请求速率仍受 420 次/分钟上限约束。首次 4 并发尝试因网络延迟在 73 分钟时取消且未部署，详见 [部署记录](docs/DEPLOYMENT.md)。
- 发布前执行脚本校验：非 demo、非 smoke、`production_ready=true`、26/26 项大盘指标 scored、最多 5 个方向、Top20 不补位、`dist/index.html` 不含未替换占位符。
- 校验通过后才上传 Pages artifact 并部署；任何阶段失败不会覆盖线上结果。
- 需要仓库 Secret：`TUSHARE_TOKEN`；Pages Source 使用 **GitHub Actions**。

## 统一口径要点

- **方案 A**：当日方向与候选池由批处理锁定；前端只调整个股权重、E4 阈值、筛选、排序与展示 TopN。
- **综合分**：默认组权重 趋势 40 / 资金 25 / 情绪 15 / 基本面 10 / 风险 10；风险组为减项；缺失与不适用不补 0，只在可用项上重归一。
- **E4/E5**：E4（ADV、自由流通市值、上市交易日、停牌/连续封板）与 E5（ST、退市风险、非标准审计、治理/新闻硬负面）是独立硬门槛，不因前端权重改变。
- **A/D 参考层**：A1–A4（公开信息与角色）、D1–D5（新闻事件）不进入综合分，只作研究参考；未覆盖不等于中性。
- **中性化**：按因子语义使用——财务/质量用同行业 × 同报告期的 PIT 比较；趋势/情绪/资金不做全局行业中性化。
- **数据可见性**：财务数据按公告日 PIT；停牌/缺失保持缺失，不用 0 或 50 伪造。
- **评分展示回退与原始缺失隔离**：大盘旧展示层的“缺失回退 50”只存在于 `p_scoring/scores`，原始聚合分位与覆盖率保持真实缺失。

## 已完成的真实数据验证

基于完整 1,000 个交易日快照（`asOf=20261229`）的本地运行：

- 抓取：核心行情 5,003 次调用 / 0 重试 / 约 876 秒（约 333 MB）；成员 755 次；财务 8 个报告期 + 主营分项 167,293 行；事件 291 次；市场上下文 175 次。
- 大盘：26/26 项指标具有真实滚动分位，`scores_reliable=true`。
  - 示例快照：T=32.2、H=38.5、F=58.2、V=57.5、R=21.4；状态“全面退潮 / 冰点”；风险闸门为“回避”（原型阈值）。
- 行业：624 个篮子，612 个可靠，33 个合格，锁定 5 个方向（示例：禽流感、橡胶、核污染防治、机器人执行器、ERP概念）。
- 个股：125 只候选，66 只通过 E4/E5，59 只门槛外，Top20 为 20 只不补位，平均指标覆盖 96.4%；31 项指标全部接入（A/D 仅参考）。
- 前后端一致性：用 Node 运行真实 `public/app.js` 重算引擎，与后端 Top20 顺序一致，综合分最大差 0.005。
- 测试：`python -m unittest discover -s tests` → **119 项全部通过**。
- 已真实导出静态站并验证：注入 JSON 可解析、`__INITIAL_DATA__` 已替换、报告生成正常。
- 云端真实构建：run `52735404502` 成功；公网页面、发布 JSON 与页面内嵌 JSON 的 `snapshot_id` 一致（`20261229-4b5e28fe0a08`），`is_demo=false`、`production_ready=true`、26/26 指标 scored、5 个方向、125 只候选、Top20 20 只；旧三站保持 HTTP 200。

> `major_news` 在本地调试和首次云端运行中均触发账户当日 40 次上限，D1–D5 当前只按公告覆盖（coverage=0.5）并在数据中明确标记 `major_news_status=failed`；未覆盖不等于中性。

## 已知限制

- 权重、风险闸门阈值、角色阈值、E4 数值均为原型初值，尚未回测校准。
- 新闻（尤其 `major_news`）来源与配额有限；公告只做标题级关键词/规则解析；D1–D5 只作参考。
- 行业层沿用旧 V1.1 核心 43 项（第 1–6 类）；第 7 类新闻/公告 12 项未纳入。
- 概念成员 P_vhist 使用当前成员回看 250 日，存在成分漂移/前视限制（沿用旧口径）。
- 与旧版的显式差异：统一使用复权对数收益与中心化 midrank 分位、缺失不补 0、概念聚类 C 分项重归一、方向剔除使用未舍入内部值等；详见各模块说明与 `docs/DATA_DICTIONARY.md`。
- 真实浏览器 GUI 截图/人工点验受本机锁定桌面限制未完成；已完成 Node 重算引擎一致性、静态导出、真实数据服务器冒烟与公网页面/数据校验。

## 部署与切换（已完成）

- 新仓库：[Gongson/a-share-quant-radar](https://github.com/Gongson/a-share-quant-radar)
- 公网页面：[https://gongson.github.io/a-share-quant-radar/](https://gongson.github.io/a-share-quant-radar/)
- 工作流：`daily-unified-radar`（`.github/workflows/daily-pages.yml`），`schedule: "0 23 * * *"`（UTC）= 北京时间每日 07:00；保留 `workflow_dispatch`。
- Pages Source：GitHub Actions；仓库 Secret `TUSHARE_TOKEN` 已配置（不记录值）。
- 首次成功生产运行：[run 52735404502](https://github.com/Gongson/a-share-quant-radar/actions/runs/52735404502)，commit [fbc44a1](https://github.com/Gongson/a-share-quant-radar/commit/fbc44a11ec1090d9ef1341f4f9164aec9b33ebc2)，2026-12-30 18:56–19:33（北京时间），build 与 deploy 均成功。
- 生产快照：数据日 2026-12-29，`snapshot_id=20261229-4b5e28fe0a08`；26/26 大盘指标 scored、5 个方向、125 只候选、Top20 20 只、门槛外 59 只；`is_demo=false`、`production_ready=true`。
- 旧三站：2026-12-30 移除三个旧工作流的 `schedule`；theme/stock 一并移除了工作流文件上的 `push` 触发，全部保留 `workflow_dispatch` 且工作流保持 active；旧站仍可访问（HTTP 200）。切换提交：sentiment `3218067`、theme `bf096ad`、stock `ae6c2e5`。
- 回退：可在旧仓库 Actions 手动运行三个旧工作流；详细记录见 [部署与切换记录](docs/DEPLOYMENT.md)。

> 首次每日 07:00 定时触发（2026-12-31）尚待实际到点验证。

详细口径与验收标准见 [统一数据字典](docs/DATA_DICTIONARY.md)，页面交互见 [页面线框](docs/WIREFRAME.md)。
