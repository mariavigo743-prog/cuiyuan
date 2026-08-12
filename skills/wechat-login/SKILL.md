---
name: wechat-login
description: 在 Windows 上用 cua-driver 打开桌面微信并完成登录。覆盖定位安装路径、启动进程、识别扫码/免扫码登录界面、点击"进入微信""切换账号""仅传输文件"等按钮，以及处理登录弹窗的完整自动化流程。
version: 1.0.0
category: desktop-automation
tags: [wechat, weixin, login, automation, cua-driver, desktop, windows, 微信, 登录]
related_skills: [wechat-bot-dev]
metadata:
  hermes:
    tags: [wechat, weixin, login, automation, cua-driver, desktop, windows, 微信, 登录]
---

# 桌面微信登录自动化 (WeChat Login via cua-driver)

## When to Use

- 用户说"打开微信"、"登录微信"、"点一下登录"、"打开桌面的微信"时使用此技能。
- 目标：用 cua-driver（后台驱动，不抢用户光标）把微信打开并登录到可用状态。
- 本技能在 **Windows** 上验证有效（微信新版叫 **Weixin**，路径在 Tencent\weixin）。

## 核心认识（重要，先读）

1. **微信新版 (Weixin)** 的 exe 和旧版 (WeChat) 不同，安装目录也不同。
   - 新版：`C:\Program Files (x86)\Tencent\weixin\Weixin.exe`
   - 旧版：`C:\Program Files (x86)\Tencent\WeChat\WeChat.exe` 或 `C:\Program Files\Tencent\WeChat\WeChat.exe`
2. **登录界面分两种**：
   - **免扫码（自动登录）**：显示"当前登录用户：xxx" + 绿色 **"进入微信"** 按钮。点"进入微信"即完成登录。
   - **扫码登录**：显示一个二维码 + **"扫码登录"** 文案 + "仅传输文件""网络代理设置"按钮。此模式**没有可点的"登录"按钮**，需用户用手机微信"扫一扫"扫码，或在手机上确认。
3. 微信登录窗口很小（约 960x526），顶部有"关闭"按钮（右上"),工具栏里有"网络代理设置"。

## Instructions

### 第 0 步：进程与窗口发现（用 cua-driver，全程后台不抢焦点）

先判断微信是否已在运行。微信进程通常叫 `Weixin.exe` 或 `WeChat.exe`；窗口标题为"微信"。

```python
# 通过 list_apps 找 Weixin/WeChat
apps = list_apps()          # 找 "$.name in ['微信','Weixin','WeChat']" 或进程名含 Weixin/WeChat
# 若已在运行，记录 pid；若有可见窗口，用 list_windows(pid) 拿 window_id
windows = list_windows(pid=微信_pid)   # 主窗口 title 通常是 "微信"
```

- **已运行且有窗口** → 跳到第 2 步，直接用现有 pid + window_id，**不要重复启动**。
- **未运行** → 第 1 步。

> 注意：`list_apps` 用 `running` / `active` 判断是否在跑；涉及窗口用 `list_windows`，不要用 list_apps 判断窗口数。

### 第 1 步：启动微信

优先用 `launch_app` 的 `path` 精确启动，避免路径搜索二义性：

```python
for path in [
    r"C:\Program Files (x86)\Tencent\weixin\Weixin.exe",      # 新版
    r"C:\Program Files\Tencent\weixin\Weixin.exe",             # 新版备选
    r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",       # 旧版
    r"C:\Program Files\Tencent\WeChat\WeChat.exe",
]:
    if exists(path):
        launch_app(path=path, start_minimized=False)
        break
```

- `start_minimized=True` 可后台最小化启动，不影响用户当前前台。
- 启动后等 1~3 秒让登录窗口出现，再 `list_windows(pid)` 拿到 window_id。
- 若 1~3 秒后 `windows` 为空（瞬态），稍等重查一次。
- 若以上路径都不存在，可用 `list_apps` 找名为"微信/Weixin"的项目取其 `launch_path`，或问用户微信装哪了。

