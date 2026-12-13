# 发布完整原型并执行版本验收

状态：已确认并发布，[GitHub #77](https://github.com/litianc/w2f-cli/issues/77)。ready-for-agent；按未关闭前置决定开工顺序。

## Parent

[v0.4.0 云端服务原型实施规格](https://github.com/litianc/w2f-cli/issues/48)

## What to build

按已定门槛发布受测版本，演示安装后的真实 Mac 端云飞书及后台管理，交付能力矩阵与恢复/隔离证据。

覆盖规格用户故事：22、33、47、59、67、68、69、70、72。复用已验收文本链路；本票完成自己的持久模型、产品接口、必要用户入口和外部行为验证，不把“有按钮”或仅健康检查当作交付。

## Acceptance criteria

- [ ] 采用已关闭验收决策的明确场景/门槛；保持父规格及原决策票状态，不用开发票关闭代替整版通过。
- [ ] 各增量自动回归、迁移/恢复与隐私检查通过后自动发布同一受测镜像，API/发送器版本核对、备份和失败恢复可验证。
- [ ] 真实 Mac 安装常驻、后台配置及主要消息类型完成有界实际链路，关联存档、附件、投递回查和接收人可见证据。
- [ ] 故障、换机、备份、性能基线/最终门槛及用户隔离有汇总；Windows 代码/契约与真机证据分别列出，缺条件按决议报告。
- [ ] verify-w2f 扩展各产品操作配方并保持模拟/真实出口区分，复用既有 M1–M4 而不伪造微信发送能力。
- [ ] 测试只清理本轮拥有的资源；main 及服务器其他项目保持独立，真实凭据、群身份和原始聊天只留私有证据。

- [ ] 相关回归通过；新增/修改持久结构有版本及兼容验证，用户隔离、主项目隔离和操作审计在涉及范围内验证。

## Blocked by

- [后台手动建群与创建结果核对](08-manual-chat-create.md)
- [合并转发完整内容与混合资源贯通](15-merged-forward.md)
- [媒体待补处置与防重复补发](16-media-repair.md)
- [云端人员、实名确认与后续消息署名](17-confirmed-names.md)
- [云端群名跟随与绑定名称管理](18-group-names.md)
- [目标变更新建绑定并保留旧记录](19-retarget-new-binding.md)
- [正常换机排空、验证接续与授权交接](21-normal-handover.md)
- [备份恢复后存档核对与飞书防重复](22-backup-reconcile.md)
- [Mac 手动升级、兼容回退与保留数据卸载](23-mac-upgrade-uninstall.md)
- [Windows 采集客户端适配与固定版本交付](24-windows-client.md)
- [按已定方式交付常驻故障提醒与处置入口](25-fault-notifications.md)
- [尽力类型处理与明确占位](26-best-effort-placeholders.md)
- [确定 v0.4.0 原型的验收场景与交付门槛](https://github.com/litianc/w2f-cli/issues/43)
