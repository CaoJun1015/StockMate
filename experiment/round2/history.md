# H15–H22 分项复核

[首轮台账](../history.md)保持原样。以下按故障触发条件拆分，沿用 [PRD](../../docs/prd/StockMate代码减半与行为验证实验PRD.md) 的 B、D 编号。提交号唯一定位所测版本，未外推到两个提交间的每次发布。

[47 行原始观测](evidence.jsonl)每行依次为项目、输入、旧观测、修复后观测、运行版本观测。空列表示未调用该版本，H19.id 旧值是实际返回的 None。金额单位为分，H19 按当时的旧金额单位。复跑用 `.venv311/Scripts/python.exe -B experiment/run.py evidence --ref 11cdf50`，新版换成固定候选提交。失败时保留输出目录及已完成的行。

**证据强度**　[函数回放器](../evidence.py)在受保护的现代检出中只读取历史提交的指定 Python 源码，抽取原函数或原收款循环。共用现代依赖，模型和替身见下表。只接受精确的旧结果与新结果，无法导入、非预期 SQL 异常或无关失败都会阻断。现版已移除的行为只作历史记录。

**另有 6 项 A 级复现**　[逐版本回放器](../replay.py)在独立目录加载每个提交自己的服务、迁移和查询实现，见[逐版本记录](native.jsonl)，按完整提交、编号、输入、实际结果排列。运行 `.venv311/Scripts/python.exe -B experiment/replay.py`。六项合计 13 组输入，在修复前、修复后、原始基线及两版候选检查。H18 修复提交就是原始基线，两行输入各只执行一次。共 63 行，另有 H20.finance 六行单版本检查。首轮编号与历史计数保持原样。

|A 级子项|独立检出的额外证据|
|---|---|
|H15.balance|在可空无默认值的合成旧表上实际创建客户及采购，断言批次关联的新供应商和新客户余额均为整数 0|
|H16.margin|真实创建两批不同成本的货，跨批出库后按日期搜索、写入和重读 Excel，三组成本差与下表一致|
|H17.late|各版本迁移生成独立空库，分别模拟程序旁与环境目录晚到。只替换路径、冻结标志、诊断和取消交互，复核主文件字节|
|H18.serial|分别经该版入库服务构造同码记录，先查歧义再逐机型核对批次|
|H22.backup|实际创建缺失余额的旧供应商、入库及付款，备份创建时注入两种 OSError。新版本保留异常来源且不声称已有安全备份，两侧完整导出不变|
|H22.stale|一条报价 2 分收款 1 分，在一次性库制造单个报价缓存差异。实际试算后或生成备份后新增另一客户。旧版本仍提交，新版本两处都拒绝且导出保持插入客户后的状态|

