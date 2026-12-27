# -*- coding: utf-8 -*-
"""Haas 字幕工坊 · 单文件打包脚本（优化版）
- GUI 运行时（Python + tkinter + 程序）：PyInstaller onedir，体积约 20MB，压进启动壳；
- VAD 运行时（numpy + onnxruntime DirectML）：单独压成 tar.xz（约 20MB），首次用到 VAD 时由内层 Python 流式解压并缓存；
- 外层用 C# 编译单文件启动壳，嵌入图标/版本信息，附加快照载荷，运行时按版本哈希缓存到 %LOCALAPPDATA%\\HaasSubtitleStudio\\runtime。
用法： python tools/build_package.py
"""
import hashlib
import io
import lzma
import os
import shutil
import site
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE_NAME = "HaasSubtitleStudio.exe"
CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
ICON = ROOT / "gui" / "assets" / "icon.ico"
LAUNCHER_CS = ROOT / "tools" / "launcher" / "HaasLauncher.cs"


def run(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd[:4]), "..." if len(cmd) > 4 else "")
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        raise SystemExit("命令失败，退出码 %s: %s" % (r.returncode, cmd[0]))
    return r


def dir_size_mb(p):
    return sum(f.stat().st_size for f in Path(p).rglob("*") if f.is_file()) / 1048576.0


def build_app_runtime(build_dir):
    dist = build_dir / "dist"
    work = build_dir / "work"
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--distpath", str(dist),
         "--workpath", str(work), str(ROOT / "HaasSubtitleStudio.spec")], cwd=str(ROOT))
    app_dir = dist / "HaasApp"
    if not (app_dir / EXE_NAME).is_file():
        raise SystemExit("PyInstaller 输出缺少 " + EXE_NAME)
    return app_dir


def zip_app(app_dir, out_zip):
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(app_dir.rglob("*")):
            if p.is_file():
                rel = p.relative_to(app_dir).as_posix()
                zf.write(p, rel)
    return out_zip.stat().st_size


def build_vad_runtime(build_dir):
    import numpy
    import onnxruntime

    sp = Path(numpy.__file__).resolve().parent.parent
    ort_src = Path(onnxruntime.__file__).resolve().parent
    np_src = Path(numpy.__file__).resolve().parent
    vad = build_dir / "vad_runtime"
    if vad.exists():
        shutil.rmtree(vad)
    vad.mkdir(parents=True)

    # onnxruntime 只保留运行 InferenceSession 所需：__init__.py + capi
    ort_dst = vad / "onnxruntime"
    ort_dst.mkdir()
    for name in ("__init__.py", "LICENSE"):
        src = ort_src / name
        if src.is_file():
            shutil.copy2(src, ort_dst / name)
    shutil.copytree(ort_src / "capi", ort_dst / "capi",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    # numpy 去掉测试/编译/类型存根/随机模块（vad_whisper 只用 fft + 基础数组运算）
    np_dst = vad / "numpy"
    shutil.copytree(np_src, np_dst, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "*.pyi", "*.pxd", "*.pyx", "tests", "f2py", "doc",
        "_pyinstaller", "random"))
    shutil.copytree(sp / "numpy.libs", vad / "numpy.libs")

    # 隔离校验：-S 不加载本机 site-packages，确认精简后的 numpy/onnxruntime 独立可用
    probe = (
        "import sys; sys.path.insert(0, %r); import numpy as np; "
        "assert np.fft.rfft(np.arange(400, dtype=np.float32)).shape == (201,); "
        "import onnxruntime as ort; p = ort.get_available_providers(); "
        "assert 'DmlExecutionProvider' in p, p; print('VAD runtime OK', np.__version__, ort.__version__, p)" % str(vad)
    )
    run([sys.executable, "-S", "-c", probe])
    return vad


def make_vad_archive(vad_dir, out_xz):
    t0 = time.time()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for p in sorted(vad_dir.rglob("*")):
            if p.is_file():
                tf.add(p, arcname=p.relative_to(vad_dir).as_posix())
    raw = buf.getvalue()
    comp = lzma.compress(raw, preset=9)
    out_xz.write_bytes(comp)
    print("VAD tar.xz: %.2f MB（原始 %.2f MB，压缩 %.1fs）" %
          (len(comp) / 1048576.0, len(raw) / 1048576.0, time.time() - t0))
    return len(comp)


def compile_launcher(build_dir):
    stub = build_dir / "HaasSubtitleStudio_stub.exe"
    run([CSC, "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
         "/r:System.IO.Compression.dll", "/win32icon:" + str(ICON),
         "/out:" + str(stub), str(LAUNCHER_CS)])
    return stub


def main():
    build_dir = Path(tempfile.gettempdir()) / "haas_pkg_build"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True)

    t_all = time.time()
    print("1/4 构建轻量 GUI 运行时 ...")
    app_dir = build_app_runtime(build_dir)
    print("   GUI onedir: %.2f MB（%d 个文件）" % (dir_size_mb(app_dir), sum(1 for f in app_dir.rglob("*") if f.is_file())))
    app_zip = build_dir / "app.zip"
    zip_app(app_dir, app_zip)
    print("   app.zip: %.2f MB" % (app_zip.stat().st_size / 1048576.0))

    print("2/4 构建并压缩 VAD 运行时 ...")
    vad_dir = build_vad_runtime(build_dir)
    print("   VAD runtime raw: %.2f MB" % dir_size_mb(vad_dir))
    vad_xz = build_dir / "vad.tar.xz"
    make_vad_archive(vad_dir, vad_xz)

    print("3/4 编译 C# 单文件启动壳 ...")
    stub = compile_launcher(build_dir)
    print("   stub: %.1f KB" % (stub.stat().st_size / 1024.0))

    print("4/4 组装单文件 exe ...")
    app_bytes = app_zip.read_bytes()
    vad_bytes = vad_xz.read_bytes()
    h = hashlib.sha256()
    h.update(app_bytes)
    h.update(vad_bytes)
    ver = h.hexdigest()[:16].encode("ascii")
    footer = b"HAASTF01" + ver + struct.pack("<QQ", len(app_bytes), len(vad_bytes))
    assert len(footer) == 40

    out_tmp = build_dir / EXE_NAME
    with open(out_tmp, "wb") as f:
        f.write(stub.read_bytes())
        f.write(app_bytes)
        f.write(vad_bytes)
        f.write(footer)

    target = ROOT / EXE_NAME
    old_size = target.stat().st_size if target.exists() else 0
    try:
        shutil.copy2(out_tmp, target)
    except PermissionError:
        raise SystemExit("目标 exe 正在运行或被占用，请先关闭 Haas 字幕工坊再重新打包")
    print("完成：%s" % target)
    print("  旧 exe: %.2f MB -> 新 exe: %.2f MB（减少 %.1f%%），总耗时 %.1fs" % (
        old_size / 1048576.0, target.stat().st_size / 1048576.0,
        (1 - target.stat().st_size / old_size) * 100 if old_size else 0.0, time.time() - t_all))


if __name__ == "__main__":
    main()