### 第 2 步：识别界面 → 分流处理

用 `get_window_state(pid, window_id)` 拿 UIA 元素树，**先抓树再点**（工具要求先 snapshot 再 element 操作）。

关键判定（看元素文本/id）：

- **有 "进入微信" 按钮**（通常伴"当前登录用户：xxx"）→ 免扫码，直接进第 3 步。
- **有 "扫码登录" / 二维码 / "仅传输文件"** → 扫码模式，进第 4 步。
- **有二维码但出现 "微信已登录" / "你已登录"** → 已在登录态，无需操作。

### 第 3 步：免扫码 → 点击"进入微信"

元素树里找 `Button "进入微信"`，用其 `element_token`（或 element_index + snapshot_id）调 `cua-driver.click`：

```python
click(pid=微信_pid, window_id=窗口id, element_token="...进入微信按钮的token...")
```

- 优先 `element_token`（自携带 snapshot，不会因快照过期失败）。
- 点完等 1~2 秒，重查窗口验证是否已进入主界面（窗口里应出现会话列表），或环境状态显示已登录。
- 若点完没有反应，可能是快照过期 → 重新 `get_window_state` 一次再点。

### 第 4 步：扫码登录（无法自动完成，需用户配合）

扫码模式没有按钮可点，动作边界如下：

1. 把微信窗口**带到前台**或提示用户查看（默认后台看不到二维码）。
   - 需要用户扫 → `bring_to_front(pid)` 让二维码可见，告诉用户"用手机微信『扫一扫』扫屏幕二维码"。
   - 若想最小化后台留下 → 告诉用户微信已打开等待扫码。
2. **不要**谎称"已登录"。此处必须说明需要用户手机扫码/确认。
3. 扫码界面上的 `Button "仅传输文件"`（element 6 附近）：要点也只会切换到"仅传输文件"模式，不是登录，默认别点。
4. 等用户扫码后，窗口会自动跳转进入微信。

### 第 5 步：验证登录成功

- 免扫码点击后：重查树，确认不再有"进入微信/扫码登录"，且出现会话列表/主界面元素 → 成功。
- 存在但无主界面下探不到会话：只要登录窗消失即可判定为已进入。
- 若确实失败/卡住：重新 `get_window_state` 复查，必要时 `kill_app(pid)` 后重来一次（会清掉未保存状态）。

## 边界情况与避坑

| 情况 | 处理 |
|------|------|
| 多实例微信 | list_apps 会折叠同一 exe；只驱动 `active/running` 的那一个，别动多余的 |
| 元素点击无响应 | 快照过期 → 重新 get_window_state；优先用 element_token |
| 窗口未出现在 list_windows | 启动瞬态，等待 1~3 秒重查；或窗口最小化在托盘，title 找不到就换 pid 传 |
| 用户要求"后台登录" | 免扫码可全后台完成；扫码必须前台暴露二维码，需提前说明 |
| 误把"仅传输文件"当登录 | 它是传输模式切换，不是登录→ 不要点 |
| 扫码登录被问"是否登录" | 属于用户手机侧操作，Agent 无法代扫 |
| exe 找不到 | 用 list_apps 拿 launch_path，或询问用户安装位置 |

## 实测记录（本机，便于复用）

- **进程名**：`Weixin.exe`
- **主程序路径**：`C:\Program Files (x86)\Tencent\weixin\Weixin.exe`
- **登录窗口起手元素**（免扫码）：`Button "进入微信"`；`Button "切换账号"`；可见"当前登录用户"
- **扫码界面元素**：`Group id=login_layout_` / `id=login_layout_.qrcode_layout`、`Text "扫码登录"`、`Button "仅传输文件"`、`ToolBar` 内 `Button "关闭"`、`Button "网络代理设置"`
- **登录窗口尺寸** 约 960x526
