# 订阅游标迁移台 · subscription-handoff

值班消息从旧的安全事件筛选器扩到维护事件时，团队需要证明每个分区已交付所有新筛选器关心的历史消息。只知道分区最高偏移不够。分区接管也可能使旧成员仍持有未决投递，必须区分合法的旧确认和需要重派的投递。

Python 3.11+ 标准库，从仓库根目录运行。

```sh
python -B -m subscription_handoff --db handoff.sqlite demo
python -B -m subscription_handoff --db handoff.sqlite audit
python -B -m subscription_handoff --db handoff.sqlite state
python -B -m unittest discover -s tests -t . -v
```

各子系统可在单独空库接收自己的正常、失败 fixture，先执行正常样例。

```sh
python -B -m subscription_handoff --db logs.sqlite history fixtures/history_normal.json
python -B -m subscription_handoff --db owners.sqlite delivery fixtures/delivery_normal.json
python -B -m subscription_handoff --db plans.sqlite migration fixtures/migration_normal.json
```

输入文件为 JSON 数组，每项包含 `id`、`op` 与 `data`。子系统入口只接受其自身操作，`apply PATH` 用于跨域批次。一条业务拒绝保留输入与结构化结果，其余收据可继续。相同收据重复执行获得原决定，修改收据被拒绝并退出 2。业务恢复使用新收据。`audit` 重建所有收据和业务表，发现差异时退出 1。

## 过滤器版本与分区证据

`filter` 用 `subscription`、递增 `version` 和 `any` 定义过滤器。`any` 是析取项列表，每项是字符串头字段的相等条件合取。空列表匹配零项，空合取匹配全部。规范化移除重复和被广义条件覆盖的项。`partition` 初始化一条正整数偏移的日志，`publish` 固定偏移、头、载荷与摘要。`seal` 提供可扫描上界，缺失偏移仍须调查。`gap` 记录区间，`vacant` 是可用的空位证据，`opaque` 表明该区间的头信息不可得。已记录的区间与消息不可相互覆盖。`evict` 核对消息摘要后移除可重派载荷，保留头及摘要供筛选判断。

## 分区转移与确认

`join`、`retire` 管理组成员。`assign` 创建分区的首任成员与活跃过滤器，同一订阅保持统一的活跃版本。`offer` 冻结新投递，既有 in-flight 仍可在接管生效前确认。`take` 提升分区代，未决投递标记重派；`cancel_transfer` 可恢复原派送。`claim` 只能由当前成员消费活跃版本、已封口范围且超出证书基线的匹配项。`ack` 绑定具体尝试、消息摘要、持有人和分区代。退役成员不能继续持有分区义务。

## 检查点与整订阅切换

`open_migration` 固定旧/目标版本和每分区的 `generation`、`sealed`，总前缀上界计数最多 20,000。`checkpoint` 按 1 到固定上界检查源记录、空位证据、事件筛选归属和发送确认。已有合法旧确认且旧新都匹配时，可沿已生效证书继承证据。只有新版本匹配的可重放消息用 `replay_claim`，则仍需要目标版本确认。旧版也匹配的项目由旧版确认完成。不可达的匹配载荷、未知偏移和不透明空洞分别显示为阻塞。

`certify` 要求完整且实时重算一致的检查点，证书固定其摘要。`promote` 重新核对全分区集合、代、封口与覆盖，原子切换所有分区和各自基线。代变化、排空中或者上界变化会拒绝整次切换。`cancel_migration` 可放弃过期计划并让候选未决尝试可重派，已有效确认的证据可供新计划引用。

演示中 west 的首位成员不及确认就转交分区，旧确认被拒绝。接手成员重派并确认后，仍需为偏移 3 提供空位证据和为新增匹配的维护消息提供目标版确认。偏移 4 的载荷虽被回收，头信息证明该消息不在目标范围。两个分区的证书最终一起生效。

## 运行边界

本地合成消息与已认证的收据身份由调用者提供。投递允许失败后重派。程序只维护订阅覆盖和投递尝试，原始收据与 SQLite 由操作人员掌管。透明计算受前缀预算限制，按原始偏移逐项形成证据。