|编号及边界|版本及入口|触发、判定与限制|
|---|---|---|
|H15.money B01 B09|d790a74 → 09473d0，migrations._validate_v2_money|六个 REAL 字段分列均空，0、1、125、123456 分。旧版拒绝，修复后两次执行都精确回填。另拒绝与非空分值冲突或多 0.001 元的付款，外层事务回滚。函数对照|
|H15.balance B04 D02|0177a7e → 75bb69b，repositories.insert_customer / insert_supplier|旧表无列默认值，两个名字分别建档。旧版均为 NULL，修复后均为 0。启动现场核对另见 MigrationReconcileRestoreTests。函数对照|
|H16.snapshot B10|a708607 → b5f054d，queries.export_backup_data|WAL 中两表初始各 0、1、5 行，读第二表前同时新增各一行。旧最小结果 [0,1]，新 [0,0]，写端均为 1。使用缩小表集合。函数对照|
|H16.margin B01 D06|同上，excel_export.export_quotes_to_excel|销售 600，首件成本 100，第二件多 1、50、301。旧表 M2/M3 均为 400，新表按真实合计成本给出 399、350、99。直接读生成的 xlsx，查询链另见 QuoteAndBackupTests。函数对照|
|H16.refresh D06|同上，RecordTab.on_export_records_excel|模拟每页 1 条，筛选未变，已有 2 或 7 条后新增 1 条。旧版复用全部旧缓存，新版重新查询包含新增行。替换线程调度与查询源。不能归因为旧版仅导出当前页。函数对照|
|H17.cost B03 B09 D03|8db27fb → 20076d6，migrations._migrate_v4_to_v5|快照单位成本 1 或 125，现价高 1。旧分配、出库、回库均取现价，新取快照。出库或退货总成本偏 1 时旧接受，新拒绝且回滚。预建缩小表，跳过建表助手。完整旧库见 Schema4TrialTests。函数对照|
|H17.late B11|20076d6 → 342e2c5，startup_source.select_source|已确认空标准库，程序旁或历史环境目录后来出现合成文件。旧版直接继续，新版列出来源，取消后返回 False，两文件逐字节不变。模拟 frozen 与选择框。函数对照|
|H18.serial D05|ab72056 → 79c8ea4，queries.get_sn_lifecycle|2 或 3 个机型用同一码入库。旧查询返回“未知/异常”并混列事件。基线与候选先提示选机型，无事件，选定后仅返回该批。旧函数配现代服务建样，修复端为基线实际调用，见 Workflow.test_same_serial_different_models|
|H19.id D05|54c1f40 → d698a3d，database.add_quote|已有最大 ID 1、2、17，旧返回 None，新返回实际新 ID。只证明报价入口|
|H19.paid D01 D02|d698a3d → 8abbab8，database.add_payment|一次收足 1、2、17，旧状态已收款但标记否，新标记是|
|H19.delete B03 B06|同上，database.delete_quote|旧已出库报价删除后库存仍为 0，新回补 1、2、17。仅记录旧硬删除语义，当前不可绕过软删除和原始证据保护|
|H19.bulk B05 D02|同上，main 批收循环及 database.add_payment / _add_payment_raw|两笔各 1、2、17，第二笔触发器拒绝。关闭遗留连接后旧仍提交第一笔，新收款数与累计金额都为 0。重放原循环及其事务块，消息框替身|
|H19.partial D01|8abbab8 → 3bbd372，database._update_quote_payment_status|已报价无 SN，收到一半时旧回待确认，新保留已报价。H19 五项均为历史函数对照，现版服务不可据此恢复旧状态机|
|H20.dll B12 B13|2a61a50 → ca4e3e7、a560d56 → 31e39bc，build.spec|静态可见 PATH 限定 Qt BinariesPath、Python 和 Windows。当前保留该限制。两条分支同类措施，不重复计数。未启动打包程序或验证加载路径|
|H20.filters B12|dab36fb → 91ef664、59b17c3 → a29cd88，scripts/validate_packaged_startup.py|检查可执行路径对应 PID 差集表达式，用替身验证历史目录清理排除已有目录及外部目录。差集不能证明新增目录归属。8db27fb 后已换方案，现版 require_isolation。无真实进程或目录清理，不计运行验收|
|H20.finance B08 D02|31e39bc，finance_queries.list_operating_entries 和 simple_finance_repository|该支线引入 business_cash_only、exclude_opening、自动期初及 --smoke-test。实测已启用账户 12345 分，付款 1 或 500 分后两次重初始化，现金、预付与单笔业务流水不变，对账通过。8062848 合并结果未保留该仓储，当前也无两个筛选参数与旧命令。仅历史兼容样本，未确认独立缺陷|
|H21.style F14|a59b9a6 → 9852110，main.APP_STYLE|旧有 QPushButton.blue 等选择器，后改用 #primaryBtn 和 setObjectName 等配对。当前样式见 ui/style.py。静态线索，未证明具体视觉故障|
|H21.tax F15|28ab18d → b6fd36f，ui/quote_panel.py|b6fd36f 已有可编辑税率与独立布局行，该文件到 b4f78eb 无变化。现版带 APP_STYLE 的 Qt 离屏宽 640、960、1280，可填 6.5%，四控件在面板内且互不相交。没有旧遮挡反例，DPI 与实机待核|
|H22.backup B04 B10|75bb69b → da08ec4，HistoricalRepairService.apply_missing_supplier_balances|模拟磁盘满及拒绝访问，旧抛 OSError，新抛 DatabaseRestoreError 含原因且无已验证备份。历史函数对照，现版已改委托，另核 MigrationReconcileRestoreTests 的失败与哈希检查|
|H22.stale B04 B07 B10|9b5241e → 15db413，HistoricalRepairService.apply|旧代码逐项查缓存，新版比较备份和事务快照摘要。除上述独立检出外，还在 SelfRepairTests 的多处异常样本中实测，预览后或备份后新增客户，现版均拒绝，完整导出只含预期新建操作|

后续仍需检查旧 CRUD 其他入口、H20 分发隔离环境、H21 多 DPI 和其他旧库差异。保留跨页静态数据、完整 schema 4、修复失败、提交后复核等原有 231 项测试。G2 分母仍未确定。
