# v0.4.0 开发票

日期：2026-10-07。状态：用户以 /implement 确认沿用现有拆分并开工。27 张票已发布为 #51–#77，47 条依赖已建立为 GitHub 原生关系；父规格和原决策票的标题、正文及状态保持原样。父规格：[v0.4.0 云端服务原型实施规格](https://github.com/litianc/w2f-cli/issues/48)。

每张票都交付一条可演示/核验的产品路径，包含必要持久模型、API、用户入口和测试；不按数据库/API/UI 横向拆层。M1–M4 和部署已有交付作为复用基础，不重复创建开发票。当前无必须单列的宽泛机械重构；设备/旧绑定历史兼容分别随接入与绑定切片完成，媒体协议扩展随第一条图片链路完成，保持文本旧链路回归。

所有票适用：不迁移/复用 main 运行状态；按用户授权；涉及写操作留审计；真实操作仅用已授权有界测试资源；每票验证本身，不把测试全部推给最后一票。第一张开户接入完成后，应用管理与 Mac 安装可分别推进，之后按真实依赖开展。

1. **[后台开户与一次性设备接入](01-enrollment.md)** — 管理员在后台开户、生成接入码；客户端预检后登记设备，后台看到登记结果，后续上传使用设备专属凭据。

   前置：无，可立即开始。

2. **[云端飞书应用配置与权限检查](02-feishu-apps.md)** — 管理员为试用者登记 App ID / App Secret，检查认证和机器人能力，更新凭据、启停应用并查看关联绑定。

   前置：[后台开户与一次性设备接入](01-enrollment.md)。

3. **[选择已有群并完成后台文本绑定闭环](03-existing-group-binding.md)** — 管理员从设备源群目录和机器人可见飞书群建立绑定，客户端执行一次配置同步，随后新文本经云端进入目标群。

   前置：[云端飞书应用配置与权限检查](02-feishu-apps.md)。

4. **[Mac 固定版本安装、预检与首次接入](04-mac-install.md)** — 试用者从固定版本交付安装命令行客户端，执行读取器/微信/HTTPS 预检并用接入码登记，不依赖源码目录。

   前置：[后台开户与一次性设备接入](01-enrollment.md)。

5. **[Mac 单实例常驻、自启与安全停止](05-mac-resident.md)** — 安装后的一个采集服务调度所选群与上传，登录自启、退出终端继续运行，主动停止跨重启保持停用。

   前置：[选择已有群并完成后台文本绑定闭环](03-existing-group-binding.md)；[Mac 固定版本安装、预检与首次接入](04-mac-install.md)。

6. **[远程采集与投递控制及设备执行确认](06-remote-controls.md)** — 管理员在后台分开暂停/恢复采集与飞书投递，设备实际执行后确认，离线操作明确待生效。

   前置：[Mac 单实例常驻、自启与安全停止](05-mac-resident.md)。

7. **[运行总览、容量状态与脱敏诊断](07-overview-diagnostics.md)** — 管理员和试用者能判断消息停在本地、云端还是飞书，并从后台、状态命令和日志找到故障原因。

   前置：[远程采集与投递控制及设备执行确认](06-remote-controls.md)。

8. **[后台手动建群与创建结果核对](08-manual-chat-create.md)** — 管理员在绑定向导主动创建目标群，成功后继续绑定；创建响应丢失时可核对，避免重复建群。

   前置：[选择已有群并完成后台文本绑定闭环](03-existing-group-binding.md)。

9. **[按用户、群和时间浏览文本存档](09-text-history.md)** — 管理员从后台筛选并分页浏览普通文本历史，打开单条查看来源、云端状态和关联投递回执。

   前置：[选择已有群并完成后台文本绑定闭环](03-existing-group-binding.md)。

10. **[未知投递回执人工核对与受控重试](10-delivery-reconciliation.md)** — 管理员在失败与补发页登记已存在的飞书消息，或确认未发送后重试，解除相应绑定的待核对状态。

   前置：[选择已有群并完成后台文本绑定闭环](03-existing-group-binding.md)。

11. **[图片端云飞书与媒体完整确认](11-image-media-ack.md)** — 一张可取得图片从读取器进入本地队列、可靠上传、云端存档预览并发送飞书；附件未齐时保留待上传。

   前置：[按用户、群和时间浏览文本存档](09-text-history.md)。

