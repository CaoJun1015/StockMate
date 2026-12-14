# 冻结行为清单 · 79c8ea4

清单与 entries.csv 的入口清单、passed.txt 的完整测试 ID 共同使用。入口包含模块函数与类方法，也包含内部辅助方法。下列类名可定位对应回归，覆盖状态以实际执行记录为准，不能从出现同名函数推断行为已测。

| 编号 | 约束 | 动作与拒绝路径 | 比对事实 | 基线回归类或缺口 |
|---|---|---|---|---|
| F01 | B01 B02 B08 | 期初、收支、转账、调整、启用日前写入 | 分、日期、科目、原始与反向凭证 | LedgerIdempotencyTests、Funds，期初异常需扩展 |
| F02 | B06 B07 D05 | 同名、改名、删除、有引用时拒绝 | ID、历史归属、软删除与审计 | ReceiptTests、DialogTests，软删除需扩展 |
| F03 | D01 B03 | 创建、编辑、取消、非法跳转、取消后出库 | 库存不预留、状态、日志、失败快照 | Workflow，非法跳转需扩展 |
| F04 | B03 D05 | 赊购或现购、跨批次出库、超库存、跨机型、重复 SN | 快照、批次分配、原价和原成本、流水 | ShipmentRegressionTests、ShipmentSnValidationTests |
| F05 | B04 B05 D02 | 收付款、预收、余额、冲销更正、过期预览、负余额确认 | 按主体及来源分配、净往来与账本、审计 | DailyPayments、Balances、Funds |
| F06 | B05 D02 | 同键重放、异参冲突、无键新单、并发 | 结果或冲突类型、请求绑定、单次提交 | RequestReplayTests、LedgerIdempotencyTests |
| F07 | B03 B05 D03 | 先抵债、退货回库或留存、现金上限、部分及全退 | 原销售、原批次、成本、退款来源与已收 | SaleReturnRegressionTests、RefundSourceTests |
| F08 | B03 B05 D04 | 按原批次采购退货、来源不足、无供应商、超库存 | 应付、库存、现金、退款关联 | PurchaseReturnRegressionTests、RefundSourceTests |
| F09 | B03 D05 | 扫码、制单、回库再售、仅退款、历史短码 | 原分配、警告、归属链、可售数量 | SerialNumbers、Workflow |
| F10 | B04 D06 | 跨月销售与收款、按录入时间查询、跨页汇总与导出 | 销售、成本、毛利、资金分列，日期与主体一致 | DailyPayments、QuoteAndBackupTests、Workflow |
| F11 | B04 B07 | 异常启动、只读、修复预检、取消、过期清单 | 分级准入、拒写、备份、审计、重启 | SelfRepairTests、MigrationReconcileRestoreTests |
| F12 | B09 B10 | 旧库升级、高版本拒写、损坏、非空导入、替换失败 | 业务价值、26 表往返、外键、可验证回滚 | Schema4TrialTests、RuntimeTests、DataCenterTests |
| F13 | B11 B12 B13 | 多库选择、实例冲突、诊断、安装升级卸载 | 来源选择、锁、版本、数据保留 | DiagnosticsTests、RuntimeTests，安装生命周期未执行 |
| F14 | D01 D02 D06 | 搜索、快捷键、连续办理取消、表格偏好、恢复定位 | 当前主体、行、排序和筛选、已提交步骤保留 | Workflow、Interaction |
| F15 | B01 D05 D06 | 价格导入、税费估算、价格历史、报价单输出 | 估算与实际分开，历史成本不随现价变化 | QuoteAndBackupTests，导入、图片与税费需扩展 |

差分固定业务日期、操作顺序与故障点。比较 26 张导出表的完整行、审计及错误类型。仅对随机标识按首次出现建立双射，验证运行时生成的创建时间位于操作窗口内后按步骤比较。业务日期、按本地录入日期分组和跨日行为单独验证，不忽略业务时间。异常、取消、重放要与同进程操作前的原始快照逐项相等。
