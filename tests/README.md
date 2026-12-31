# 测试说明

本项目自动化测试覆盖五大层次：

1. **纯单元测试 (`tests/test_*.py`)**：不连接真实 Telegram、MySQL、Redis 或 Netts。
2. **数据库集成测试 (`tests/integration/test_*.py`)**：连接本机专用 MariaDB/MySQL 测试库，真实建表、执行事务、行锁与财务汇总。
3. **并发竞态测试 (`tests/integration/test_concurrency_and_faults.py`)**：多协程独立 `AsyncSession` 压测单实例锁、并发核销、并发分润与提现、并发激活码与克隆单重放、并发尾数分配。
4. **故障注入测试 (`tests/test_security_and_unit.py` & `tests/integration/test_concurrency_and_faults.py`)**：TronGrid 第 2 页 429、1200 笔同毫秒粉尘交易分页、Netts 超时/503/断连、发货成功但 DB commit 失败、Telegram `edit_text` 抛错、Redis 断连分层降级、单租户 Token 解密失败隔离、失锁停服。
5. **安全回归测试 (`tests/integration/test_security_regression.py` & `tests/test_security_and_unit.py`)**：IDOR、跨租户/封禁穿透、特价地址劫持与 Base58 大小写敏感、非法回调重放、过期微充拒收、零价下单拦截、金额精度与零金额提现绕过、日志凭据脱敏、SSRF 拦截、防重复入账与重复退款。

## 安装测试与安全扫描依赖

```bash
pip install -r requirements.lock -r requirements-dev.txt
```

## 运行单元测试

```bash
pytest -v tests/test_*.py
```

## 运行数据库集成、并发与安全测试

测试连接护栏 (`tests/integration/conftest.py`) 强制要求：
- 数据库主机必须为本地回环地址（`127.0.0.1` / `localhost` / `::1`）；
- 数据库名称必须包含 `test`；
- 必须使用专用非 `root` 测试账号。

示例：

```bash
mariadb -u root -e "CREATE DATABASE nlbot_audit_test CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci; CREATE USER 'nlbot_test'@'127.0.0.1' IDENTIFIED BY 'LocalTestPass_2026!'; GRANT ALL PRIVILEGES ON nlbot_audit_test.* TO 'nlbot_test'@'127.0.0.1'; FLUSH PRIVILEGES;"
export TEST_DATABASE_URL='mysql+aiomysql://nlbot_test:LocalTestPass_2026!@127.0.0.1:13306/nlbot_audit_test?charset=utf8mb4'
pytest -v tests/
```

## 静态分析与依赖安全审计

```bash
ruff check .
pip-audit -r requirements.lock
```
