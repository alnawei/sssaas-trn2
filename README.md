# TRON 多租户能量 SaaS 平台 (`sssaas-trn2`)

基于 **Python 3.12 + Aiogram 3 + SQLAlchemy 2 (Async) + MariaDB/MySQL + Redis** 构建的波场（TRON）多租户能量租赁 SaaS 平台。平台采用「**母机器人统筹 + 租户克隆子机器人热挂载**」架构，支持 C 端余额购能、TRX 微小尾数自动充值、USDT-TRC20 套餐自助开通与续费、特价直转自动派发能量、代理商进货本金与利润提现、以及上游 Netts v2 自动发能与全链路账务审计。

---

## 一、核心特性

### 1. 多租户与商业闭环
- **母 / 子机器人统一引擎**：单进程托管母平台机器人与全部活跃租户子机器人，支持在线热挂载、无损换绑 Bot Token、到期/封禁自动卸载。
- **双模式能量派发**：
  - **C 端余额购能（65K / 131K）**：采用两阶段短事务（先原子扣款落盘 `PROCESSING` → 无 DB 事务占用调用上游 Netts v2 → 原子结算分润或明确失败退款），UI 异常绝不中断发货。
  - **特价直转能量（租户专属 / 超管全局兜底）**：监听确认入账 TRX 自动匹配价位并下发能量，代理本金不足时明确记录 `FAILED_INSUFFICIENT_DEPOSIT` 并双向告警。
- **自助开通与独立续期**：
  - 租户开通克隆（`clone`）、主机器人续费（`renew`）、特价插件增值（`special`）相互解耦；`expire_time` 与 `special_expire_time` 独立管理。
  - 支持卡密激活码（`/activate`）原子单次核销，兼容是否包含特价插件权限。
- **财务汇总与审计闭环**：
  - 每日低峰（04:00）通过单事务锁行 + `ON DUPLICATE KEY UPDATE` 实现 **Exactly-Once** 财务日报汇总（明细保留 10 天、日报保留 365 天，兼容迟到结单的 `MANUAL_REVIEW` 订单）。
  - 完整账变审计表 `balance_audit_logs` 记录手工调账、提现驳回与人工退款的前后余额快照及唯一幂等键；微充、特价与 SaaS 订单全链路落盘 `tx_hash`。

### 2. 安全与稳定性加固
- **链上防伪造与零漏扫**：
  - USDT-TRC20 严格校验 `type == "Transfer"`、合约地址、精度 `6` 与入账方向，彻底阻断 `Approval` 伪造付款。
  - TRX 严格校验 `contractRet == "SUCCESS"`、单合约与 `only_to=true`，全量入账默认启用 `only_confirmed=true`（约 1 分钟确认到账）。
  - 采用 `order_by=block_timestamp,asc` + 固定 `max_timestamp` 快照边界 + 持久化 `fingerprint` 分页断点，支持同毫秒大流量与粉尘交易续页；单笔交易与 `ProcessedTx` 主键在同一原子事务落盘防重放。
- **整应用单实例保护**：
  - 独占物理连接持有 MySQL 命名锁（`sssaas_trn2:app_leader` / `scanner_leader` / `cleanup_leader`）+ 15 秒保活看门狗，失锁后自动触发优雅停机退出，杜绝双实例互踢（Telegram 409）与重复核销。
- **不确定结果宁审勿误退**：
  - Netts v2 严格区分「明确成功 / 明确失败 / 结果未知（超时、503、断连）」并透传官方 64 位 HMAC-SHA256 `X-Idempotency-Key`；所有未知结果与重启滞留 `PROCESSING` 订单统一转 `MANUAL_REVIEW` 人工核对，严禁自动误退款。
- **租户隔离、防越权与凭据加密**：
  - 路由与服务层双重校验 `UserReceiveAddress` 归属防 IDOR；母/子机器人统一拦截封禁/过期租户；特价收款地址启用 `utf8mb4_bin` 大小写敏感唯一索引并防撞平台保留地址。
  - 统一输入校验拦截 `NaN`/`Infinity`/`1e100`/超 6 位小数、HTML 注入、非法客服链接及内网/云元数据 SSRF。
  - 支持 `MultiFernet`（`enc:v1:`）应用层加密存储 `tenants.bot_token` 与 `tron_api_nodes.api_key`，配合独立 `TOKEN_HASH_PEPPERS` 生成 `bot_token_hash` 唯一索引、单租户解密隔离与全局日志敏感信息脱敏。

