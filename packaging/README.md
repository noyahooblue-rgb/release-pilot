# ReleasePilot Windows 离线部署包指南（P1-13）

本目录提供面向无外网内网 Windows 主机的离线打包与服务化安装脚本，严格遵守 **R1 / R2 / R4 / R9**：不包含任何真实环境地址、凭据或站点选择器。

## 1. 在联网构建机生成离线包

在已安装 Python 3.11+ 的构建机执行：

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build_offline_bundle.ps1 -CreateZip
```

构建产物包含：
- `wheels/`：ReleasePilot 及全部 Python 依赖（含 `playwright`、`fastapi`、`uvicorn`、`cryptography`）离线 wheel。
- `playwright-browsers/`：Playwright Chromium 离线浏览器内核。
- `release-pilot-winsw.xml`：WinSW Windows 服务配置模板（默认仅绑定回环地址 `127.0.0.1:8088`）。
- `config-samples/`：脱敏示例 YAML（部署时需复制到外部 `site-config/` 目录并按现场页面调整）。
- `install-offline.ps1` 与 `SHA256SUMS.txt`：目标机离线安装脚本与完整性校验清单。

## 2. 在目标内网 Windows 主机安装

1. 将离线 ZIP 拷贝至目标机并校验 `SHA256SUMS.txt`。
2. 解压后以管理员身份执行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-offline.ps1 -InstallDir C:\ReleasePilot
   ```
3. 将 `WinSW-x64.exe` 放置到 `C:\ReleasePilot\release-pilot-winsw.exe`（与 `release-pilot-winsw.xml` 同名），执行：
   ```powershell
   cd C:\ReleasePilot
   .\release-pilot-winsw.exe install
   .\release-pilot-winsw.exe start
   ```
4. 浏览器访问 `http://127.0.0.1:8088/health` 确认返回 `{"status":"ok"}`。
5. 收紧安装目录权限，只留管理员和系统账户（能写这个目录的人可以重设放行人的密码）：
   ```cmd
   icacls C:\ReleasePilot /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F
   ```
   服务改用专门账户运行时，再单独给那个账户授权。
6. 用管理员身份打开命令行，设置管理员密码（按提示输入，不回显；忘记密码也用这条命令重设）：
   ```cmd
   cd /d C:\ReleasePilot
   venv\Scripts\python.exe -m pilot set-user --data-dir data --username admin --role admin
   ```
   双人放行默认开启，再用同一命令建一个放行人（`--role approver`）。

## 3. 安全基线提醒

- 默认仅绑定 `127.0.0.1`，禁止直接暴露到未受控网段；若需局域网访问请配合反向代理/防火墙并显式传入 `--allow-lan`。
- 外部系统凭据（资产平台、代码仓库、构建平台、VersionRelay）仅通过工作台 `/settings` 页面录入并由服务端加密保存，绝不写入配置文件或日志。
