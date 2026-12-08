# 项目交付要求

- 固定发布流程：Mac 上开发和本地验收，由负责人使用 GitHub Desktop 提交并推送。Ubuntu 看板支持多套兼容入口，**原部署方式继续保留**，旧离线入口保留，Windows+WSL2 离线部署 **V2 为新增入口**；它们更新同一套核电质量看板（同一 `DEPLOY_ROOT`、systemd 服务名、Nginx 站点、端口、Python 环境与业务库结构）：
  - **原入口（同事继续使用）**：在服务器已配置的 Git 检出目录执行 `sudo ./deploy/update-linux.sh`。
  - **旧离线入口（保留）**：`deploy/deploy-nqd-windows.ps1` + `deploy/update-linux-offline.sh`。
  - **离线 V2（推荐新增入口）**：工位 Windows 固定命令 `& "D:\NQD-Deploy\scripts\deploy-nqd.ps1"`（由 `deploy/install-nqd-windows-v2.ps1` 首次安装）。Windows 拉 GitHub main、在 `/home/zns/nqd-deploy` 独立工作区上传探测脚本并以 `nuclear-dashboard` 只读探测正式 venv（JSON）、用 WSL2 独立 Python 3.12 准备 Linux 轮子、构建前端、打包并上传到 `/home/zns/nqd-deploy/inbox`，服务器执行 `deploy/update-linux-offline-v2.sh --check` / `--apply`。不放宽生产 750 权限。Ubuntu 全程无需访问外网。
- 不要把手动 pip、npm、SQL 或复制数据库作为例行发布步骤。不要用 Mac/Windows 的 `data/` 覆盖线上 `data/`。服务器 `app` 不是 Git 仓库：V2 以导出的提交包发布，禁止在正式程序目录 `git init` / `git pull` / `git reset` / `git clean`。
- 每次开发必须保证服务器能从上一版经上述任一入口直接升级。新增后端运行依赖时，在同一提交更新 `dashboard_api/requirements.txt`（不要用根目录采集端整套依赖部署看板）；测试专用依赖与运行依赖区分。新增前端依赖时更新 `package.json` 和锁文件。离线包须按服务器实际 Python（核电看板已确认为 **3.12.3**）准备 Linux 轮子；V2 使用 WSL 独立 3.12 环境，禁止改动、重建或复用 AI 评标的 Python 3.11。
- 修改已有 SQLite 表结构时，在同一提交向 `dashboard_api/migrations.py` 追加可重复识别的版本化迁移，不改写已发布迁移。升级前用 SQLite backup API 备份受影响的库（正确处理 WAL）；迁移不得清空现有业务数据；迁移可重复执行（已登记版本跳过）。**预检查不得执行正式迁移。** **代码恢复**与**数据库恢复**分离：切换失败可回退上一版程序目录；数据库不自动回滚，需按备份手工恢复。
- V2 保持现网稳定路径与端口，不强制把 `app/dashboard_api`、`web/dist`、`venv` 改成软链，不改写线上 systemd/Nginx 文件来适配新入口；依赖无变化时复用正式 venv，有变化时在稳定路径重建。不得影响同一服务器上的 AI 评标系统目录与环境。
- 涉及构建、启动、systemd、Nginx 或环境变量变化时，同步更新原入口脚本/模板、离线入口脚本与部署文档，且不改变线上已有目录与服务路径的组织方式。保留服务器的 `data/`、服务环境文件及口令/同步令牌；不把本机 `.venv`、`node_modules`、真实 PDF、数据库、备份或演示数据纳入发布。凭据不得写入源码或部署包。PowerShell 5.1 脚本保存为 UTF-8 BOM；打包进 Linux 的脚本/配置须为 LF、UTF-8 无 BOM。
- 交付前验证前端构建、后端依赖和测试、旧库升级、重复部署或重复迁移、打包过滤/完整性、检查模式不改正式环境，以及失败提示；不能在 Mac 完整模拟的 Ubuntu 服务步骤、以及 Windows 首次拉仓/WSL 下载 Linux 轮子/SCP/SSH 交互密码步骤，明确列为上线首次核对项。模拟测试不能宣称服务器部署成功。
