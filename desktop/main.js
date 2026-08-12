/**
 * 淬渊 Cuiyuan 桌面版 — Electron 主进程
 *
 * 职责：
 *  - 启动/管理 Python 后端（devai-backend.exe，开发模式用本地 python）
 *  - 无边框 + 毛玻璃窗口 + 自定义标题栏
 *  - 系统托盘（最小化到托盘）
 *  - 开机自启
 *  - 系统通知（对话完成 / 审批请求）
 *  - 全局快捷键唤起窗口
 *  - IPC：安全暴露给 preload（最小权限）
 */
// 防御：某些环境（如 hermes）会设 ELECTRON_RUN_AS_NODE=1，
// 导致 electron 以纯 Node 模式运行（require('electron') 返回路径字符串）。
// 必须在任何 require('electron') 之前清除。
delete process.env.ELECTRON_RUN_AS_NODE;

const electron = require('electron');
const {
  app, BrowserWindow, Tray, Menu, Notification, globalShortcut, ipcMain, dialog,
} = electron;
const { spawn } = require('child_process');
const http = require('http');
const path = require('path');
const fs = require('fs');

const APP_NAME = '淬渊 Cuiyuan';
const DEV_MODE = process.env.DEVAI_DESKTOP_DEV === '1';
const BASE_PORT = 8200;          // 后端端口探测起点
const STARTUP_TIMEOUT = 30000;   // 后端就绪超时
const SHOW_HOTKEY = 'CommandOrControl+Shift+Space';

let mainWindow = null;
let tray = null;
let backendProc = null;
let backendPort = 0;
let isQuitting = false;

// ── 后端管理 ──────────────────────────────────────────────────────

function isPortFree(port) {
  return new Promise((resolve) => {
    const server = http.createServer();
    server.once('error', () => resolve(false));
    server.once('listening', () => server.close(() => resolve(true)));
    server.listen(port, '127.0.0.1');
  });
}

function checkHealth(port) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path: '/api/health', timeout: 3000 }, (res) => {
      let body = '';
      res.on('data', (c) => (body += c));
      res.on('end', () => resolve(res.statusCode === 200));
    });
    req.on('error', () => resolve(false));
    req.on('timeout', () => { req.destroy(); resolve(false); });
  });
}

async function findFreePort(start) {
  for (let p = start; p < start + 50; p++) {
    if (await isPortFree(p)) return p;
  }
  throw new Error('未找到可用端口');
}

function resolveBackendCommand() {
  if (DEV_MODE) {
    // 开发模式：用本地 python 启动（spawn 参数用列表避免 shell 注入）
    return {
      cmd: process.env.DEVAI_DESKTOP_PYTHON || 'python',
      args: ['-m', 'devai.api'],
    };
  }
  // 打包模式：extraResources 里的后端 exe
  const exe = path.join(process.resourcesPath, 'backend', 'devai-backend.exe');
  if (!fs.existsSync(exe)) {
    throw new Error(`未找到后端程序: ${exe}`);
  }
  return { cmd: exe, args: [] };
}

async function startBackend() {
  backendPort = await findFreePort(BASE_PORT);
  let { cmd, args } = resolveBackendCommand();

  const fullArgs = [...args, '--host', '127.0.0.1', '--port', String(backendPort)];
  // 后端 stderr 写日志文件（诊断用）
  const logDir = path.join(app.getPath('userData'), 'logs');
  fs.mkdirSync(logDir, { recursive: true });
  const errLog = fs.openSync(path.join(logDir, 'backend.log'), 'a');
  backendProc = spawn(cmd, fullArgs, {
    env: { ...process.env, PYTHONPATH: process.cwd() },
    stdio: ['ignore', 'ignore', errLog],
    windowsHide: true,
  });
  backendProc.on('error', (err) => {
    dialog.showErrorBox(`${APP_NAME} 启动失败`, `无法启动后端服务：\n${err.message}`);
  });

  // 轮询健康检查
  const deadline = Date.now() + STARTUP_TIMEOUT;
  while (Date.now() < deadline) {
    if (await checkHealth(backendPort)) {
      console.log(`[backend] 就绪 http://127.0.0.1:${backendPort}`);
      return backendPort;
    }
    if (backendProc.exitCode !== null) break;
    await new Promise((r) => setTimeout(r, 500));
  }

  // 超时或崩溃
  dialog.showErrorBox(
    `${APP_NAME} 启动失败`,
    `后端服务未在 ${STARTUP_TIMEOUT / 1000}s 内就绪。\n` +
    `端口: ${backendPort}\n退出码: ${backendProc.exitCode ?? '运行中'}\n\n` +
    `请在 ~/.devai/logs/ 查看日志。`
  );
  app.exit(1);
  return 0;
}

function stopBackend() {
  if (backendProc && backendProc.exitCode === null) {
    try { backendProc.kill(); } catch (e) { /* ignore */ }
    backendProc = null;
  }
}

