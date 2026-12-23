# StockMate 独立实验入口

本仓库仅用于独立实验，开发主线 `main集成` 保持只读。实验分支为 `experiment/stockmate`，固定对照为 `baseline/stockmate-1.19.0`（`79c8ea4`），应用 [1.19.0](src/version.py)、[schema 9](src/models/schema.py)。未跟踪文件须单独核对，不自动视为该提交内容。

每次开发、修复、重构、迁移、测试方案设计和发布前，先按工作区约定只读查阅 `main集成/docs/StockMate开发与数据安全边界.md`。仓内[基线随附正文](docs/StockMate开发与数据安全边界.md)保留原有引用，不在实验中独立修订。再核对[实验 PRD](docs/prd/StockMate代码减半与行为验证实验PRD.md) §2.2 实验边界及 §5 阶段条件。

开始前核对本仓库版本与未提交改动，列出涉及条款；完成后报告实际验证与未完成项。不得把现有兼容逻辑或历史债务当作新的豁免。独立迁出此仓库时必须一并迁移正文并修复本入口，不能忽略缺失的规范。
