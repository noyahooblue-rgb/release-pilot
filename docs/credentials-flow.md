# 凭据流向说明与外部写操作清单（第 1 批终审材料）

## 1. 凭据生命周期与数据流向（R4 / P1-03）

1. **允许接入的系统（白名单强制校验）**：
   - `asset_platform`（资产平台只读账号）
   - `code_repo`（代码库只读令牌）
   - `build_platform`（构建平台账号）
   - `version_relay`（中转站 API v1 令牌）
   - 任何未在白名单内的系统（特别是外部制品库）在 `CredentialStore.set_credential()` 直接抛出 `ValueError` 拒绝写入。

2. **写入与落盘路径**：
   - 仅 `admin` 角色可调用 `POST /api/settings/credentials`（操作员/放行人一律返回 HTTP `403`）。
   - 明文凭据进入内存后立即注册到全局 `SecretRedactor` 脱敏集合，随后由加密后端加密为密文并写入 `data_dir/credentials/vault.enc.json`（POSIX 权限 `0600`）：
     - **Windows**：调用 `crypt32.dll` DPAPI（`CryptProtectData` / `CryptUnprotectData`）。
     - **Linux / CI 测试环境**：使用 `cryptography.fernet.Fernet`（AES-128-CBC + HMAC-SHA256），主密钥单独存放在 `data_dir/credentials/.master.key`（`0600`），不进 SQLite 数据库。
   - 凭据变更同步写入 `audit_events`（`event_type="credential_change"`），仅记操作人、目标系统与 endpoint，**绝不记录密钥明文**。

3. **读取与防泄漏防线**：
   - 公共接口 `GET /api/settings/credentials` 仅返回 `CredentialMeta`（`system`、`configured`、`endpoint`、`username_hint`、`updated_at`），不回显任何密文或明文。
   - 解密方法 `CredentialStore.get_secret()` 仅供内部适配器调用。
   - `RedactingLogFilter` 挂载于 `pilot` 日志树，且 `AuditLogger` 与 FastAPI 全局异常处理均经 `SecretRedactor.redact(..., scrub_paths=True)` 清洗，确保数据库、日志、HTML 页面、API 错误响应及导出文本中零明文凭据、零服务端绝对路径。

4. **本地账号与会话安全**：
   - 本地密码采用 16 字节随机盐 + PBKDF2-HMAC-SHA256（120,000 轮）存储；首次启动生成的管理员一次性口令仅打印到控制台，不写库明文。
   - 会话 Cookie（`HttpOnly`, `SameSite=Lax`）在 `sessions` 表仅存 SHA-256 哈希。

## 2. 外部写操作清单（第 1 批）

- 第 1 批（地基）**不包含任何对外部系统的写操作**（外部适配器与挡板在第 2–5 批引入）。
- 按总体架构约束（R1），ReleasePilot 全生命周期仅允许在中转站侧发起入库与封版/发布触发（均经中转站 API v1），代码库与资产平台严格只读，零直接制品库调用。
