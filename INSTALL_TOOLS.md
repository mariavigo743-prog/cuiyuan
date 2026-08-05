# 新增工具依赖安装

运行以下命令安装新增工具的依赖：

```bash
# 进入项目目录
cd C:\Users\LEGION\Desktop\学习文档\cchermes\devai

# 激活虚拟环境
.venv\Scripts\activate

# 安装所有新工具依赖
pip install pyperclip pyautogui playwright easyocr

# 安装 Playwright 浏览器
playwright install
```

---

## 各工具依赖说明

| 工具 | 依赖 | 必须 |
|------|------|------|
| clipboard | pyperclip | ✅ |
| screenshot | pyautogui | ✅ |
| timer | 无（标准库） | - |
| translate | httpx（已有） | - |
| browser | playwright | ✅ |
| web_search | httpx（已有） | - |
| weather | httpx（已有） | - |

---

## 快速安装命令

### Windows PowerShell
```powershell
.venv\Scripts\activate
pip install pyperclip pyautogui playwright easyocr
playwright install
```

### Linux/macOS
```bash
source .venv/bin/activate
pip install pyperclip pyautogui playwright easyocr
playwright install
```

---

## 验证安装

```bash
# 测试剪贴板
python -c "import pyperclip; pyperclip.copy('test'); print(pyperclip.paste())"

# 测试截图
python -c "import pyautogui; img = pyautogui.screenshot(); print(f'截图尺寸：{img.size}')"

# 测试 Playwright
python -c "from playwright.sync_api import sync_playwright; print('Playwright OK')"
```
