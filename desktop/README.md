# 淬渊 Cuiyuan 桌面版

> 无边框毛玻璃窗口 · 系统托盘常驻 · 开机自启 · 系统通知 · 全局快捷键
> 内嵌 Python 后端，**免安装 Python**，双击即用。

![Platform](https://img.shields.io/badge/Platform-Windows-blue.svg)

---

## 📦 获取成品

两个产物都在 `desktop/release/`：

| 文件 | 体积 | 说明 |
|---|---|---|
| **淬渊 Cuiyuan Setup 1.0.0.exe** | ~127 MB | NSIS 安装程序，可选安装目录 + 桌面/开始菜单快捷方式 |
| **Cuiyuan-Portable-1.0.0.exe** | ~120 MB | 便携版单 exe，免安装，双击即用 |

> 两个文件都已内嵌 Python 后端（`devai-backend.exe`），**目标电脑无需安装 Python / Node**。

---

## 🚀 快速开始

### 方式一：便携版（推荐先体验）

1. 把 `Cuiyuan-Portable-1.0.0.exe` 拷到任意目录（建议放 `D:\Cuiyuan\`）。
2. 双击运行。
3. 首次启动会自动拉起后端，窗口打开后进入配置页。

### 方式二：安装版

1. 双击 `淬渊 Cuiyuan Setup 1.0.0.exe`，按向导安装。
2. 安装完成后可从桌面快捷方式启动。

### 首次使用配置

窗口打开后，若检测到没有配置 API Key，会自动弹出**引导页**：

1. 填入模型服务商 Key（如 DeepSeek `sk-xxx`）。
2. 选择模型（如 `deepseek-chat`）。
3. 保存后即可开始对话。

> 也可以在设置面板里随时修改。Key 保存在 `~/.devai/.env`，本地存储不外传。

---

## ✨ 高端特性

| 特性 | 说明 |
|---|---|
| 🪟 **无边框 + 毛玻璃** | Acrylic 半透明背景 + 自定义标题栏（拖动/最小化/最大化/关闭） |
| 🖥 **系统托盘** | 点关闭按钮 → 最小化到托盘继续后台运行；右键托盘图标可显示 / 开机自启 / 退出 |
| 🚀 **开机自启** | 托盘菜单一键开关 |
| 🔔 **系统通知** | 审批请求、对话完成自动弹系统通知（含回复预览） |
| ⌨️ **全局快捷键** | `Ctrl + Shift + Space` 从任何界面唤起窗口 |
| 👋 **首启引导** | 无 API Key 时自动弹出配置引导页 |
| 🔒 **单实例锁** | 重复启动会唤起已有窗口，不重复开后端 |

---

## 🛠 常用操作

| 操作 | 方法 |
|---|---|
| 隐藏到后台 | 点窗口右上角 ✕（关闭按钮） |
| 从托盘恢复 | 双击托盘图标，或托盘右键 → 显示主界面 |
| 全局唤起 | `Ctrl + Shift + Space` |
| 开机自启开关 | 托盘右键 → 开机自启动 |
| 彻底退出 | 托盘右键 → 退出（会关闭后端） |
| 查看后端日志 | `%APPDATA%\淬渊 Cuiyuan\logs\backend.log` |

---

## 🧰 开发 / 重新打包

### 环境要求

- Python 3.11+（打包后端 exe 用）
- Node.js 18+ + npm（Electron 主程序用）

### 目录结构

```
desktop/
├── main.js              # Electron 主进程（窗口/托盘/自启/通知/快捷键/后端管理）
├── preload.js           # contextBridge 安全桥（最小权限）
├── package.json         # electron-builder 打包配置
├── build_backend.py     # PyInstaller 打包后端为单 exe
├── assets/              # 图标（app / 托盘）
├── backend/
│   └── devai-backend.exe   # 打包好的后端（extraResources 内嵌）
└── release/             # electron-builder 产物（安装包 + 便携版）
```

### 开发模式（改代码后快速验证）

```bash
cd desktop
npm install
$env:DEVAI_DESKTOP_DEV=1   # 开发模式：spawn 本地 python，不跑打包 exe
npm start
```

### 重新打包后端（改了 Python 代码后）

```bash
# 在项目根目录，用干净 venv（不要用 anaconda，避免双 Qt 绑定问题）
cd ../desktop
python build_backend.py --python D:/path/to/clean/python.exe
```

产物自动拷入 `desktop/backend/devai-backend.exe`。

> **推荐用干净 venv 打包**（如 `uv venv` 建 python3.12），否则 litellm 全家桶会把 exe 撑到几百 MB。
> 已排除的重型依赖见 `build_backend.py` 的 `--exclude-module` 列表。

### 重新打包主程序（改了 Electron 代码后）

```bash
cd desktop
npm run dist        # 同时产出 NSIS 安装包 + portable 便携版 → release/
```

---

## 🔍 故障排查

| 症状 | 原因 / 处理 |
|---|---|
| 启动后窗口白屏 | 后端启动失败。看 `%APPDATA%\淬渊 Cuiyuan\logs\backend.log`；端口被占用会自动 +1 探测 |
| 弹窗"未找到后端程序" | 打包时没带上 extraResources，重新 `npm run dist` |
| 通知不弹 | Windows 系统通知开关被关；在"设置 → 系统 → 通知"里允许本程序 |
| 全局快捷键无效 | 被其他软件占用，或按的是 `Ctrl+Shift+Space` 之外的键位（当前固定） |
| 系统里同时跑着旧版 | 单实例锁生效，先彻底退出旧实例（托盘右键 → 退出） |
| 重新打包后端后不生效 | electron-builder 会缓存旧 exe，先删 `desktop/backend/` 和 `desktop/release/` 再打 |

### 环境变量

| 变量 | 作用 |
|---|---|
| `DEVAI_DESKTOP_DEV=1` | 开发模式：spawn 本地 `python -m devai.api` 代替打包 exe |
| `DEVAI_DESKTOP_PYTHON` | 开发模式下指定 python 解释器路径 |

---

## ⚠️ 安全说明

- 后端只监听 `127.0.0.1`，不暴露到局域网（除非你在服务器部署另有配置）。
- preload 只暴露白名单 IPC（窗口控制 / 通知 / 端口查询），`nodeIntegration` 关闭、`contextIsolation` 开启。
- API Key 存 `~/.devai/.env`，本地文件权限受系统保护。
- 桌面上一切操作（屏幕点击/键盘输入等）都有审批机制，可在审批模式里控制（auto/standard/strict/readonly）。