12. **[文件与视频采集、存档和飞书接收](12-files-videos.md)** — 文件和视频沿通用媒体路径上传存档，在后台查看/下载并在飞书接收，资源不可用明确保留状态。

   前置：[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

13. **[表情资源端云存档与飞书呈现](13-stickers.md)** — 表情消息的可用静态或动画资源进入云端并在飞书呈现，不可取得时明确占位。

   前置：[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

14. **[链接卡片与引用回复贯通](14-links-replies.md)** — 链接/卡片和引用/回复进入云端历史并在飞书保留可取得的标题、链接、发送者和引用关系。

   前置：[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

15. **[合并转发完整内容与混合资源贯通](15-merged-forward.md)** — 合并转发的可取得记录和混合媒体在云端可浏览并分部分发送飞书，保持记录身份、顺序与恢复能力。

   前置：[文件与视频采集、存档和飞书接收](12-files-videos.md)；[表情资源端云存档与飞书呈现](13-stickers.md)；[链接卡片与引用回复贯通](14-links-replies.md)。

16. **[媒体待补处置与防重复补发](16-media-repair.md)** — 管理员从待办找到缺失/未齐资源，补齐后更新存档并处理尚未完成的投递部分，不重发整条消息。

   前置：[未知投递回执人工核对与受控重试](10-delivery-reconciliation.md)；[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

17. **[云端人员、实名确认与后续消息署名](17-confirmed-names.md)** — 管理员在云端确认和更正微信身份实名，后续飞书消息与历史展示按已定规则关联人员。

   前置：[选择已有群并完成后台文本绑定闭环](03-existing-group-binding.md)。

18. **[云端群名跟随与绑定名称管理](18-group-names.md)** — 管理员维护别名、刷新真实群名或启用群名跟随，客户端观测源群变化后云端按权限更新目标名称。

   前置：[远程采集与投递控制及设备执行确认](06-remote-controls.md)。

19. **[目标变更新建绑定并保留旧记录](19-retarget-new-binding.md)** — 管理员把后续采集切到新应用/目标群时停止旧绑定、处理原积压并建立新绑定，旧记录持续可查。

   前置：[远程采集与投递控制及设备执行确认](06-remote-controls.md)；[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

20. **[强制换机、旧授权失效与源库异常核对](20-forced-handover.md)** — 旧端故障时管理员显式启用新端，旧授权失效、旧积压保留待核对，并显示边界和可能缺口。

   前置：[远程采集与投递控制及设备执行确认](06-remote-controls.md)；[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

21. **[正常换机排空、验证接续与授权交接](21-normal-handover.md)** — 旧端可用时管理员完成停止确认、消息/附件排空及可证明接续，再交给新端；不能证明时明确阻止。

   前置：[强制换机、旧授权失效与源库异常核对](20-forced-handover.md)。

22. **[备份恢复后存档核对与飞书防重复](22-backup-reconcile.md)** — 恢复旧云端备份后，管理员用有限本地副本核对恢复存档并核对飞书回执，再恢复允许的投递。

   前置：[未知投递回执人工核对与受控重试](10-delivery-reconciliation.md)；[强制换机、旧授权失效与源库异常核对](20-forced-handover.md)。

23. **[Mac 手动升级、兼容回退与保留数据卸载](23-mac-upgrade-uninstall.md)** — 试用者用管理命令安全升级或回退，卸载只移除本版程序与服务，保留积压和核对资料。

   前置：[Mac 单实例常驻、自启与安全停止](05-mac-resident.md)；[图片端云飞书与媒体完整确认](11-image-media-ack.md)。

24. **[Windows 采集客户端适配与固定版本交付](24-windows-client.md)** — Windows 使用共同客户端内核和 Windows 读取器/服务适配，完成安装、登记、采集上传、状态及恢复契约验证。

   前置：[Mac 单实例常驻、自启与安全停止](05-mac-resident.md)。

25. **[按已定方式交付常驻故障提醒与处置入口](25-fault-notifications.md)** — 按 Mac 操作决策选定的方式提醒需要人工处理的持续故障，用户能从提醒或后台进入诊断并确认恢复。

   前置：[运行总览、容量状态与脱敏诊断](07-overview-diagnostics.md)；[确定 Mac 采集客户端的安装与常驻管理操作流程](https://github.com/litianc/w2f-cli/issues/47)。

26. **[尽力类型处理与明确占位](26-best-effort-placeholders.md)** — 语音、视频号、小程序及 P2 消息在当前能力范围尽力呈现，可取资源走实际链路，缺失明确占位而不卡住后续采集。

   前置：[文件与视频采集、存档和飞书接收](12-files-videos.md)。

27. **[发布完整原型并执行版本验收](27-release-acceptance.md)** — 按已定门槛发布受测版本，演示安装后的真实 Mac 端云飞书及后台管理，交付能力矩阵与恢复/隔离证据。

   前置：[后台手动建群与创建结果核对](08-manual-chat-create.md)；[合并转发完整内容与混合资源贯通](15-merged-forward.md)；[媒体待补处置与防重复补发](16-media-repair.md)；[云端人员、实名确认与后续消息署名](17-confirmed-names.md)；[云端群名跟随与绑定名称管理](18-group-names.md)；[目标变更新建绑定并保留旧记录](19-retarget-new-binding.md)；[正常换机排空、验证接续与授权交接](21-normal-handover.md)；[备份恢复后存档核对与飞书防重复](22-backup-reconcile.md)；[Mac 手动升级、兼容回退与保留数据卸载](23-mac-upgrade-uninstall.md)；[Windows 采集客户端适配与固定版本交付](24-windows-client.md)；[按已定方式交付常驻故障提醒与处置入口](25-fault-notifications.md)；[尽力类型处理与明确占位](26-best-effort-placeholders.md)；[确定 v0.4.0 原型的验收场景与交付门槛](https://github.com/litianc/w2f-cli/issues/43)。

## 未决与保留范围

- 故障提醒票等待既有 Mac 操作决议，其他已确认客户端/后台切片不因此阻塞。
- 整版发布票等待既有验收决议；Windows 真机条件不足必须如实报告，不能由本轮拆分替代其门槛选择。
- 原产品的成员告知、退出/删除基线具体流程仍待细化；本轮不凭空生成删除工具实现票，也不取消该基线。明确授权、范围和结果记录后再补相关票，版本验收需处理其适用范围。
- 安装包/运行时、最低系统/架构及签名的工程设计在安装交付票落实并记录真实支持边界；未确认的资源阈值不由拆票擅自指定。

## 确认后发布方式

按依赖顺序创建规格子票，使用 GitHub 原生 sub-issue 和 blocked-by 关系；应用 ready-for-agent 标签。依赖记录指向实际 Issue，已有决策票继续复用。不会关闭或改写父规格、需求地图或既有决策票。

## GitHub 对照

- 01 [后台开户与一次性设备接入](https://github.com/litianc/w2f-cli/issues/51)
- 02 [云端飞书应用配置与权限检查](https://github.com/litianc/w2f-cli/issues/52)
- 03 [选择已有群并完成后台文本绑定闭环](https://github.com/litianc/w2f-cli/issues/53)
- 04 [Mac 固定版本安装、预检与首次接入](https://github.com/litianc/w2f-cli/issues/54)
- 05 [Mac 单实例常驻、自启与安全停止](https://github.com/litianc/w2f-cli/issues/55)
- 06 [远程采集与投递控制及设备执行确认](https://github.com/litianc/w2f-cli/issues/56)
- 07 [运行总览、容量状态与脱敏诊断](https://github.com/litianc/w2f-cli/issues/57)
- 08 [后台手动建群与创建结果核对](https://github.com/litianc/w2f-cli/issues/58)
- 09 [按用户、群和时间浏览文本存档](https://github.com/litianc/w2f-cli/issues/59)
- 10 [未知投递回执人工核对与受控重试](https://github.com/litianc/w2f-cli/issues/60)
- 11 [图片端云飞书与媒体完整确认](https://github.com/litianc/w2f-cli/issues/61)
- 12 [文件与视频采集、存档和飞书接收](https://github.com/litianc/w2f-cli/issues/62)
- 13 [表情资源端云存档与飞书呈现](https://github.com/litianc/w2f-cli/issues/63)
- 14 [链接卡片与引用回复贯通](https://github.com/litianc/w2f-cli/issues/64)
- 15 [合并转发完整内容与混合资源贯通](https://github.com/litianc/w2f-cli/issues/65)
- 16 [媒体待补处置与防重复补发](https://github.com/litianc/w2f-cli/issues/66)
- 17 [云端人员、实名确认与后续消息署名](https://github.com/litianc/w2f-cli/issues/67)
- 18 [云端群名跟随与绑定名称管理](https://github.com/litianc/w2f-cli/issues/68)
- 19 [目标变更新建绑定并保留旧记录](https://github.com/litianc/w2f-cli/issues/69)
- 20 [强制换机、旧授权失效与源库异常核对](https://github.com/litianc/w2f-cli/issues/70)
- 21 [正常换机排空、验证接续与授权交接](https://github.com/litianc/w2f-cli/issues/71)
- 22 [备份恢复后存档核对与飞书防重复](https://github.com/litianc/w2f-cli/issues/72)
- 23 [Mac 手动升级、兼容回退与保留数据卸载](https://github.com/litianc/w2f-cli/issues/73)
- 24 [Windows 采集客户端适配与固定版本交付](https://github.com/litianc/w2f-cli/issues/74)
- 25 [按已定方式交付常驻故障提醒与处置入口](https://github.com/litianc/w2f-cli/issues/75)
- 26 [尽力类型处理与明确占位](https://github.com/litianc/w2f-cli/issues/76)
- 27 [发布完整原型并执行版本验收](https://github.com/litianc/w2f-cli/issues/77)

第 1、2 张已完成本地实现与验证；当前可推进第 3 张后台群绑定、第 4 张 Mac 安装。服务器尚未发布这两张票的新功能。#47 的提醒方式与 #43 的整版验收决议仍待完成，未因发布开发票而关闭。