---

## 二、系统架构与目录结构

```mermaid
flowchart LR
    TG["Telegram Bot API\n(母机器人 + N 个子机器人)"] --> MW["Middlewares\n(Throttling + Auth 鉴权隔离)"]
    MW --> RT["Routers\n(admin / tenant / user)"]
    RT --> SVC["Services & Utils\n(energy_service / order_allocator / validators / crypto / audit)"]
    SVC --> DB[("MariaDB / MySQL\n14 张核心业务与审计表")]
    MW -.-> RD[("Redis\nFSM + 限流, 故障分级降级")]
    SVC --> NETTS["Netts v2 上游能量池\n(三态派发 + X-Idempotency-Key)"]
    TRON["TronGrid / RPC 节点池\n(冷却恢复 + SSRF 防护)"] --> SCAN["tron_scanner.py\n(确认入账 + 断点分页 + 原子核销)"]
    SCAN --> DB
    SCAN --> NETTS
    CRON["APScheduler & 守护协程\n(cleanup / monitor / 价格同步 / 僵尸下线)"] --> DB
```

### 核心目录说明

| 路径 | 职责说明 |
| :--- | :--- |
| [main.py](main.py) | 唯一主入口：安装日志脱敏、校验加密与配置、抢占单实例锁与看门狗、启动母/子机器人轮询、扫块、清理、监控、价格同步与定时任务，以及优雅停机回收 |
| [config.py](config.py) / [.env.example](.env.example) | 绝对路径读取 `.env`、空值回退默认、密码自动 URL 编码、运行参数与加密/锁配置 |
| [models.py](models.py) / [schema.sql](schema.sql) | SQLAlchemy 2 异步 ORM 与 14 张核心表完整建表 SQL |
| [bot_manager.py](bot_manager.py) | 多租户子机器人动态挂载、卸载、在线验证 Token（`finally` 必关会话）与优雅关闭 |
| [tron_scanner.py](tron_scanner.py) | TRON TRX / USDT-TRC20 扫块、节点轮换与冷却恢复、断点分页、单笔原子入账与特价派发 |
| [netts_api.py](netts_api.py) | Netts v2 统一客户端：复用的 `aiohttp.ClientSession`、三态发能、`X-Idempotency-Key`、询价、余额（异常返 `None`）与查单接口 |
| [middlewares/auth.py](middlewares/auth.py) | 母/子平台身份识别、`bot_token_hash` 路由、封禁/过期拦截、按小时节流更新活跃心跳 |
| [middlewares/throttle.py](middlewares/throttle.py) | Redis 防刷限流，Redis 故障时自动降级为有界本地内存限流（Fail-Open 防 OOM） |
| [routers/admin.py](routers/admin.py) | 超级管理员后台：大盘看板（北京时间自然日）、全局定价/地址/节点配置、手工调账、提现审核、人工审核订单、分级广播与风控管理 |
| [routers/tenant.py](routers/tenant.py) | 租户/代理后台：激活码开店、无损换绑 Token、本金充值、续费/特价插件购买、特价参数配置、利润提现 |
| [routers/user.py](routers/user.py) | C 端散客端与克隆购买入口：能量下单、微充余额、收款地址管理、特价展示、已支付克隆单激活 |
| [services/instance_lock.py](services/instance_lock.py) | 独占连接 `MySQLNamedLock` + 保活看门狗、`pinned_mysql_lock` 与可选 `LocalFileLock` |
| [services/energy_service.py](services/energy_service.py) | 余额购能两阶段短事务与 `MANUAL_REVIEW` 人工裁决引擎（严格区分 `BALANCE_*` / `DIRECT_SPECIAL_*`） |
| [services/order_allocator.py](services/order_allocator.py) | 独占连接尾数订单分配器（微充 + SaaS 跨类型排重与挂单配额）、激活码原子核销与提现原子审批 |
| [services/cleanup_task.py](services/cleanup_task.py) | Exactly-Once 财务日报汇总、过期订单两阶段清理（`EXPIRED` 留存 10 天）、超时 `PROCESSING` 转 `MANUAL_REVIEW`、`ProcessedTx` 清理 |
| [services/monitor_task.py](services/monitor_task.py) | Netts 上游与租户低余额巡航监控（区分未知状态与真实低余额） |
| [services/runtime_tasks.py](services/runtime_tasks.py) | 后台异步发货任务登记表，保障停机时等待在途任务优雅结束 |
| [cron_jobs.py](cron_jobs.py) / [tasks.py](tasks.py) / [db_cleanup.py](db_cleanup.py) | APScheduler 定时任务（03:00 过期/封禁下线、03:30 废弃卡密清理、04:00 财务日报汇总）、Netts 自动询价同步与独立清理入口 |
| [utils/validators.py](utils/validators.py) | 金额解析（`parse_money`）、HTML 转义、安全摘要、客服链接校验、Bot Token 校验与 SSRF RPC URL 防护 |
| [utils/address_guard.py](utils/address_guard.py) | 租户特价地址与平台保留地址（主收款/全局特价）双向唯一性校验 |
| [utils/crypto.py](utils/crypto.py) / [scripts/rotate_secrets.py](scripts/rotate_secrets.py) | `MultiFernet` 加解密、独立 HMAC-SHA256 `bot_token_hash`、日志脱敏 Filter 与离线回刷/轮换脚本 |
| [utils/audit.py](utils/audit.py) / [utils/time_utils.py](utils/time_utils.py) | 账变审计记录写入与 UTC / `Asia/Shanghai` 时间工具 |
| [migrations/](migrations/) | `M-01` 至 `M-06` 生产迁移套件（每项均含 `precheck.sql`、`up*.sql`、`down.sql`、`README.md`） |
| [tests/](tests/) | 五维自动化测试套件（98 项用例，详见 [tests/README.md](tests/README.md)） |
| [security_audit_overall_repair_acceptance_report.md](security_audit_overall_repair_acceptance_report.md) | 全量 46 项安全审计修复台账、迁移演练实录、测试门禁结果与生产发布/回滚手册 |

