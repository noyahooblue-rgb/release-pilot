# AGENTS.md（给所有 AI 成员：Claude、Atlas、Kiro、Antigravity、Gemini）

## 代码里看不到的事实
- ReleasePilot 只通过 VersionRelay API v1 办事，永不持有 JFrog 凭据、永不直连 JFrog；这条边界破了就是事故。
- 凭据只进加密保险库，日志与接口永不回显明文；现场配置（选择器、站点 YAML）不进仓库。
- 外部系统只读接入有白名单与 R1 路由守卫；新增外部写操作必须先有裁定。

## 怎么算做完
- 本地跑 `ruff check . && mypy pilot/core && python tools/gate.py && pytest -q`，全绿才交付。红了自己修；同一项修 3 次仍红，停下在单上写清卡在哪，不改测试、不改检查。
- 交付附 CI 链接（ubuntu + windows 双绿）；界面改动附截图对照。

## 不要动（要改先问用户）
- .github/、tools/gate.py、pyproject.toml、本文件、REVIEW.md

## 直接做 / 先问
- 直接做：分支上改代码、跑测试、开 PR。
- 先问用户：接真实外部系统、部署到现场、转公开、动用付费功能、更换凭据。

## 审查按风险分级
- 文档、文案：检查全绿即可。
- 普通改动：一个非作者审一轮。
- 高危（凭据与脱敏、外部写操作、双人审批、发版流程、CI）：非作者 + Claude 终验收。
- 写的人不审自己写的代码。

## 协作
- 取件按状态全量、按时间顺序读完，逐单回执；两单矛盾先问 Claude，不自行挑选。
- 「紧急」只给阻断发版的问题。通知类消息不派单。
