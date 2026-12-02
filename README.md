# 评价证据完整性审查

供独立的消费履约、评价调查及评分复核人员使用的本地工具。使用合成商家、消费者代号及文本。评分受履约凭据、按条裁决与申诉决定约束，相似文本和星级只是调查线索。系统没有线上平台接入、发帖或账号创建功能。

## 使用与验收

运行环境为 Python 3.11.2，使用标准库和 SQLite。

```sh
python3 -m reviewguard --help
python3 -B -m unittest discover -s tests -v
python3 -m compileall -q reviewguard
python3 -B -m reviewguard.demo
python3 -B -m reviewguard.correction_demo
```

演练为三个已核验消费主体接收评价。相似度达到复核要求时评分保持原值，审查员依据单条独立核验排除一项。经独立申诉复核后恢复，并以历史游标核实先后发布的两种评分。

`correction_demo` 演练来源组织对旧证据**适用范围**的更正：两项采用相近否定证据的已办排除，一项只剩被否认证据而重核恢复计分，另一项另有独立凭据而继续承认排除。更正受理后该商家暂停发布，重核收口且旧发布件保持历史后才出具新版本。

## 实际办理

`init` 创建新的私有工作目录和 SQLite 库。参数 `--input` 读取 UTF-8 JSON。除离线核验、初始化及来源密钥工具外，通过 `--actor` 指定经办。数据库目录仅交给受信本地运行者，角色和范围用作业务授权。只读命令可用 `--output` 写入尚不存在的文件。

- 管理员通过 `add-shop`、`add-member` 和 `install-policy` 登记商家、角色和实名组织关系。审查及评分口径保留版次。
- 独立经办使用 `register-delivery` 登记实际履约，`receive-review` 或 `receive-batch` 接收评价。评价可有独立消费凭据。相同凭据只能绑定自己商家、服务和主体的一条评价。
- 受控来源可通过 `make-source-key` 生成私有共享密钥，安全地复制到相应本地端，管理员凭承诺登记来源。来源使用 `seal-source` 计算 HMAC，接收人用 `receive-source` 校验凭据代、消息序号和归属。旧凭据保存在私有目录以核查历史。
- 调查人员通过 `review-queue` 和 `open-case` 办理线索并冻结当前依据。来源核实通过 `submit-evidence` 登记。裁决人用 `rule-case` 对每条决定，排除需要准确引用独立、有效的核验证据。相关证据变化后可用 `refresh-case` 更新。开放案件中的证据由原提交者用 `withdraw-evidence` 撤回。
- 消费事实更正用 `correct-delivery`，排除决定可走 `submit-appeal` 和 `decide-appeal`。事实更正没有撤销独立裁决的权限。申诉恢复采用当前可核验的消费事实。
- **来源范围更正**：来源组织发现早先的否定结论只对部分订单成立时，用 `correct-evidence` 对自己已提交的具体证据提交更正（含 `scope-revoked` 整体撤回或 `scope-restricted` 收窄到仍成立的订单）。更正可指向已结案案件，系统按裁决引用关系识别曾依赖该证据、且当前仍生效的已办排除。受理中的更正经 `corrections`、`correction` 查询。
- 独立复核者用 `open-review-case` 对受影响范围逐案立案（受理中的申诉仍走申诉渠道，更正不替代申诉），用 `rule-review-case` 重办：另有仍有效、独立的否定证据可 `uphold` 继续承认排除；只剩被否认证据的 `reopen` 恢复计分并写入新权重版本。重核案件经 `review-cases`、`review-case` 查询。更正未收口期间该商家 `publish-score` 暂停，`score` 以 `paused` 和 `correction_holds` 标明；已发布旧件始终保留为历史。
- `score` 显示目前的实际贡献。审计员通过 `publish-score` 核对预期游标和前次摘要后出件。已发版本保留当时权重与范围，`verify-score` 需要从独立渠道取得的预期摘要。
- `shadow-policy` 查询候选规则对当前资料的影响，不入账。已安装的新规则要改变现有贡献时，先 `preview-reweight`，经调查人提出申请、审计员确认后方可落实。
- 用 `issue-notice` 形成对商家的评分变动解释，并用 `ack-notice` 确认实际收到。`case-packet`、`verify-source`、`inspect-evidence` 和 `verify-shop` 核查不同来源的实际证据。通知不包含评价或凭据正文。

审查台访问真实输入时需遵循使用方的权限与留存规则。对由独立经办提供的事实做真实性绑定和一致性核验，来件所述消费、来源判断和申诉理由须由该经办实际核实。