---

## 三、环境要求与全新部署

### 1. 基础环境
- **Python**：`3.12+`
- **数据库**：`MariaDB 10.11+` 或 `MySQL 8.0+`（字符集 `utf8mb4`，InnoDB 引擎）
- **缓存**：`Redis 7.0+`（建议绑定内网并开启密码认证）

### 2. 安装依赖

生产环境请务必使用锁定版本文件 [requirements.lock](requirements.lock) 安装：

```bash
git clone https://github.com/alnawei/sssaas-trn2.git
cd sssaas-trn2

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.lock
```

### 3. 初始化数据库（全新安装）

创建一个专用非 `root` 最小权限数据库账号，并导入 [schema.sql](schema.sql)：

```bash
# 示例（MariaDB / MySQL）
mariadb -u root -p -e "
CREATE DATABASE nlbot CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'nlbot_app'@'127.0.0.1' IDENTIFIED BY '请替换为高强度随机密码';
GRANT SELECT, INSERT, UPDATE, DELETE ON nlbot.* TO 'nlbot_app'@'127.0.0.1';
FLUSH PRIVILEGES;
"

mariadb -h 127.0.0.1 -u root -p nlbot < schema.sql
```

### 4. 配置环境变量

复制模板并设置严格文件权限（切勿将 `.env` 提交至 Git）：

```bash
cp .env.example .env
chmod 0600 .env
```

核心环境变量说明（完整注释见 [.env.example](.env.example)）：