// ── 窗口创建 ──────────────────────────────────────────────────────

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 900,
    minHeight: 620,
    frame: false,                     // 无边框 → 自定义标题栏
    // 不用 transparent：透明无边框窗口在 Win10 会带一圈灰色系统边框
    // （即页面顶部的"灰边"）。用实心底色 + Acrylic（Win11）更干净。
    transparent: false,
    backgroundColor: '#14161c',       // 实心底色（Win10 无 Acrylic 时作为底色）
    titleBarStyle: 'hidden',
    // Windows 毛玻璃（Electron 23+ 的 Acrylic；Win10 不支持时降级为实心 backgroundColor）
    backgroundMaterial: 'acrylic',
    icon: path.join(__dirname, 'assets', 'icon.ico'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,   // 安全：开 contextIsolation
      nodeIntegration: false,   // 安全：关 nodeIntegration
    },
  });

  const url = `http://127.0.0.1:${backendPort}/dashboard/`;
  mainWindow.loadURL(url);

  // 关闭 → 最小化到托盘（除非真退出）
  mainWindow.on('close', (e) => {
    if (!isQuitting) {
      e.preventDefault();
      mainWindow.hide();
      if (tray) {
        tray.displayBalloon({ title: APP_NAME, content: '已最小化到托盘，继续后台运行' });
      }
    }
  });

  mainWindow.on('closed', () => { mainWindow = null; });
}

// ── 托盘 ──────────────────────────────────────────────────────────

function createTray() {
  const iconPath = path.join(__dirname, 'assets', 'tray.ico');
  tray = new Tray(iconPath);
  tray.setToolTip(APP_NAME);
  const menu = Menu.buildFromTemplate([
    { label: '显示主界面', click: () => showWindow() },
    { type: 'separator' },
    {
      label: '开机自启动',
      type: 'checkbox',
      checked: app.getLoginItemSettings().openAtLogin,
      click: (item) => setAutoLaunch(item.checked),
    },
    { type: 'separator' },
    { label: '退出', click: () => quitApp() },
  ]);
  tray.setContextMenu(menu);
  tray.on('click', () => showWindow());
}

function showWindow() {
  if (!mainWindow) {
    createWindow();
    return;
  }
  mainWindow.show();
  mainWindow.focus();
}

function setAutoLaunch(enable) {
  app.setLoginItemSettings({ openAtLogin: enable });
}

function quitApp() {
  isQuitting = true;
  globalShortcut.unregisterAll();
  stopBackend();
  app.quit();
}

// ── 系统通知 ──────────────────────────────────────────────────────

function notify(title, body) {
  if (Notification.isSupported()) {
    new Notification({ title, body, silent: false }).show();
  }
}

// ── IPC（preload 安全桥）──────────────────────────────────────────

ipcMain.handle('desktop:minimize', () => mainWindow?.minimize());
ipcMain.handle('desktop:maximize', () => {
  if (!mainWindow) return;
  if (mainWindow.isMaximized()) mainWindow.unmaximize();
  else mainWindow.maximize();
});
ipcMain.handle('desktop:close', () => mainWindow?.close());
ipcMain.handle('desktop:isMaximized', () => mainWindow?.isMaximized() ?? false);
ipcMain.handle('desktop:notify', (_e, payload) => {
  const { title, body } = payload || {};
  notify(title || APP_NAME, body || '');
});
ipcMain.handle('desktop:getBackendPort', () => backendPort);
ipcMain.handle('desktop:isDesktop', () => true);
// 原生「选择文件夹」对话框（工作目录选择器）
ipcMain.handle('desktop:pickDirectory', async () => {
  try {
    const result = await dialog.showOpenDialog(mainWindow, {
      properties: ['openDirectory', 'createDirectory'],
      title: '选择工作目录',
    });
    if (result.canceled || !result.filePaths || !result.filePaths.length) {
      return { canceled: true, path: null };
    }
    return { canceled: false, path: result.filePaths[0] };
  } catch (e) {
    return { canceled: true, path: null, error: String(e && e.message || e) };
  }
});

// ── 生命周期 ──────────────────────────────────────────────────────

app.setName(APP_NAME);

app.whenReady().then(async () => {
  // 单实例锁：避免重复启动
  if (!app.requestSingleInstanceLock()) {
    app.quit();
    return;
  }
  app.on('second-instance', () => showWindow());

  await startBackend();

  // 全局快捷键：唤起窗口
  globalShortcut.register(SHOW_HOTKEY, () => showWindow());

  createWindow();
  createTray();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
    else showWindow();
  });
});

app.on('window-all-closed', (e) => {
  // 托盘常驻：不随窗口关闭退出
  e.preventDefault();
});

app.on('before-quit', () => {
  stopBackend();
});
