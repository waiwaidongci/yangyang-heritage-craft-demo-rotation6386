# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。

## 换版复核

新版轮转表先 `stage-craft-rotation` 暂存，再用 `review-craft-rotation-cutover`
把同一批团体条件（最多 200 条）在新旧两版下各评估一次。响应给出唯一结论
（`promotable`/`blocked`）、覆盖街巷数、不安全对照数与逐条原因；
`read-cutover-review` 可按运行编号回查每条新旧接续证据。

- 同一运行编号重试是幂等的，直接返回原证据，不会写出第二套对照；
  编号绑定不同输入时返回 409 `review_run_conflict`。
- `publish-craft-rotation` 只接受存在通过记录的新版，且发布前重新校验来源水位；
  复核后上游有新帧会返回 409 `review_evidence_stale`，需要重跑复核。
- 新摊位在取得覆盖证据前，于常态流量中抢走成熟候选会把该条对照判为不安全，
  整批评审不可发布。结论未通过期间旧版继续服务，已发回执按原编号与版本可查。
- 发布后如需退回，`restore-edition` 产生新代际并恢复旧版；回滚不改动历史回执，
  接续仍可继续。
