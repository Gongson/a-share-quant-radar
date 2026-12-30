# 部署、验证与切换记录

## 新站信息

| 项目 | 值 |
|---|---|
| 公开仓库 | https://github.com/Gongson/a-share-quant-radar |
| 公开页面 | https://gongson.github.io/a-share-quant-radar/ |
| 工作流文件 | `.github/workflows/daily-pages.yml` |
| 工作流显示名 | `daily-unified-radar` |
| 定时 | `0 23 * * *`（UTC）= 北京时间每天 **07:00** |
| 手动触发 | `workflow_dispatch`，可传 `core_days`；`reuse_inputs` 仅用于调试 |
| Pages Source | GitHub Actions |
| 仓库 Secret | `TUSHARE_TOKEN`（只记录名称，不记录值） |
| 调度入口 | `python -m pipeline.run_daily`，抓取只执行一次 |

## 首次部署运行

- 首次成功生产运行（当前公网数据来源）：
  [Actions run 52735404502](https://github.com/Gongson/a-share-quant-radar/actions/runs/52735404502)
- 触发：`workflow_dispatch`；commit `fbc44a11ec1090d9ef1341f4f9164aec9b33ebc2`。
- 时间：2026-12-30 10:56:29–11:33:35 UTC（北京时间 18:56:29–19:33:35），约 37 分钟。
- 结果：`build`（统一管线、生产快照校验、Pages artifact 上传）成功；`deploy`（Deploy to GitHub Pages）成功。
- 生产快照：`as_of=2026-12-29`，`snapshot_id=20261229-4b5e28fe0a08`。
- 数据计数：大盘 26/26 项指标 scored；行业候选 33、锁定 5 个方向（篮子 624、可靠 612）；个股候选 125、E4/E5 通过 66、门槛外 59、Top20 20 只；个股平均覆盖 96.4%。
- 公网校验：首页 HTTP 200；页面内嵌 JSON 与 `data/unified_dashboard.json` 的 `snapshot_id` 一致；`is_demo=false`、`is_smoke=false`、`production_ready=true`；`report.md` 可访问；旧三站均 HTTP 200。
- 性能记录：首次尝试 run `52722802479` 采用 4 并发，核心行情 5,007 次调用用了 2,701 秒（约 45 分钟），在 73 分钟时人工取消，未生成或部署任何 Pages artifact。随后把核心/成员抓取并发提高到 16（Tushare 总量仍受 420 次/分钟限制），并并行化候选审计与公告抓取，成功运行缩短到约 37 分钟；失败尝试的日志保留在本地工作区临时目录，不入库。
- 云端 `major_news` 仍返回账户当日 40 次上限（40203），D1–D5 按公告部分覆盖（coverage=0.5）并在快照中标记 `major_news_status=failed`。

## 旧站切换

2026-12-30 11:34–11:36 UTC（北京时间 19:34–19:36）在新站首次成功部署和公网校验通过后执行：

| 旧站 | 工作流 ID | 切换提交 | 最终状态 | 触发方式 |
|---|---:|---|---|---|
| sentiment | 470629932 | `3218067590a3537ec078497d1527a9ef1c3b7a42` | active | 仅 `workflow_dispatch` |
| theme | 471872912 | `bf096adc0ad42dafb831624717dacf5196bd507a` | active | 仅 `workflow_dispatch` |
| stock | 473695877 | `ae6c2e56ed082022adbd7d08f667b127b87f0146` | active | 仅 `workflow_dispatch` |

- 三个旧工作流均移除了 `schedule`；theme/stock 同时移除了工作流文件上的 `push` 触发器。
- 切换提交前后分别禁用/启用旧工作流，避免提交本身触发一次旧的 Tushare 抓取；切换后未产生新的旧站运行记录。
- 旧三站页面仍可打开：
  [sentiment](https://gongson.github.io/a-share-sentiment-radar/)、
  [theme](https://gongson.github.io/a-share-theme-radar/)、
  [stock](https://gongson.github.io/a-share-stock-radar/)。

## 回退方式

旧三站仍保留为只读页面。需要回退时，可在对应仓库的 Actions 中手动运行
`Daily sentiment dashboard` / `Daily theme radar` / `Daily stock radar` 工作流；
本次切换同时移除了旧工作流的 `schedule`（定时）触发器，其中 theme/stock
还移除了工作流文件上的 `push` 触发器，以防切换提交本身触发旧抓数任务。

## 待验证 / 已知限制

- 原型权重、风险闸门阈值与角色阈值未回测校准。
- 新闻源（尤其 `major_news`）覆盖有限；D1–D5 为参考层，不进入综合分。
- 首次部署的浏览器 GUI 视觉验收受本机锁定桌面限制未完成；已通过
  Node 重算引擎、静态导出校验、API 冒烟与真实数据一致性检查。
- 首次每日 07:00 定时触发（2026-12-31 07:00 北京时间，即 2026-12-30 23:00 UTC）尚待实际到点验证；当前成功运行是手动 `workflow_dispatch`。
