# ADR-05: Windows `.relay` 状态目录、NTFS ACL 与 NSIS 卸载护栏说明

> **适用版本**：Avalon v3.5.0（`org.avalon.relaydesk`）  
> **核心底线**：升级与覆盖安装 **100% 保持 `%LOCALAPPDATA%\Avalon\.relay` 路径零变动**，绝不强行迁移或清空现网用户账本、配对密钥与登录口令。

---

## 1. 现状实证与安全边界（诚实透明）

### 1.1 默认受管安装目录的 NTFS ACL 边界
- 当 Avalon 通过官方 NSIS (`.exe`) 或 WiX (`.msi`) 安装于默认受管目录（`%LOCALAPPDATA%\Avalon\`）时，Tauri 桌面壳将状态目录解析为 `%LOCALAPPDATA%\Avalon\.relay`（见 `src/relay.rs:resolve_state_dir`）。
- 继承自当前 Windows 用户 Profile（`%LOCALAPPDATA%`）的默认 NTFS DACL 仅授予：
  - `NT AUTHORITY\SYSTEM:(I)(OI)(CI)(F)`
  - `BUILTIN\Administrators:(I)(OI)(CI)(F)`
  - `<当前登录用户>:(I)(OI)(CI)(F)`
- **结论**：默认安装路径下，同机其他非管理员标准用户（Standard Users）无法读取 `.relay` 内的数据库、密钥与 Token。
- **已知边界（便携版 / 非 Profile 盘符路径）**：若用户将便携压缩包（`Avalon-Windows-Portable-v3.5.0.zip`）或自定义 `AVALON_STATE_DIR` 解压/配置到非用户 Profile 根路径（如 `D:\Avalon`、`C:\Avalon`），Windows 卷根默认可能继承 `Authenticated Users` / `BUILTIN\Users` 读权限。**建议**：便携版应优先解压在当前用户目录下，或对状态目录显式收紧继承权限（`icacls "<STATE_DIR>" /inheritance:r /grant:r "%USERNAME%:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F"`）。

### 1.2 NSIS / MSI 卸载与升级行为
- **覆盖升级（含 `/S` 静默覆盖安装）**：
  - `tauri.conf.json` 保持 `identifier = "org.avalon.relaydesk"` 与 `productName = "Avalon"` 不变，版本号正向升级至 `3.5.0`；
  - NSIS 覆盖安装与 WiX MSI 正向大版本升级均仅替换程序二进制与 `resources/`，**完全不触碰 `%LOCALAPPDATA%\Avalon\.relay`**。
- **官方标准卸载（`uninstall.exe`）**：
  - Tauri v2 默认 NSIS 卸载脚本仅逐一删除安装时登记的文件，对安装目录执行**非递归 `RMDir "$INSTDIR"`**（不带 `/r`），因此非空的 `.relay/` 会被安全保留；
  - 若用户在卸载界面勾选“删除应用数据（DeleteAppDataCheckbox）”，Tauri 默认仅清理 `%LOCALAPPDATA%\org.avalon.relaydesk`（如 `island-layout.json`），**不会删除 `%LOCALAPPDATA%\Avalon\.relay`**。如需彻底抹除本地账本与凭据，请手动删除 `%LOCALAPPDATA%\Avalon\.relay`。
- **第三方强制清理工具风险提示**：
  - 使用 Geek / Revo / HiBit 等第三方卸载清理器扫描并勾选删除“安装目录残留 `%LOCALAPPDATA%\Avalon\`”时，会连带清除 `.relay/` 中的全部账本与密钥。**请勿对 Avalon 使用第三方“强力粉碎安装目录”功能**；如需重装或备份，请先备份 `%LOCALAPPDATA%\Avalon\.relay`。

---

## 2. 可选 NSIS 卸载钩子模板（`nsis/preserve-relay-hooks.nsh`）

仓库已在 [preserve-relay-hooks.nsh](nsis/preserve-relay-hooks.nsh) 提供标准 Tauri v2 NSIS `NSIS_HOOK_PREUNINSTALL` / `NSIS_HOOK_POSTUNINSTALL` 钩子模板，用于在交互式卸载日志中显式记录并确认保留 `$INSTDIR\.relay`（静默升级 `/S` 零弹窗、零阻塞）。

为保持当前云端 `windows-release.yml` 打包 100% 稳定，本模板作为随仓规范资产提供；待在 Windows Runner 上启用自定义 NSIS 钩子验证后，可在 `tauri.windows.conf.json` 中启用：

```json
{
  "bundle": {
    "windows": {
      "nsis": {
        "installerHooks": "nsis/preserve-relay-hooks.nsh"
      }
    }
  }
}
```
