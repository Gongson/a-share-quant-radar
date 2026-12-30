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

首次部署运行正在执行；完成并通过公网校验后更新本节。

## 旧站切换

旧站切换将在新站首次成功部署并完成验收后执行。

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
- 每日 07:00 定时任务仍需在后续交易日由实际定时触发验证。
