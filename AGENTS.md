# StockMate 开发入口

本仓库是用户确认的唯一开发主线。当前本地候选为应用 1.19.2、schema 10，实际版本以 [src/version.py](src/version.py) 的 APP_VERSION 和 [src/models/schema.py](src/models/schema.py) 的 SCHEMA_VERSION 为准。a7086077cd52c93e9577e29267feaa150bfeda31（应用 1.17.1 / schema 7）仅为历史回滚基线，不代表当前版本；后续在此基础上推进。未跟踪文件须单独核对，不自动视为该提交内容。

每次开发、修复、迁移和发布前，必须先阅读并遵循 [StockMate 开发与数据安全边界](docs/StockMate开发与数据安全边界.md)。正文是统一约束，包含 B01–B13、D01–D06、现有差距、验收矩阵和交付模板。

开始前核对本仓库版本与未提交改动，列出涉及条款；完成后报告实际验证与未完成项。不得把现有兼容逻辑或历史债务当作新的豁免。独立迁出此仓库时必须一并迁移正文并修复本入口，不能忽略缺失的规范。
