# LedgerFlow

从零重新设计的 Telegram Business 智能记账与客户账本系统（基于 **aiogram 3** + 独立不可变流水日志数据库）。

## 核心特性

* **全新 aiogram 3 异步引擎**：完全独立于旧版技术栈，原生支持 Telegram Business 私聊记账与富文本 HTML 卡片。
* **更顺手的私聊记账体验**：
  * `+100` / `+100.5 货款`：入账（支持附带备注）
  * `-50` / `-50.5 结账`：出账（支持附带备注）
  * `撤销` / `撤` / `-undo`：一键冲正撤销该客户最近一笔有效入账/出账
  * `/` / `账单` / `查账`：发送 HTML 排版对账单（含别名、标签、余额、累计收支与最近 8 条流水）
  * `//` / `清账` / `结清`：余额清零
* **全面升级的财务总控台（`/start`）**：
  * **财务总览与周期报表**：今日 / 本周 / 本月 / 全部汇总、资金净敞口、Top 5 存款与欠款排行
  * **客户 CRM**：自定义别名（不怕客户改名）、多标签分组、按标签筛选与定向通知、后台直接补录调账、一键撤销/结清、静默定位聊天
  * **可靠性保障**：0.1 USDT 整数运算无浮点误差、SQLite WAL + FULL 同步、回执自动退避重试与连接故障自动切换、后台一键热备份与账本健康体检

## 无损数据迁移

支持从旧版 **V4 `jzbot.db`** 只读迁移到全新的 `ledgerflow.db`，严格校验旧交易类型与回执状态白名单，并自动逐客户独立重放流水核对余额、累计收支与流水笔数：

```bash
python tools/migrate.py /path/to/old_v4.db /path/to/ledgerflow.db
```

## 环境配置与运维

关键环境变量（也可写入权限为 `0600` 的 `LEDGERFLOW_CONFIG` JSON 文件）：

* `LEDGERFLOW_TOKEN`（必填）：Telegram Bot Token
* `LEDGERFLOW_ADMIN_IDS`（强烈建议设置）：逗号分隔的系统管理员 Telegram UID；**留空时默认拒绝**热备份与全局体检等系统维护操作
* `LEDGERFLOW_DB_PATH`：SQLite 数据库路径（默认 `ledgerflow.db`，支持 `ledgerflow-1.0 -> 1.1` 自动无损升级）
* `LEDGERFLOW_BACKUP_DIR` / `LEDGERFLOW_BACKUP_MIRROR_DIR`：本地热备份目录与可选异地/挂载盘镜像目录
* `LEDGERFLOW_AUTO_BACKUP_HOURS` / `LEDGERFLOW_BACKUP_KEEP`：自动定时热备份周期（默认 `24` 小时，`0` 关闭）与保留份数（默认 `10`）

### 备份校验与恢复

热备份自动先写临时文件并校验 `quick_check`、外键与 schema 版本，通过后再原子落盘。手动校验任意备份文件：

```bash
python -c "from pathlib import Path; from ledgerflow.consistency import verify_sqlite_backup; print(verify_sqlite_backup(Path('backups/jzbot-hot-xxx.db')))"
```

恢复时先停止服务、备份当前 `.db`/`.db-wal`/`.db-shm`，将校验通过的备份覆盖主库并确保 `chmod 600`，再启动服务。

## 运行与测试

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -v
python -m ledgerflow
```
