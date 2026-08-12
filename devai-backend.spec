# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.hooks import collect_submodules

datas = [('devai/tiktoken_cache/*', 'devai/tiktoken_cache'), ('C:\\Users\\LEGION\\Desktop\\学习文档\\cchermes\\devai\\desktop\\.build-venv\\Lib\\site-packages\\tiktoken_ext\\openai_public.py', 'tiktoken_ext')]
hiddenimports = ['python_multipart', 'uvicorn.loops.auto', 'uvicorn.loops.asyncio', 'uvicorn.protocols.http.auto', 'uvicorn.protocols.http.h11_impl', 'uvicorn.protocols.websockets.auto', 'uvicorn.protocols.websockets.websockets_impl', 'openai', 'aiohttp']
datas += collect_data_files('devai.api.static')
datas += collect_data_files('litellm')
hiddenimports += collect_submodules('devai')
hiddenimports += collect_submodules('devai.tools')
hiddenimports += collect_submodules('openai')
hiddenimports += collect_submodules('tiktoken')


a = Analysis(
    ['devai\\api\\run_single.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['easyocr', 'playwright', 'pywebview', 'PyQt5', 'PyQt6', 'PySide6', 'PySide2', 'matplotlib', 'nbformat', 'black', 'jupyter_client', 'databricks_sdk', 'google.auth', 'google.generativeai', 'vertexai', 'boto3', 'botocore', 'anthropic', 'azure', 'devai.platforms', 'devai.gateway', 'devai.cli'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='devai-backend',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