| 变量名 | 是否必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `DB_HOST` / `DB_PORT` | 必填 / 可选 | `127.0.0.1` / `3306` | 数据库主机与端口 |
| `DB_USER` / `DB_PASSWORD` / `DB_NAME` | 必填 | `nlbot` | 数据库账号、密码（自动 URL 编码特殊字符）与库名 |
| `REDIS_URL` | 可选 | `redis://127.0.0.1:6379/0` | Redis 地址（生产建议配置密码，留空回退默认） |
| `SUPER_ADMIN_ID` | 必填 | — | 超级管理员 Telegram 数字 ID |
| `MASTER_BOT_TOKEN` | 必填 | — | 母平台主机器人 BotFather Token |
| `SAAS_BOT_URL` | 必填 | — | 母平台机器人跳转链接（如 `https://t.me/YourBot`） |
| `SERVER_IP` | 必填 | — | 已加入 Netts 白名单的服务器公网 IP |
| `NETTS_API_KEY` | 必填 | — | Netts v2 API Key |
| `NETTS_ORDER_URL_1H` / `5M` / `PRICING` / `USERINFO` / `ORDER_CHECK` | 可选 | Netts v2 官方默认地址 | 上游 Netts v2 各端点 URL |
| `SCAN_INTERVAL` | 可选 | `5` | 链上扫块轮询间隔（秒） |
| `MONITOR_INTERVAL_SECONDS` | 可选 | `1800` | 财务低余额巡航监控周期（秒，最小 30） |
| `APP_LOCK_FILE` | 可选 | 空（不启用） | 可选本机 `flock` 文件锁路径（配合 MySQL 选主锁使用） |
| `DATA_ENCRYPTION_KEYS` | 加密时必填 | 空 | 逗号分隔 Fernet 密钥列表（首位加密、全部解密轮换）；须离线双份备份并与 DB 分离 |
| `TOKEN_HASH_PEPPERS` | 加密时必填 | 空 | 独立于 Fernet 的 HMAC-SHA256 Pepper 列表（逗号分隔），用于 `bot_token_hash` |
| `REQUIRE_ENCRYPTED_SECRETS` | 可选 | `false` | 仅在完成 `M-06` 全量回刷且校验通过后设为 `true` |

### 5. 启动与 `systemd` 守护建议

直接启动（单进程运行全部模块，**切勿重复启动第二实例或另起独立 `tron_scanner.py`**）：

```bash
python main.py
```

生产环境推荐使用非 root 用户通过 `systemd` 托管，并将 `TimeoutStopSec` 设为 **≥ 35 秒**（留足时间让在途 15 秒 Netts 发货协程优雅落盘后再释放单实例锁）：

```ini
[Unit]
Description=TRON Multi-Tenant Energy SaaS Bot
After=network-online.target mariadb.service redis-server.service

[Service]
Type=simple
User=nlbot
Group=nlbot
WorkingDirectory=/srv/sssaas-trn2
EnvironmentFile=/srv/sssaas-trn2/.env
# 若启用 M-06 加密，可将密钥存放于独立只读文件（chmod 0400）
# EnvironmentFile=/etc/nlbot/crypto_keys.env
ExecStart=/srv/sssaas-trn2/.venv/bin/python /srv/sssaas-trn2/main.py
Restart=on-failure
RestartSec=5
TimeoutStopSec=35

[Install]
WantedBy=multi-user.target
```

---

## 四、存量生产升级、数据库迁移与密钥轮换

若从旧版本升级，**务必先完成数据库逻辑备份**，再按顺序执行 [migrations/](migrations/) 下的迁移脚本（详细检查与回滚细则见 [security_audit_overall_repair_acceptance_report.md](security_audit_overall_repair_acceptance_report.md) 第四、六、七章）：

```bash
# MariaDB 备份（不要加 MySQL 专有参数 --set-gtid-purged=OFF）
mariadb-dump --single-transaction --routines --triggers -u <user> -p <db_name> > backup_$(date +%Y%m%d_%H%M%S).sql

# MySQL 8 备份
mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <user> -p <db_name> > backup_$(date +%Y%m%d_%H%M%S).sql
```

### 迁移顺序总览

