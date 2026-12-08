# 项目交付要求

- 固定发布流程：Mac 上开发和本地验收，由负责人使用 GitHub Desktop 提交并推送。Ubuntu 看板支持两套兼容入口，**原部署方式继续保留**，Windows 离线部署为**新增入口**，两者更新同一套核电质量看板（同一 `DEPLOY_ROOT`、systemd、Nginx、Python 环境与业务库结构）：
  - **原入口（同事继续使用）**：在服务器已配置的 Git 检出目录执行 `sudo ./deploy/update-linux.sh`。
  - **新增入口（Windows 远程离线）**：工位 Windows 运行 `deploy/deploy-nqd-windows.ps1` 生成并上传版本化离线包，再由 `deploy/update-linux-offline.sh` 在 Ubuntu 上离线检查、备份、迁移、发布、重启与验收。Ubuntu 全程无需访问外网。
- 不要把手动 pip、npm、SQL 或复制数据库作为例行发布步骤。不要用 Mac/Windows 的 `data/` 覆盖线上 `data/`。
- 每次开发必须保证服务器能从上一版经上述任一入口直接升级。新增后端运行依赖时，在同一提交更新 `dashboard_api/requirements.txt`；测试专用依赖与运行依赖区分。新增前端依赖时更新 `package.json` 和锁文件。离线包须按服务器实际 Python（核电看板已确认为 **3.12.3**）准备 Linux 轮子，不套用其他系统的 Python 版本。
- 修改已有 SQLite 表结构时，在同一提交向 `dashboard_api/migrations.py` 追加可重复识别的版本化迁移，不改写已发布迁移。升级前备份受影响的库，迁移不得清空现有业务数据；迁移可重复执行（已登记版本跳过）。**代码恢复**与**数据库恢复**分离：切换失败可回退上一版程序目录；数据库不自动回滚，需按备份手工恢复。
- 涉及构建、启动、systemd、Nginx 或环境变量变化时，同步更新原入口脚本/模板、离线入口脚本与部署文档，且不改变线上已有目录与服务路径的组织方式。保留服务器的 `data/`、服务环境文件及口令/同步令牌；不把本机 `.venv`、`node_modules`、真实 PDF、数据库、备份或演示数据纳入发布。凭据不得写入源码或部署包。
- 交付前验证前端构建、后端依赖和测试、旧库升级、重复部署或重复迁移，以及失败提示；不能在 Mac 模拟的 Ubuntu 服务步骤、以及 Windows 首次拉仓/下载 Linux 轮子/SCP/SSH 步骤，明确列为上线首次核对项。
