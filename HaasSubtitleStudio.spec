# -*- mode: python ; coding: utf-8 -*-
# Haas 字幕工坊 · 轻量 GUI 运行时（PyInstaller onedir）
# 体积大的 numpy / onnxruntime(DirectML) 不在这里打包，改由外层单文件启动壳按需缓存到本地。
from PyInstaller.utils.hooks import collect_submodules

datas = [('gui/assets', 'gui/assets')]
binaries = []
hiddenimports = ['haas_i18n', 'vad_whisper', 'lzma', 'tarfile'] + collect_submodules('tkinter')
hiddenimports = [h for h in hiddenimports if 'test' not in h]

a = Analysis(
    ['haas_tk.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'numpy', 'onnxruntime', 'onnxruntime.transformers', 'onnxruntime.quantization', 'onnxruntime.tools',
        'yaml', 'psutil', 'charset_normalizer', 'ssl', '_ssl', '_hashlib',
        'PySide6', 'webview', 'pythonnet', 'clr_loader', 'torch', 'transformers', 'scipy', 'pandas',
        'PIL', 'llvmlite', 'numba', 'matplotlib', 'lxml', 'onnx', 'sklearn', 'cv2', 'numexpr',
        'bottleneck', 'pyarrow', 'sympy', 'networkx', 'dateutil', 'pytz', 'tzdata', 'aiohttp',
        'attrs', 'yarl', 'frozenlist', 'contourpy', 'kiwisolver', 'greenlet', 'openpyxl',
        'unittest', 'pydoc', 'doctest', 'lib2to3', 'distutils', 'setuptools', 'pip', 'wheel',
    ],
    noarchive=False,
    optimize=0,
)
# 移除 Tcl/Tk 的测试脚本与演示，减少零碎文件
a.datas = [d for d in a.datas if not d[0].lower().endswith(('.tm', '.test', '.ps'))]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='HaasSubtitleStudio',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['gui/assets/icon.ico'],
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='HaasApp',
)