| 顺序 | 迁移目录 | 说明与关键守则 |
| :---: | :--- | :--- |
| 1 | [migrations/M01_special_address_unique/](migrations/M01_special_address_unique/README.md) | 先跑 `precheck.sql` 清理重复/冲突地址，再将 `tenants.special_energy_address` 转为 `utf8mb4_bin` 并加唯一索引 |
| 2 | [migrations/M02_micro_deposit_scope/](migrations/M02_micro_deposit_scope/README.md) | 先查 `SHOW CREATE TABLE micro_deposit_orders` 保留原有属性；允许 `user_id NULL` 并新增 `order_scope` |
| 3 | [migrations/M03_special_expire_time/](migrations/M03_special_expire_time/README.md) | 新增 `tenants.special_expire_time` 并核验 `financial_daily_summaries` 联合唯一键；**严禁盲目复制 `expire_time`**，须执行 [reconcile_vip.sql](migrations/M03_special_expire_time/reconcile_vip.sql) 逐户人工核定回填 |
| 4 | [migrations/M04_tron_node_cooldown/](migrations/M04_tron_node_cooldown/README.md) | 新增 `tron_api_nodes.cooldown_until` 与 `block_scan_pointers` 分页断点字段 |
| 5 | [migrations/M05_audit_log_and_tx_hash/](migrations/M05_audit_log_and_tx_hash/README.md) | 创建 `balance_audit_logs` 审计表并新增 `saas_orders.tx_hash` |
| 6 | [migrations/M06_credential_encryption/](migrations/M06_credential_encryption/README.md) | 两阶段灰度：`up_phase1_dual_read.sql` → 离线双份备份密钥并演练恢复 → `rotate_secrets.py --mode backfill` → `--mode verify` → `up_phase2_enforce.sql` → 开启 `REQUIRE_ENCRYPTED_SECRETS=true` |

### 凭据加密与密钥轮换命令

```bash
# 生成 Fernet 密钥与独立 Pepper（切勿写入 Git 或日志，离线备份两份）
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
python -c "import secrets; print(secrets.token_hex(32))"

# 1. M-06 阶段 1 -> 2：离线加密明文并回填 bot_token_hash
python scripts/rotate_secrets.py --mode backfill
python scripts/rotate_secrets.py --mode verify

# 2. 在线平滑轮换 Fernet 主密钥（先将新密钥追加至 DATA_ENCRYPTION_KEYS 首位）
python scripts/rotate_secrets.py --mode rotate-fernet

# 3. 独立轮换 HMAC Pepper（先将新 Pepper 追加至 TOKEN_HASH_PEPPERS 首位）
python scripts/rotate_secrets.py --mode rotate-pepper

# 4. 仅限双读灰度窗口内紧急解密回滚明文
python scripts/rotate_secrets.py --mode decrypt-rollback
```

---

## 五、测试、静态检查与依赖安全审计

安装开发与测试依赖：

```bash
pip install -r requirements.lock -r requirements-dev.txt
```

### 1. 运行纯单元测试（无外部依赖）

```bash
pytest -v tests/test_*.py
```

### 2. 运行全量五维测试（单元 + DB 集成 + 高并发 + 故障注入 + 安全回归）

集成测试夹具 [tests/integration/conftest.py](tests/integration/conftest.py) 强制执行三重安全护栏（仅允许本机回环地址、库名必须含 `test`、必须使用非 `root` 专用测试账号）：

```bash
export TEST_DATABASE_URL='mysql+aiomysql://nlbot_test:<测试密码>@127.0.0.1:3306/nlbot_audit_test?charset=utf8mb4'
pytest -v tests/
```

### 3. 静态代码与依赖漏洞扫描

```bash
ruff check .
pip-audit -r requirements.lock
```

更多测试说明请参考 [tests/README.md](tests/README.md)。

---

## 六、生产运维红线

1. **禁止多实例运行**：切勿在未停旧实例时启动第二套 `main.py` 或单独再跑 `tron_scanner.py`（虽然程序内置 MySQL 单实例锁会自动拦截，但运维编排层仍应保持单实例）。
2. **禁止清空 `processed_txs`**：任何升级或回滚操作均严禁清空或截断 `processed_txs`，防止历史链上交易被二次核销。
3. **版本回退门禁**：若需将代码回退至审计修复前旧版，必须先用新版超管后台将全部 `DIRECT_SPECIAL_*` 类型的 `PROCESSING` 与 `MANUAL_REVIEW` 订单结单清零。
4. **密钥不可逆保护**：开启 `M-06` 强制密文后，若永久丢失 `DATA_ENCRYPTION_KEYS`，库内密文将无法解密恢复，仅能由各租户在 `@BotFather` 重新签发 Token 并重绑。
5. **配置文件隔离**：生产环境 `.env` 权限保持 `0600`，独立密钥文件 `/etc/nlbot/crypto_keys.env` 权限保持 `0400`，MySQL 与 Redis 仅监听内网或 `127.0.0.1`。
