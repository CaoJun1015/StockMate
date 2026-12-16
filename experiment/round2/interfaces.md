# 外部接口核对 · 11cdf50

冻结 [Python 定义与引用](interfaces.csv) 和 [v1.06 文档对照](legacy.csv)。[扫描程序](../interfaces.py)仅读 Git 提交，覆盖 src 及根 run.py 的公开定义。887 条含 638 个函数或方法、88 个类、116 个类字段、45 个模块绑定。保留构造器、装饰器、签名、注解及声明值。比原始 79c8ea4 多首轮引入的 ui/party_tables.py 两个函数 build_party_tables 和 fill_contacts。禁止把它们当作本轮新增量。

每项以路径和限定名定位。imports 三列列出项目、测试、脚本的显式 from 导入位置。后面三列各取至多三个同名读取、信号参数或字符串位置供人工筛查，不推断接收者类型。doc_line 指向 docs/API接口文档.md。检查器严格比较前四列及旧文档映射，不锁死行号。未覆盖隐式重导出、继承生成接口、任意动态反射、第三方脚本和现场实际使用，零引用不能证明可删。

旧文档的 63 项中 28 项仍有同路径同名定义，7 项只在其他路径或类中发现同名，28 项未发现同名定义。名称相同仍要逐项核签名和语义。旧 database.py 不能恢复成绕过服务的直写接口。

|编号|外部入口与依据|必须保留的观察及当前证据|
|---|---|---|
|E01|run.py launch、src/main.py main|默认桌面启动、异常提示、--create-trial 的来源选择及取消。F11/F13，Schema4TrialTests|
|E02|run.py --export-diagnostics 文件路径，src/diagnostics.py|退出码 0/1/2，ZIP 清单、日志和隐私处理，目标占用时保护原文件。DiagnosticsTests，未执行发布版|
|E03|models/connection.py、services/data_safety.py、ui/startup_source.py|源码 DIAOHUO_DATA_DIR，冻结版 LOCALAPPDATA/StockMate，程序旁 data 与历史环境路径只作显式来源选择。目标 diaohuo.db、backup、来源确认及空库回执。H17，F13|
|E04|models/schema.py、migrations.py、connection.py、services/database_service.py|SQLite schema 9、历史版本检查、只读模式、备份校验、整库替换与失败恢复。H15/H17/H22，F11/F12|
|E05|utils/json_export.py、queries.BACKUP_TABLES|JSON 的 version、schema_version、export_time、money_unit=cents、data，26 表及顺序见 CSV。单读事务，导入前检查，不改历史映射。H16，F12|
|E06|ui/record_tab.py、utils/excel_export.py、quote_profit.py|筛选、排序、全页、金额单位、实际及估算毛利、工作簿列与原子保存。H16，F10|
|E07|utils/word_parser.py、image_gen.py、price_diff.py、quote_assist.py|Word 导入预览、图片、价格历史和建议价。F15，旧文档同名项保留，真实字体和外部样本未验|
|E08|utils/shipment_flow.py、follow_up.py、monthly_report.py、remote_diagnose.py|SN 输入、凭据、提醒、月报、诊断文本与选项入口。F09/F10，历史脚本直接导入待核|
|E09|services 下公开类与方法，models/queries.py 及 finance_queries.py|主体 ID、整数分、业务日期、请求重放、返回类型与拒绝路径。F01–F12。仅评估下表四个读取函数|
|E10|src/ui、src/main.py、QSettings、Qt 信号连接|快捷键、焦点、排序选中行、对话框确认与取消、布局及用户偏好。F14、browse、H21，不代表实机全 DPI|
|E11|build.spec、StockMate.iss、scripts 下构建、安装、会话锁与试用验证脚本|版本和路径、锁、启动、升级卸载、诊断。H20 仅静态及替身。未打包、未运行安装或清理|
|E12|旧文档与仓外调用待查|保留 validate_json_file、preview_parse、save_snapshot、diff_snapshots、suggest_price。另保留 get_historical_quote_cache、export_quotes、get_customer_stats、get_receivables、get_payables、get_payment_flow、get_audit_events、list_financial_audit_events、get_financial_audit_detail、find_sn_batch_matches。仓内未找到直接使用不能作为删除依据|

## 进入候选的四个读取函数

|函数|直接导入与间接使用|约束|
|---|---|---|
|list_customers|customer_tab、dialogs、finance_dialogs、finance_tab、quote_panel|可省略 keyword，跨字段搜索，保留 default_tax_rate|
|list_suppliers|supplier_tab、finance_dialogs、finance_tab|供应商独立 ID 空间，无税率列|
|get_customer|customer_tab、payment_flow、queries 内部调用|保留 customer_id 关键字及缺失返回 None|
|get_supplier|supplier_tab、payment_flow|保留 supplier_id 关键字及缺失返回 None|

finance_tab、payment_flow 按主体切换函数对象。调用方不改，SQL 保留只读连接、字段顺序、软删除条件、名称排序与参数绑定。禁止接受外部表名。准入检查见 [parties](../parties.py) 和 [browse](../browse.py)，前者覆盖同名、空值、大小写、拼音、标点、错误绑定及缺失匹配函数，核对字段顺序、异常关连接和文件不变。文本匹配沿用现存 rank，不能独立证明其算法。后者检查实际服务、表格与提醒。
