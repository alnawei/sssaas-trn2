# M-06：敏感凭据加密 (`MultiFernet`) 与独立 HMAC-SHA256 `bot_token_hash`

## 1. 变更目标
- 解决 `F-23`：彻底消除 `tenants.bot_token` 与 `tron_api_nodes.api_key` 长期明文落盘风险。
- 采用 `MultiFernet`（`DATA_ENCRYPTION_KEYS`）加密落盘，并采用**密码学独立**的 HMAC-SHA256 Pepper（`TOKEN_HASH_PEPPERS`）计算 `tenants.bot_token_hash` 实现密文态唯一性约束与 O(1) 路由检索。

## 2. 强制前置门禁（未全部完成严禁执行阶段 2！）
1. **密钥独立存储与双份离线备份**：
   - 使用 `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` 生成 `DATA_ENCRYPTION_KEYS`。
   - 使用 `python -c "import secrets; print(secrets.token_hex(32))"` 生成**完全独立**的 `TOKEN_HASH_PEPPERS`（禁止复用 Fernet 密钥）。
   - 必须将两组密钥与数据库完全分离保存，完成至少两份离线加密备份（如密码管理器 + 离线硬件介质），并**实际演练从离线备份恢复密钥并解密测试样本**。
2. **逻辑备份**（按发行版选择对应命令）：
   - **MariaDB 10.x / 11.x**：
     ```bash
     mariadb-dump --single-transaction --routines --triggers -u <user> -p <db_name> tenants tron_api_nodes > backup_before_M06_$(date +%Y%m%d_%H%M%S).sql
     ```
   - **MySQL 8.x**：
     ```bash
     mysqldump --single-transaction --routines --triggers --set-gtid-purged=OFF -u <user> -p <db_name> tenants tron_api_nodes > backup_before_M06_$(date +%Y%m%d_%H%M%S).sql
     ```

## 3. 三阶段兼容灰度发布步骤
1. **阶段 1（双读兼容扩容）**：
   - 执行 `precheck.sql` 确认当前表结构无重复 Token。
   - 执行 `up_phase1_dual_read.sql`。
   - 配置 `DATA_ENCRYPTION_KEYS` 与 `TOKEN_HASH_PEPPERS`，保持 `REQUIRE_ENCRYPTED_SECRETS=false`，上线 Batch 7 应用代码（双读明文/密文，新写入即密文+HMAC）。
2. **离线加密回刷与校验**：
   - 执行 `python scripts/rotate_secrets.py --mode backfill`。
   - 执行 `python scripts/rotate_secrets.py --mode verify`（必须返回退出码 `0` 且 `errors=[]`）。
3. **阶段 2（强约束强制密文）**：
   - 执行 `up_phase2_enforce.sql`（`bot_token_hash NOT NULL` 并移除旧明文 `UNIQUE KEY bot_token`）。
   - 将环境变量切换为 `REQUIRE_ENCRYPTED_SECRETS=true` 重启，观察启动自检日志全部通过且子机器人正常上线。

## 4. 密钥轮换与回滚警告
- **Fernet 轮换**：将新密钥置于 `DATA_ENCRYPTION_KEYS=<新密钥>,<旧密钥>` 首位 -> 重启应用 -> 执行 `python scripts/rotate_secrets.py --mode rotate-fernet` -> 验证后移除旧密钥。
- **HMAC Pepper 轮换**：将新 Pepper 置于 `TOKEN_HASH_PEPPERS=<新Pepper>,<旧Pepper>` 首位 -> 重启应用（双读支持新旧 Pepper） -> 执行 `python scripts/rotate_secrets.py --mode rotate-pepper` -> 验证后移除旧 Pepper。
- **不可逆风险警告**：一旦执行加密回刷且丢失 `DATA_ENCRYPTION_KEYS`，数据库中的 `enc:v1:` 密文将**永久不可解密**！回滚必须在仍持有密钥的窗口内先执行 `scripts/rotate_secrets.py --mode decrypt-rollback`，确认明文长度 ≤ 128 后再执行 `down.sql`。
