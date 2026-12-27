# -*- coding: utf-8 -*-
"""
Haas-ja-v1.5 本地字幕/歌词生成器 (speech.cpp + ffmpeg)
- 输入: 音频/视频文件 (mp3/wav/flac/m4a/aac/ogg/wma/mp4/mkv/avi/mov/webm/flv/wmv...)
- 输出: 同目录同名 .srt / .lrc
- 长音频按能量最低点自动切成 ~20s 的片段逐个识别，再用 token 级时间戳合并成字幕/歌词
"""
import argparse
import array
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

if getattr(sys, "frozen", False):
    # 外层启动壳缓存运行时后，外置资源仍相对外层 exe；由 HAAS_RESOURCE_DIR 指定
    BASE_DIR = os.environ.get("HAAS_RESOURCE_DIR") or os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
from haas_i18n import T, IS_ZH  # noqa: E402
SPEECH_DIR = os.path.join(BASE_DIR, "speech-0.20.0")
SPEECH_EXE = os.path.join(SPEECH_DIR, "speech.exe")
MODELS_DIR = os.path.join(BASE_DIR, "models")
MODEL_PRESETS = {
    "q8_0": os.path.join(MODELS_DIR, "Haas-629M-ja-v1.5-Q8_0.gguf"),
}
DEFAULT_MODEL = MODEL_PRESETS["q8_0"]
FFMPEG_CANDIDATES = [
    os.path.join(BASE_DIR, "tools", "ffmpeg", "ffmpeg-master-latest-win64-gpl", "bin", "ffmpeg.exe"),
]
for _root, _dirs, _files in os.walk(os.path.join(BASE_DIR, "tools")):
    for _f in _files:
        if _f.lower() == "ffmpeg.exe" and os.path.join(_root, _f) not in FFMPEG_CANDIDATES:
            FFMPEG_CANDIDATES.append(os.path.join(_root, _f))
FFMPEG_EXE = next((p for p in FFMPEG_CANDIDATES if os.path.isfile(p)), "ffmpeg")

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma",
              ".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".ts", ".m4v"}
SAMPLE_RATE = 16000
FRAME_MS = 50  # 能量分析的帧长
# Windows: 隐藏所有子进程控制台窗口（GUI 模式下日志只进界面，不弹 cmd）
RUN_FLAGS = {"creationflags": 0x08000000} if os.name == "nt" else {}
_SPEECH_DEVICES_CACHE = None
_LOCAL_ROOT = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "HaasSubtitleStudio")
DEVICE_CACHE_PATH = os.path.join(_LOCAL_ROOT, "devices_cache.json")


def _read_device_cache():
    try:
        with open(DEVICE_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list) and data and all(isinstance(d, dict) and d.get("id") for d in data):
            return data
    except Exception:
        pass
    return None


def _write_device_cache(devs):
    try:
        os.makedirs(_LOCAL_ROOT, exist_ok=True)
        tmp = DEVICE_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(devs, f, ensure_ascii=False)
        os.replace(tmp, DEVICE_CACHE_PATH)
    except Exception:
        pass


def ensure_vad_runtime():
    """打包版按需加载 VAD 运行时（numpy + onnxruntime DirectML）。
    载荷以 tar.xz 嵌在单文件启动壳里，首次需要时流式解压到本地缓存（约 1～2 秒），
    之后直接复用缓存目录；源码运行直接使用本机 Python 环境。"""
    if not getattr(sys, "frozen", False):
        return
    target = os.environ.get("HAAS_VAD_RUNTIME_DIR") or os.path.join(_LOCAL_ROOT, "runtime", "vad-v1")
    marker = os.path.join(target, ".complete")
    if not os.path.isfile(marker):
        exe = os.environ.get("HAAS_LAUNCHER_EXE")
        off, ln = os.environ.get("HAAS_VAD_BLOB_OFFSET"), os.environ.get("HAAS_VAD_BLOB_LEN")
        if not (exe and off and ln and os.path.isfile(exe)):
            raise RuntimeError(T("VAD 运行时组件缺失，请通过 HaasSubtitleStudio.exe 重新启动",
                                 "VAD runtime component is missing. Please restart HaasSubtitleStudio.exe"))
        import lzma
        import tarfile

        class _Segment:
            def __init__(self, path, start, length):
                self.f = open(path, "rb")
                self.f.seek(start)
                self.left = length
            def read(self, n=-1):
                if self.left <= 0:
                    return b""
                if n is None or n < 0 or n > self.left:
                    n = self.left
                b = self.f.read(n)
                self.left -= len(b)
                return b
            def close(self):
                try:
                    self.f.close()
                except Exception:
                    pass

        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp-%d" % os.getpid()
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        log(T("首次使用：正在准备 VAD 运行时组件（仅首次约 1～2 秒）…",
              "First use: preparing VAD runtime components (about 1–2 s, one-time only)…"))
        seg = _Segment(exe, int(off), int(ln))
        try:
            with lzma.open(seg, "rb") as xz:
                with tarfile.open(fileobj=xz, mode="r|") as tf:
                    root = os.path.abspath(tmp)
                    for m in tf:
                        if not m.isfile():
                            continue
                        rel = m.name.replace("\\", "/").lstrip("/")
                        if not rel or ".." in rel.split("/"):
                            continue
                        dest = os.path.abspath(os.path.join(tmp, rel))
                        if not dest.startswith(root + os.sep):
                            continue
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        src = tf.extractfile(m)
                        if src is None:
                            continue
                        with src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out, 1024 * 1024)
            with open(os.path.join(tmp, ".complete"), "w", encoding="utf-8") as f:
                f.write("ok")
            if os.path.isfile(marker):
                shutil.rmtree(tmp, ignore_errors=True)
            else:
                try:
                    os.replace(tmp, target)
                except OSError:
                    if os.path.isfile(marker):
                        shutil.rmtree(tmp, ignore_errors=True)
                    else:
                        shutil.rmtree(target, ignore_errors=True)
                        os.replace(tmp, target)
        finally:
            seg.close()
    if not os.path.isfile(marker):
        raise RuntimeError(T("VAD 运行时组件解压失败，请重试或重新启动 HaasSubtitleStudio.exe",
                             "Failed to extract the VAD runtime component. Please retry or restart HaasSubtitleStudio.exe"))
    if target not in sys.path:
        sys.path.insert(0, target)


def _numpy():
    ensure_vad_runtime()
    import numpy as np
    return np


def _short_device_name(name, kind):
    n = re.sub(r"\((?:r|tm)\)", "", str(name), flags=re.I)
    n = re.sub(r"\s+", " ", n).strip()
    if kind == "cpu":
        n = re.sub(r"\s+\d+-Core Processor.*$", "", n, flags=re.I)
        n = re.sub(r"\s+Processor.*$", "", n, flags=re.I)
        n = re.sub(r"^(AMD|Intel)\s+", "", n, flags=re.I).strip()
    else:
        n = re.sub(r"^(AMD\s+Radeon|Radeon|NVIDIA\s+GeForce|NVIDIA|Intel)\s+", "", n, flags=re.I).strip()
    return n or str(name)


def list_speech_devices(fresh=False):
    """读取 `speech.exe devices`，返回 [{id, kind, name, capacity, short, label, chip}]。
    界面启动先用上次缓存秒开，后台 fresh=True 刷新；读取失败时回退为 CPU。"""
    global _SPEECH_DEVICES_CACHE
    if fresh:
        _SPEECH_DEVICES_CACHE = None
    if _SPEECH_DEVICES_CACHE is not None:
        return [dict(x) for x in _SPEECH_DEVICES_CACHE]
    if not fresh:
        cached = _read_device_cache()
        if cached:
            _SPEECH_DEVICES_CACHE = [dict(d) for d in cached]
            return [dict(d) for d in cached]
    devices = []
    if os.path.isfile(SPEECH_EXE):
        env = os.environ.copy()
        env["SPEECH_NO_UPDATE_CHECK"] = "1"
        try:
            r = subprocess.run([SPEECH_EXE, "devices"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=15, env=env, **RUN_FLAGS)
            out = r.stdout.decode("utf-8", "replace")
            for line in out.splitlines():
                m = re.match(r"^\s*(\S+)\s+(gpu|igpu|dgpu|cpu)\s+(.+?)\s*$", line, flags=re.I)
                if not m:
                    continue
                dev_id, raw_kind, rest = m.group(1), m.group(2).lower(), m.group(3)
                kind = "cpu" if raw_kind == "cpu" else "gpu"
                is_igpu = raw_kind == "igpu"
                parts = [re.sub(r"\s+", " ", x).strip() for x in rest.split(",")]
                full = parts[0] if parts else ""
                cap = parts[1] if len(parts) > 1 else ""
                if not full:
                    continue
                short = _short_device_name(full, kind)
                label = f"{dev_id} · {short}"
                if kind == "gpu" and cap:
                    label += f" · {cap}"
                devices.append({
                    "id": dev_id, "kind": kind, "name": full, "capacity": cap,
                    "integrated": is_igpu, "raw_kind": raw_kind,
                    "short": short, "label": label, "chip": f"{dev_id} · {short}",
                })
        except Exception:
            pass
    if not devices:
        devices = [{
            "id": "CPU", "kind": "cpu", "name": "CPU", "capacity": "",
            "integrated": False, "raw_kind": "cpu",
            "short": "CPU", "label": "CPU", "chip": "CPU",
        }]
    _SPEECH_DEVICES_CACHE = [dict(d) for d in devices]
    if any(d.get("kind") == "gpu" for d in devices) or devices:
        _write_device_cache(devices)
    return [dict(d) for d in devices]


def default_speech_device():
    """优先独显，其次核显（Intel/AMD），没有可用 GPU 时回退 CPU。"""
    devices = list_speech_devices()
    gpus = [d for d in devices if d.get("kind") == "gpu"]
    for d in gpus:
        if not d.get("integrated"):
            return d["id"]
    if gpus:
        return gpus[0]["id"]
    return devices[0]["id"] if devices else "CPU"


# GUI 可设置 PROGRESS_CB(pct, stage) 来更新状态栏/进度条；CLI 模式为 None
PROGRESS_CB = None
# 三段进度回调：STAGE_CB(stage_key, pct, detail)
# stage_key: "decode" (ffmpeg 解码) / "vad" (VAD 检测+切分) / "recognize" (识别)
# pct 为 0~100；pct=None 表示该阶段进度未知（GUI 可显示不确定动画）
STAGE_CB = None
STAGE_KEYS = ("decode", "vad", "recognize")
STAGE_TITLES = {
    "decode": T("1/3 解码（ffmpeg）", "1/3 Decode (ffmpeg)"),
    "vad": T("2/3 VAD 切分", "2/3 VAD split"),
    "recognize": T("3/3 识别", "3/3 Recognize"),
}


# ---------------------------------------------------------------- 工具函数
def log(msg, logfile=None):
    line = time.strftime("[%H:%M:%S] ") + msg
    try:
        print(line, flush=True)
    except Exception:
        pass
    if logfile:
        try:
            with open(logfile, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def collect_inputs(paths):
    files = []
    for p in paths:
        p = os.path.abspath(p.strip().strip('"'))
        if os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                for n in sorted(names):
                    if os.path.splitext(n)[1].lower() in AUDIO_EXTS:
                        files.append(os.path.join(root, n))
        elif os.path.isfile(p):
            files.append(p)
        else:
            print(T(f"[警告] 找不到输入: {p}", f"[Warning] Input not found: {p}"))
    seen = set()
    out = []
    for f in files:
        key = os.path.normcase(f)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def probe_media_duration(src):
    """用 ffmpeg 读取媒体头里的 Duration（不实际解码），失败返回 None"""
    try:
        cmd = [FFMPEG_EXE, "-hide_banner", "-i", src]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=30, **RUN_FLAGS)
        txt = r.stderr.decode("utf-8", "replace")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
        if m:
            h, mi, sec = int(m.group(1)), int(m.group(2)), float(m.group(3))
            total = h * 3600 + mi * 60 + sec
            if total > 0:
                return total
    except Exception:
        pass
    return None


def probe_audio_channels(src):
    """用 ffmpeg 读取首个音频流的声道数（1=单声道，>=2=多声道），失败返回 None。"""
    try:
        cmd = [FFMPEG_EXE, "-hide_banner", "-i", src]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=30, **RUN_FLAGS)
        txt = r.stderr.decode("utf-8", "replace")
        for line in txt.splitlines():
            if "Audio:" not in line:
                continue
            m = re.search(r"(\d+)\s+channels", line)
            if m:
                return int(m.group(1))
            low = line.lower()
            if re.search(r"\bmono\b", low):
                return 1
            if re.search(r"\bstereo\b", low):
                return 2
            if re.search(r"\b(?:5\.1|7\.1|quad|surround)\b", low):
                return 2
        return None
    except Exception:
        return None


def _voiceprint_paths(ref_path):
    base = os.path.join(os.environ.get("LOCALAPPDATA", BASE_DIR), "HaasSubtitleStudio")
    key = hashlib.sha1(os.path.normcase(os.path.abspath(ref_path)).encode("utf-8", "replace")).hexdigest()[:12]
    return (os.path.join(base, f"focus_voiceprint_{key}.gguf"),
            os.path.join(base, f"focus_voiceprint_{key}.json"))


def focus_speaker_names(refs):
    """参考音频文件名 -> 安全、去重的角色名（用于分轨输出文件名）。"""
    out, seen = [], {}
    for ref in refs or []:
        stem = os.path.splitext(os.path.basename(str(ref)))[0].strip() or "speaker"
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" .") or "speaker"
        cnt = seen.get(safe, 0) + 1
        seen[safe] = cnt
        if cnt > 1:
            safe = f"{safe}_{cnt}"
        out.append(safe)
    return out


def _speaker_voice_from_wav(ref_wav, model, out_voice, log_cb=None, device=None):
    """对已解码的 16k 单声道 WAV 跑 ReDimNet2-B6 说话人网络，写出声纹 .gguf。
    优先使用当前推理设备（如 Vulkan0），失败自动回退 CPU。"""
    if not os.path.isfile(SPEECH_EXE):
        raise RuntimeError(T(f"找不到 {SPEECH_EXE}", f"Not found: {SPEECH_EXE}"))
    if not os.path.isfile(model):
        raise RuntimeError(T(f"找不到说话人模型: {model}", f"Speaker model not found: {model}"))
    with wave.open(ref_wav, "rb") as w:
        dur = w.getnframes() / float(w.getframerate() or SAMPLE_RATE)
    if dur < 0.5:
        raise RuntimeError(T(f"参考音频太短（{dur:.2f}s），需要 0.5～60 秒",
                             f"Reference audio is too short ({dur:.2f}s); 0.5–60 s is required"))
    if dur > 60.05:
        raise RuntimeError(T(f"参考音频太长（{dur:.1f}s），请截取 60 秒以内的单人说话片段",
                             f"Reference audio is too long ({dur:.1f}s); use a single-speaker clip within 60 s"))
    env = os.environ.copy()
    env["SPEECH_NO_UPDATE_CHECK"] = "1"
    chosen = (device or default_speech_device() or "cpu").strip() or "cpu"

    def _run(dev):
        try:
            if os.path.isfile(out_voice):
                os.remove(out_voice)
        except Exception:
            pass
        cmd = [SPEECH_EXE, "voice", model, ref_wav, out_voice, "--device", dev]
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                              text=True, encoding="utf-8", errors="replace", **RUN_FLAGS)

    t0 = time.time()
    r = _run(chosen)
    ok = (r.returncode == 0 and os.path.isfile(out_voice) and os.path.getsize(out_voice) > 0)
    if not ok and chosen.lower() != "cpu":
        if log_cb:
            log_cb(T(f"声纹生成在 {chosen} 上失败，回退 CPU 重试",
                     f"Voiceprint generation failed on {chosen}; retrying on CPU"))
        chosen = "cpu"
        r = _run(chosen)
        ok = (r.returncode == 0 and os.path.isfile(out_voice) and os.path.getsize(out_voice) > 0)
    if not ok:
        detail = (r.stderr or r.stdout or "").strip()[-400:]
        raise RuntimeError(T("生成说话人声纹失败: ", "Failed to generate speaker voiceprint: ") + (
            detail or T(f"speech.exe 返回 {r.returncode}", f"speech.exe returned {r.returncode}")))
    if log_cb:
        log_cb(T(f"说话人声纹生成完成，用时 {time.time() - t0:.1f}s（参考音频 {dur:.1f}s，设备 {chosen}）",
                 f"Speaker voiceprint generated in {time.time() - t0:.1f}s (reference {dur:.1f}s, device {chosen})"))
    return out_voice


def ensure_focus_voiceprint(ref_path, model, log_cb=None, device=None):
    """用参考音频（0.5~60s、单人说话）生成/复用 Focus 声纹，返回 .gguf 路径。"""
    ref_path = os.path.abspath(ref_path)
    if not os.path.isfile(ref_path):
        raise RuntimeError(T(f"找不到参考音频: {ref_path}", f"Reference audio not found: {ref_path}"))
    if not os.path.isfile(SPEECH_EXE):
        raise RuntimeError(T(f"找不到 {SPEECH_EXE}", f"Not found: {SPEECH_EXE}"))
    if not os.path.isfile(model):
        raise RuntimeError(T(f"找不到说话人模型: {model}", f"Speaker model not found: {model}"))
    voice_path, meta_path = _voiceprint_paths(ref_path)
    st = os.stat(ref_path)
    want = {
        "ref": os.path.normcase(ref_path),
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
    }
    try:
        if os.path.isfile(voice_path) and os.path.getsize(voice_path) > 0:
            with open(meta_path, "r", encoding="utf-8") as f:
                old = json.load(f)
            if old == want:
                if log_cb:
                    log_cb(T("复用已生成的说话人声纹（ReDimNet2-B6）",
                             "Reusing the generated speaker voiceprint (ReDimNet2-B6)"))
                return voice_path
    except Exception:
        pass
    os.makedirs(os.path.dirname(voice_path), exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="haas_focus_")
    try:
        ref_wav = os.path.join(tmpdir, "ref.wav")
        cmd = [FFMPEG_EXE, "-hide_banner", "-loglevel", "error", "-y",
               "-i", ref_path, "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
               "-c:a", "pcm_s16le", ref_wav]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **RUN_FLAGS)
        if r.returncode != 0 or not os.path.isfile(ref_wav):
            raise RuntimeError(T("参考音频解码失败: ", "Failed to decode reference audio: ") + r.stderr.decode("utf-8", "replace")[-300:])
        tmp_voice = os.path.join(tmpdir, "voice.gguf")
        _speaker_voice_from_wav(ref_wav, model, tmp_voice, log_cb=log_cb, device=device)
        tmp_dst = voice_path + ".tmp"
        shutil.copyfile(tmp_voice, tmp_dst)
        os.replace(tmp_dst, voice_path)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(want, f, ensure_ascii=False, indent=1)
        return voice_path
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def detect_mp4_audio_rate_fix(src):
    """检测 MP4/M4A 音频“采样率标记与实际帧时长不一致”的问题。

    某些文件（例如 DVDMS-642.mp4）AAC 帧实际按 48000Hz 编码，但 stsd/mdhd 标记为 44100Hz，
    且 stts 帧时长按 48000Hz 的 1024 样本/帧写入（44100 时间基下约 941 tick/帧）。
    直接让 ffmpeg 解码会把每个 1024 样本帧当成 1/44100 秒，导致音频和字幕时间轴被拉长约 8.84%。
    这里读取 MP4 的 stts/mdhd/stsd 计算真实采样率；需要校正时返回应使用的 asetrate 值。
    """
    try:
        if os.path.splitext(src)[1].lower() not in (".mp4", ".m4a", ".mov", ".m4v", ".3gp"):
            return None
        size = os.path.getsize(src)
        if size < 16:
            return None
        moov = None
        with open(src, "rb") as f:
            off = 0
            while off + 8 <= size:
                f.seek(off)
                hdr = f.read(16)
                if len(hdr) < 8:
                    break
                bsz, typ = struct.unpack(">I4s", hdr[:8])
                hlen = 8
                if bsz == 1:
                    if len(hdr) < 16:
                        break
                    bsz = struct.unpack(">Q", hdr[8:16])[0]
                    hlen = 16
                elif bsz == 0:
                    bsz = size - off
                if bsz < hlen or off + bsz > size:
                    break
                if typ == b"moov":
                    f.seek(off + hlen)
                    moov = f.read(min(bsz - hlen, 64 * 1024 * 1024))
                    break
                off += bsz
        if not moov:
            return None

        def iter_boxes(buf, start, end):
            while start + 8 <= end:
                bsz, typ = struct.unpack(">I4s", buf[start:start + 8])
                hdr = 8
                if bsz == 1:
                    if start + 16 > end:
                        break
                    bsz = struct.unpack(">Q", buf[start + 8:start + 16])[0]
                    hdr = 16
                elif bsz == 0:
                    bsz = end - start
                if bsz < hdr or start + bsz > end:
                    break
                yield typ.decode("latin1", "replace"), start + hdr, start + bsz
                start += bsz

        def parse_trak(s, e):
            info = {"hdlr": None, "ts": None, "declared": None,
                    "codec": None, "frames": 0, "units": 0}

            def walk(a, z):
                for typ, ps, pe in iter_boxes(moov, a, z):
                    if typ == "mdhd":
                        ver = moov[ps]
                        if ver == 1 and ps + 24 <= pe:
                            info["ts"] = struct.unpack(">I", moov[ps + 20:ps + 24])[0]
                        elif ver == 0 and ps + 16 <= pe:
                            info["ts"] = struct.unpack(">I", moov[ps + 12:ps + 16])[0]
                    elif typ == "hdlr":
                        if ps + 12 <= pe:
                            info["hdlr"] = moov[ps + 8:ps + 12]
                    elif typ == "stsd":
                        ent = ps + 8  # version/flags(4) + entry_count(4)
                        if ent + 40 <= pe:
                            info["codec"] = moov[ent + 4:ent + 8]
                            rate = struct.unpack(">I", moov[ent + 32:ent + 36])[0] >> 16
                            if rate > 0:
                                info["declared"] = rate
                    elif typ == "stts":
                        if ps + 8 <= pe:
                            n = struct.unpack(">I", moov[ps + 4:ps + 8])[0]
                            p = ps + 8
                            frames = units = 0
                            for _ in range(n):
                                if p + 8 > pe:
                                    break
                                cnt, delta = struct.unpack(">II", moov[p:p + 8])
                                p += 8
                                frames += cnt
                                units += cnt * delta
                            info["frames"] = frames
                            info["units"] = units
                    elif typ in ("mdia", "minf", "stbl"):
                        walk(ps, pe)

            walk(s, e)
            return info

        audio = None
        for typ, s, e in iter_boxes(moov, 0, len(moov)):
            if typ == "trak":
                inf = parse_trak(s, e)
                if inf.get("hdlr") == b"soun":
                    audio = inf
                    break
        if not audio:
            return None
        ts = audio.get("ts") or 0
        declared = audio.get("declared") or 0
        frames = audio.get("frames") or 0
        units = audio.get("units") or 0
        if audio.get("codec") != b"mp4a" or ts <= 0 or declared <= 0 or frames < 2 or units <= 0:
            return None
        # AAC-LC: 1024 samples/frame
        decoded_dur = frames * 1024.0 / declared
        mdhd_dur = units / float(ts)
        if mdhd_dur <= 0:
            return None
        ratio = decoded_dur / mdhd_dur
        if ratio < 0.85 or ratio > 1.25 or abs(ratio - 1.0) < 0.005:
            return None
        fixed = declared * ratio
        standard = (8000, 11025, 12000, 16000, 22050, 24000, 32000,
                    44100, 48000, 64000, 88200, 96000)
        nearest = min(standard, key=lambda x: abs(x - fixed))
        if abs(nearest - fixed) <= 200 and abs(nearest - declared) > 100:
            return float(nearest)
        return None
    except Exception:
        return None


def detect_audio_rate_fix_generic(src):
    """通用检测（适用于所有 ffmpeg 能解码的视频/音频格式：MKV/WebM/AVI/FLV/TS/WMV/MP4...）。

    用 ffmpeg 的 ashowinfo 读取开头约 12 秒音频帧的 pts_time 与 nb_samples：
    - 正常文件：每帧样本数/采样率 与 pts 时间跨度一致，ratio≈1.0；
    - 采样率标记错误（如 48k 标成 44.1k）：解码样本比时间戳多约 8.84%，ratio≈1.088。
    返回校正后的 asetrate 采样率；正常或无法判断时返回 None。
    """
    try:
        cmd = [FFMPEG_EXE, "-hide_banner", "-v", "info", "-nostats",
               "-t", "12", "-i", src, "-map", "0:a:0", "-vn",
               "-af", "ashowinfo", "-f", "null", "-"]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=30, **RUN_FLAGS)
        txt = r.stderr.decode("utf-8", "replace")
        pat = re.compile(r"n:\d+\s+pts:-?\d+\s+pts_time:([-\d.]+).*?rate:(\d+)\s+nb_samples:(\d+)")
        frames = []
        for m in pat.finditer(txt):
            try:
                frames.append((float(m.group(1)), int(m.group(2)), int(m.group(3))))
            except Exception:
                pass
        if len(frames) < 8:
            return None
        frames = frames[1:]  # 跳过可能被裁剪的首帧
        typical = sorted(f[2] for f in frames)[len(frames) // 2]
        if typical <= 0:
            return None
        frames = [f for f in frames if f[2] > typical * 0.5 and f[1] > 0]
        if len(frames) < 5:
            return None
        rate = frames[0][1]
        first_t = frames[0][0]
        last_t = frames[-1][0] + frames[-1][2] / float(frames[-1][1])
        span = last_t - first_t
        if span <= 0.2:
            return None
        total = sum(f[2] / float(f[1]) for f in frames)
        ratio = total / span
        if ratio < 0.85 or ratio > 1.25 or abs(ratio - 1.0) < 0.005:
            return None
        fixed = rate * ratio
        standard = (8000, 11025, 12000, 16000, 22050, 24000, 32000,
                    44100, 48000, 64000, 88200, 96000)
        nearest = min(standard, key=lambda x: abs(x - fixed))
        if abs(nearest - fixed) <= 200 and abs(nearest - rate) > 100:
            return float(nearest)
        return None
    except Exception:
        return None


def _parse_ffmpeg_time(val):
    try:
        val = str(val).strip()
        if ":" in val:
            parts = val.split(":")
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        return float(val)
    except Exception:
        return None


def decode_to_wav(src, dst_wav, progress_cb=None, channels=1):
    """ffmpeg 解码为 16k wav（默认单声道；双耳分轨时 channels=2）；
    progress_cb(pct) 按输出时间/总时长报告解码进度。
    返回时间轴校正信息 dict（未校正返回 None）：{"mode": "rate", "value": 48000.0}"""
    channels = 2 if int(channels) >= 2 else 1
    container_dur = probe_media_duration(src)
    duration = container_dur if progress_cb else None
    fix_rate = detect_mp4_audio_rate_fix(src) or detect_audio_rate_fix_generic(src)
    cmd = [FFMPEG_EXE, "-hide_banner", "-v", "error", "-y",
           "-progress", "pipe:1", "-nostats", "-i", src, "-vn"]
    if fix_rate:
        # 源文件采样率标记错误时先重解释采样率，再重采样到 16k，保持和视频时间轴一致
        cmd += ["-af", f"asetrate={fix_rate:.2f},aresample={SAMPLE_RATE}", "-ac", str(channels)]
    else:
        cmd += ["-ac", str(channels), "-ar", str(SAMPLE_RATE)]
    cmd += ["-c:a", "pcm_s16le", dst_wav]
    if not progress_cb:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **RUN_FLAGS)
        if r.returncode != 0 or not os.path.isfile(dst_wav):
            raise RuntimeError(T("ffmpeg 解码失败: ", "ffmpeg decoding failed: ") + r.stderr.decode("utf-8", "ignore")[-500:])
        fix_info = {"mode": "rate", "value": fix_rate} if fix_rate else None
        return fix_info

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1, **RUN_FLAGS)
    err_lines = []
    rc = None

    def _drain_err():
        try:
            for line in proc.stderr:
                err_lines.append(line)
        except Exception:
            pass

    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_err.start()
    if duration is None:
        try:
            progress_cb(None)
        except Exception:
            pass
    last_pct = -1.0
    last_t = 0.0
    try:
        for line in proc.stdout:
            s = line.strip()
            if s.startswith("out_time=") and duration:
                sec = _parse_ffmpeg_time(s.split("=", 1)[1])
                if sec is not None and sec >= 0:
                    pct = min(99.0, sec / duration * 100.0)
                    now = time.time()
                    if pct - last_pct >= 0.3 or (now - last_t >= 0.25 and pct > last_pct):
                        last_pct, last_t = pct, now
                        try:
                            progress_cb(pct)
                        except Exception:
                            pass
        rc = proc.wait()
    finally:
        try:
            if rc is None:
                proc.kill()
                rc = proc.wait()
        except Exception:
            pass
        try:
            t_err.join(timeout=3)
        except Exception:
            pass
    if rc != 0 or not os.path.isfile(dst_wav):
        raise RuntimeError(T("ffmpeg 解码失败: ", "ffmpeg decoding failed: ") + "".join(err_lines)[-500:])
    try:
        progress_cb(99.0)
    except Exception:
        pass
    fix_info = {"mode": "rate", "value": fix_rate} if fix_rate else None
    return fix_info


def frame_energies(samples, sr):
    """返回每帧的 RMS 能量列表"""
    n = int(sr * FRAME_MS / 1000)
    try:
        np = _numpy()
        arr = np.asarray(samples, dtype=np.float32)
        m = (len(arr) // n) * n
        if m == 0:
            return [], n
        frames = arr[:m].reshape(-1, n)
        energies = np.sqrt((frames * frames).mean(axis=1)).tolist()
        return energies, n
    except Exception:
        energies = []
        for i in range(0, len(samples) - n + 1, n):
            total = 0
            for s in samples[i:i + n]:
                total += float(s) * float(s)
            energies.append(math.sqrt(total / n))
        return energies, n


def split_points(samples, sr, target_sec=20.0, search_back=5.0, search_fwd=2.0):
    """在 target_sec 附近找能量最低的帧作为切点，返回样本索引列表(切点)"""
    total = len(samples)
    if total <= int(target_sec * sr):
        return []
    energies, frame_n = frame_energies(samples, sr)
    if not energies:
        return []
    fps = sr / frame_n
    cuts = []
    pos = 0
    target_samples = int(target_sec * sr)
    back = int(search_back * sr)
    fwd = int(search_fwd * sr)
    while pos + target_samples < total:
        # 找 [pos+target-back, pos+target+fwd] 内能量最小的帧
        lo = max(pos + target_samples - back, pos + int(3.0 * sr))
        hi = min(pos + target_samples + fwd, total - 1)
        f_lo = int(lo / frame_n)
        f_hi = min(int(hi / frame_n), len(energies) - 1)
        if f_hi <= f_lo:
            cut = pos + target_samples
        else:
            best = min(range(f_lo, f_hi + 1), key=lambda i: energies[i])
            cut = best * frame_n
        if cut <= pos + int(3.0 * sr):
            cut = pos + target_samples
        # 把切点放在该低能量帧的中间，避免切掉字
        cut += frame_n // 2
        cuts.append(cut)
        pos = cut
    return cuts


def write_wav(path, samples, sr):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.tobytes())


# ---------------------------------------------------------------- 切段 / VAD
WHISPER_VAD_MODEL = os.path.join(MODELS_DIR, "whisper-vad", "whisper_vad.onnx")
SILERO_VAD_MODEL = os.path.join(MODELS_DIR, "silero-vad-309K-v6.3-F32.gguf")

# 各 VAD 的默认参数（同目录 vad_config.toml 为标准；缺失/写错时退回内置默认）
# - Whisper-VAD ASMR: 取自 TransWithAI 转录工具 generation_config.json5
#   threshold=0.5, min_speech_duration_ms=300, min_silence_duration_ms=100, speech_pad_ms=200
# - Silero-VAD (speech.cpp 加载 v6.3 模型): 官方 get_speech_timestamps 默认
#   threshold=0.5, min_speech_duration_ms=250, min_silence_duration_ms=100, speech_pad_ms=30
DEFAULTS_CONFIG_NAME = "vad_config.toml"
DEFAULTS_CONFIG = os.path.join(BASE_DIR, DEFAULTS_CONFIG_NAME)
_BUILTIN_VAD_DEFAULTS = {
    "whisper": {"threshold": 0.5, "min_speech": 300, "min_silence": 100, "pad": 200},
    "silero": {"threshold": 0.5, "min_speech": 250, "min_silence": 100, "pad": 30},
}
_BUILTIN_GENERAL_DEFAULTS = {"chunk_sec": 20, "max_chars": 30}
_BUILTIN_NOTIFY_DEFAULTS = {"sound": True, "badge": True}
_VAD_CONFIG_FIELDS = {
    "threshold": ("threshold", 0.10, 0.90, float),
    "min_speech_ms": ("min_speech", 0, 5000, int),
    "min_silence_ms": ("min_silence", 0, 5000, int),
    "speech_pad_ms": ("pad", 0, 2000, int),
}
VAD_DEFAULTS = {k: dict(v) for k, v in _BUILTIN_VAD_DEFAULTS.items()}
DEFAULT_CHUNK_SEC = _BUILTIN_GENERAL_DEFAULTS["chunk_sec"]
DEFAULT_MAX_CHARS = _BUILTIN_GENERAL_DEFAULTS["max_chars"]
NOTIFY_DEFAULTS = dict(_BUILTIN_NOTIFY_DEFAULTS)
DEFAULTS_CONFIG_WARNINGS = []


def _parse_config_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
    raise ValueError(T("需要 true 或 false", "must be true or false"))


def _parse_config_number(value, lo, hi, typ):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(T("需要数字", "must be a number"))
    v = float(value)
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError(T("需要有限数字", "must be a finite number"))
    n = typ(round(v)) if typ is int else round(v, 2)
    if n < lo or n > hi:
        clamped = max(lo, min(hi, n))
        return clamped, T(f"{value} 超出范围 {lo:g}~{hi:g}，已按 {clamped:g} 处理",
                          f"{value} is out of range {lo:g}~{hi:g}; clamped to {clamped:g}")
    return n, None


def reload_defaults():
    """重新读取同目录 vad_config.toml，更新模块默认值并返回警告列表。

    界面「重置默认」直接调用本函数，因此运行中修改配置文件后无需重启，
    再点一次「重置默认」即可生效。
    """
    global VAD_DEFAULTS, DEFAULT_CHUNK_SEC, DEFAULT_MAX_CHARS, NOTIFY_DEFAULTS, DEFAULTS_CONFIG_WARNINGS
    warnings = []
    vad = {k: dict(v) for k, v in _BUILTIN_VAD_DEFAULTS.items()}
    general = dict(_BUILTIN_GENERAL_DEFAULTS)
    notify = dict(_BUILTIN_NOTIFY_DEFAULTS)
    data = None
    if not os.path.isfile(DEFAULTS_CONFIG):
        warnings.append(T(f"未找到默认配置文件 {DEFAULTS_CONFIG_NAME}，已使用内置默认值",
                          f"Default config {DEFAULTS_CONFIG_NAME} not found; built-in defaults are used"))
    else:
        try:
            import tomllib
            with open(DEFAULTS_CONFIG, "rb") as f:
                data = tomllib.load(f)
        except Exception as e:
            warnings.append(T(f"默认配置文件 {DEFAULTS_CONFIG_NAME} 读取失败：{e}；已使用内置默认值",
                              f"Failed to read default config {DEFAULTS_CONFIG_NAME}: {e}; built-in defaults are used"))
    if isinstance(data, dict):
        gen = data.get("general")
        if isinstance(gen, dict):
            for cfg_key, lo, hi in (("chunk_sec", 8, 28), ("max_chars", 10, 40)):
                if cfg_key not in gen:
                    continue
                try:
                    val, note = _parse_config_number(gen[cfg_key], lo, hi, int)
                    general[cfg_key] = val
                    if note:
                        warnings.append(f"{DEFAULTS_CONFIG_NAME} [general].{cfg_key}: {note}")
                except Exception as e:
                    warnings.append(T(f"{DEFAULTS_CONFIG_NAME} [general].{cfg_key} 无效（{e}），使用内置默认 {general[cfg_key]}",
                                     f"{DEFAULTS_CONFIG_NAME} [general].{cfg_key} is invalid ({e}); using built-in default {general[cfg_key]}"))
        nt = data.get("notify")
        if isinstance(nt, dict):
            for cfg_key in ("sound", "badge"):
                if cfg_key not in nt:
                    continue
                try:
                    notify[cfg_key] = _parse_config_bool(nt[cfg_key])
                except Exception as e:
                    warnings.append(T(f"{DEFAULTS_CONFIG_NAME} [notify].{cfg_key} 无效（{e}），使用内置默认 {notify[cfg_key]}",
                                     f"{DEFAULTS_CONFIG_NAME} [notify].{cfg_key} is invalid ({e}); using built-in default {notify[cfg_key]}"))
        vads = data.get("vad")
        if isinstance(vads, dict):
            for vad_key in ("whisper", "silero"):
                sec = vads.get(vad_key)
                if not isinstance(sec, dict):
                    continue
                for cfg_key, (dst_key, lo, hi, typ) in _VAD_CONFIG_FIELDS.items():
                    if cfg_key not in sec:
                        continue
                    try:
                        val, note = _parse_config_number(sec[cfg_key], lo, hi, typ)
                        vad[vad_key][dst_key] = val
                        if note:
                            warnings.append(f"{DEFAULTS_CONFIG_NAME} [vad.{vad_key}].{cfg_key}: {note}")
                    except Exception as e:
                        warnings.append(T(f"{DEFAULTS_CONFIG_NAME} [vad.{vad_key}].{cfg_key} 无效（{e}），使用内置默认 {vad[vad_key][dst_key]}",
                                         f"{DEFAULTS_CONFIG_NAME} [vad.{vad_key}].{cfg_key} is invalid ({e}); using built-in default {vad[vad_key][dst_key]}"))
    VAD_DEFAULTS = vad
    DEFAULT_CHUNK_SEC = general["chunk_sec"]
    DEFAULT_MAX_CHARS = general["max_chars"]
    NOTIFY_DEFAULTS = notify
    DEFAULTS_CONFIG_WARNINGS = warnings
    return warnings


reload_defaults()


def pack_regions(regions, max_chunk):
    """把 VAD 语音区间合并成不超过 max_chunk 秒的段；超长区间返回标记交给能量切分"""
    chunks = []
    long_regions = []
    cur_s = cur_e = None
    for s, e in regions:
        if e - s > max_chunk:
            if cur_s is not None:
                chunks.append((cur_s, cur_e))
                cur_s = cur_e = None
            long_regions.append((s, e))
            continue
        if cur_s is None:
            cur_s, cur_e = s, e
        elif e - cur_s <= max_chunk:
            cur_e = e
        else:
            chunks.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    if cur_s is not None:
        chunks.append((cur_s, cur_e))
    return chunks, long_regions


def silero_regions_via_speech(wav_path, threshold=0.5, min_speech_ms=250, min_silence_ms=100,
                              speech_pad_ms=30, device=None, log_cb=None):
    env = os.environ.copy()
    env["SPEECH_NO_UPDATE_CHECK"] = "1"
    chosen = (device or default_speech_device() or "cpu").strip() or "cpu"

    def _run(dev):
        cmd = [SPEECH_EXE, "vad", SILERO_VAD_MODEL,
               "--threshold", str(threshold),
               "--min-speech-duration-ms", str(int(min_speech_ms)),
               "--min-silence-duration-ms", str(int(min_silence_ms)),
               "--speech-pad-ms", str(int(speech_pad_ms)),
               "--format", "json"]
        if dev:
            cmd += ["--device", dev]
        cmd.append(wav_path)
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                              timeout=600, **RUN_FLAGS)

    def _parse(r):
        out = r.stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    j = json.loads(line)
                    return [(float(x["start"]), float(x["end"])) for x in j.get("regions", [])]
                except Exception:
                    pass
        return None

    r = _run(chosen)
    regs = _parse(r)
    if regs is None and r.returncode not in (0, 3) and chosen.lower() != "cpu":
        if log_cb:
            log_cb(T(f"VAD: Silero-VAD 在 {chosen} 上失败，回退 CPU 重试",
                     f"VAD: Silero-VAD failed on {chosen}; retrying on CPU"))
        chosen = "cpu"
        r = _run(chosen)
        regs = _parse(r)
    if regs is not None:
        if log_cb:
            log_cb(T(f"VAD: Silero-VAD 推理后端 {chosen}", f"VAD: Silero-VAD inference backend {chosen}"))
        return regs
    if r.returncode not in (0, 3):
        raise RuntimeError(T("Silero VAD 执行失败: ", "Silero VAD failed: ") + r.stderr.decode("utf-8", "replace")[-400:])
    if log_cb:
        log_cb(T(f"VAD: Silero-VAD 推理后端 {chosen}", f"VAD: Silero-VAD inference backend {chosen}"))
    return []


def _vad_backend_logger(logfile):
    def _cb(backend, err=None):
        if err:
            log(T(f"VAD: ONNX 推理后端 {backend}（{err}）", f"VAD: ONNX inference backend {backend} ({err})"), logfile)
        else:
            log(T(f"VAD: ONNX 推理后端 {backend}", f"VAD: ONNX inference backend {backend}"), logfile)
    return _cb


def test_vad_file(src, vad, threshold=0.5, min_speech_ms=300, min_silence_ms=100,
                  speech_pad_ms=200, chunk=20.0, vad_threads=0, logfile=None, device=None):
    """只测试 VAD 参数（不给 Whisper 识别）：解码音频 -> VAD 检测 -> 打印区间数/语音覆盖/耗时"""
    temp_dir = tempfile.mkdtemp(prefix="haas_vad_test_")
    try:
        wav_path = os.path.join(temp_dir, "test.wav")
        log(T(f"VAD 测试 [{os.path.basename(src)}] 方式={vad} 参数: 阈值={threshold:.2f}, "
              f"最短语音={int(min_speech_ms)}ms, 最短静音={int(min_silence_ms)}ms, 补边={int(speech_pad_ms)}ms",
              f"VAD test [{os.path.basename(src)}] mode={vad} params: threshold={threshold:.2f}, "
              f"min speech={int(min_speech_ms)}ms, min silence={int(min_silence_ms)}ms, padding={int(speech_pad_ms)}ms"), logfile)
        t_dec = time.time()
        decode_to_wav(src, wav_path)
        with wave.open(wav_path, "rb") as w:
            sr = w.getframerate()
            raw = w.readframes(w.getnframes())
        try:
            np = _numpy()
            samples_np = np.frombuffer(raw, dtype=np.int16).copy()
        except Exception:
            samples_np = array.array("h")
            samples_np.frombytes(raw)
        total_sec = len(samples_np) / float(sr)
        dec_sec = time.time() - t_dec
        t0 = time.time()
        if vad == "whisper":
            if not os.path.isfile(WHISPER_VAD_MODEL):
                raise RuntimeError(T(f"找不到 Whisper-VAD 模型: {WHISPER_VAD_MODEL}", f"Whisper-VAD model not found: {WHISPER_VAD_MODEL}"))
            ensure_vad_runtime()
            import vad_whisper
            audio = samples_np.astype("float32") / 32768.0
            regs0 = vad_whisper.detect_regions(
                audio, WHISPER_VAD_MODEL, threshold=float(threshold),
                min_speech_ms=int(min_speech_ms), min_silence_ms=int(min_silence_ms),
                speech_pad_ms=int(speech_pad_ms), num_threads=vad_threads or None,
                status_cb=_vad_backend_logger(logfile))
            regs = [(float(r["start"]), float(r["end"])) for r in regs0]
        elif vad == "silero":
            if not os.path.isfile(SPEECH_EXE):
                raise RuntimeError(T(f"找不到 speech.exe: {SPEECH_EXE}", f"speech.exe not found: {SPEECH_EXE}"))
            if not os.path.isfile(SILERO_VAD_MODEL):
                raise RuntimeError(T(f"找不到 Silero-VAD 模型: {SILERO_VAD_MODEL}", f"Silero-VAD model not found: {SILERO_VAD_MODEL}"))
            regs = silero_regions_via_speech(
                wav_path, threshold=float(threshold), min_speech_ms=int(min_speech_ms),
                min_silence_ms=int(min_silence_ms), speech_pad_ms=int(speech_pad_ms),
                device=device, log_cb=lambda m: log(m, logfile))
        else:
            raise RuntimeError(T(f"当前切段方式 {vad} 不使用 VAD 检测", f"Segmentation mode {vad} does not use VAD"))
        elapsed = time.time() - t0
        speech = sum(e - s for s, e in regs)
        coverage = (speech / total_sec * 100.0) if total_sec > 0 else 0.0
        max_chunk = min(max(float(chunk), 6.0), 28.0)
        if regs:
            chunks, long_regions = pack_regions(regs, max_chunk)
            n_chunks = len(chunks) + len(long_regions)
        else:
            n_chunks = 0
        log(T(
            f"VAD 测试完成: 检测到 {len(regs)} 个语音区间，语音总时长 {speech:.1f}s / 音频 {total_sec:.1f}s"
            f"（覆盖 {coverage:.1f}%），合并后 {n_chunks} 段（每段≤{max_chunk:.0f}s）；"
            f"VAD 耗时 {elapsed:.2f}s（解码 {dec_sec:.2f}s）",
            f"VAD test done: {len(regs)} speech regions, speech {speech:.1f}s / audio {total_sec:.1f}s "
            f"({coverage:.1f}% coverage), {n_chunks} segments after merging (each ≤{max_chunk:.0f}s); "
            f"VAD time {elapsed:.2f}s (decode {dec_sec:.2f}s)"), logfile)
        if not regs:
            log(T("[警告] 未检测到语音区间：可尝试降低阈值或缩短最短语音/静音时长",
                  "[Warning] No speech regions detected: try a lower threshold or shorter min speech/silence durations"), logfile)
        for idx, (s, e) in enumerate(regs[:6], 1):
            log(T(f"  区间{idx}: {s:.2f}s - {e:.2f}s ({e - s:.2f}s)",
                  f"  Region {idx}: {s:.2f}s - {e:.2f}s ({e - s:.2f}s)"), logfile)
        if len(regs) > 6:
            log(T(f"  ... 其余 {len(regs) - 6} 个区间略", f"  ... {len(regs) - 6} more regions omitted"), logfile)
        return {"ok": True, "regions": len(regs), "speech_sec": speech,
                "total_sec": total_sec, "coverage": coverage, "elapsed": elapsed,
                "chunks": n_chunks}
    except Exception as e:
        log(T(f"[错误] VAD 测试失败: {e}", f"[Error] VAD test failed: {e}"), logfile)
        return {"ok": False, "error": str(e)}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def build_chunks(samples_np, sr, args, wav_path, logfile=None, progress_cb=None):
    """返回 [(start_sample, end_sample)]；progress_cb(pct, detail) 报告 VAD/切分阶段 0~90%"""
    total = len(samples_np)
    max_chunk = min(max(args.chunk, 6.0), 28.0)
    mode = (args.vad or "energy").lower()

    def _vp(pct, detail=""):
        if progress_cb:
            try:
                progress_cb(pct, detail)
            except Exception:
                pass

    if mode == "none":
        _vp(90, T("整段", "Whole clip"))
        return [(0, total)]

    if mode == "whisper":
        try:
            ensure_vad_runtime()
            import vad_whisper
            log(T(f"VAD: Whisper-VAD ASMR (TransWithAI ONNX) 检测语音区间 (阈值={args.vad_threshold}, 最短语音={args.vad_min_speech}ms, 最短静音={args.vad_min_silence}ms, 补边={args.vad_pad}ms)...",
                  f"VAD: Whisper-VAD ASMR (TransWithAI ONNX) detecting speech regions (threshold={args.vad_threshold}, min speech={args.vad_min_speech}ms, min silence={args.vad_min_silence}ms, padding={args.vad_pad}ms)..."), logfile)
            audio = samples_np.astype("float32") / 32768.0

            def _vad_prog(done, _tot):
                _vp(min(85.0, 85.0 * done / max(1, _tot)), T(f"检测语音 {done}/{_tot} 块", f"Detecting speech {done}/{_tot} chunks"))

            regs0 = vad_whisper.detect_regions(
                audio, WHISPER_VAD_MODEL, threshold=args.vad_threshold,
                min_speech_ms=args.vad_min_speech, min_silence_ms=args.vad_min_silence,
                speech_pad_ms=args.vad_pad, num_threads=args.vad_threads or None,
                progress_cb=_vad_prog, status_cb=_vad_backend_logger(logfile))
            regs = [(float(r["start"]), float(r["end"])) for r in regs0]
            log(T(f"VAD: 找到 {len(regs)} 个语音区间, 语音总时长 {sum(e - s for s, e in regs):.1f}s",
                  f"VAD: found {len(regs)} speech regions, total speech {sum(e - s for s, e in regs):.1f}s"), logfile)
        except Exception as e:
            log(T(f"[警告] Whisper-VAD 失败({e})，回退能量切段",
                  f"[Warning] Whisper-VAD failed ({e}); falling back to energy split"), logfile)
            regs = None
    elif mode == "silero":
        log(T(f"VAD: Silero-VAD (speech.cpp) 检测语音区间 (阈值={args.vad_threshold}, 最短语音={args.vad_min_speech}ms, 最短静音={args.vad_min_silence}ms, 补边={args.vad_pad}ms)...",
              f"VAD: Silero-VAD (speech.cpp) detecting speech regions (threshold={args.vad_threshold}, min speech={args.vad_min_speech}ms, min silence={args.vad_min_silence}ms, padding={args.vad_pad}ms)..."), logfile)
        _vp(None, T("Silero-VAD 检测中", "Silero-VAD detecting"))
        regs = silero_regions_via_speech(
            wav_path, threshold=args.vad_threshold,
            min_speech_ms=args.vad_min_speech, min_silence_ms=args.vad_min_silence,
            speech_pad_ms=args.vad_pad, device=getattr(args, "device", None),
            log_cb=lambda m: log(m, logfile))
        log(T(f"VAD: 找到 {len(regs)} 个语音区间", f"VAD: found {len(regs)} speech regions"), logfile)
    else:
        regs = None

    if mode in ("whisper", "silero") and regs is not None:
        if not regs:
            log(T("[警告] VAD 未检测到语音区间，回退为整段能量切分",
                  "[Warning] VAD found no speech regions; falling back to whole-clip energy split"), logfile)
        else:
            _vp(85.0 if mode == "whisper" else 60.0, T("整理语音区间", "Packing speech regions"))
            chunks, long_regions = pack_regions(regs, max_chunk)
            out = []
            for s, e in chunks:
                out.append((max(0, int(s * sr)), min(total, int(e * sr))))
            # 超长语音区间：在区间内按能量低点再切
            n_long = len(long_regions)
            for li, (s, e) in enumerate(long_regions):
                a, b = int(s * sr), int(e * sr)
                sub_cuts = split_points(samples_np[a:b], sr, target_sec=max_chunk)
                prev = a
                for c in sub_cuts:
                    out.append((prev, a + c))
                    prev = a + c
                if b > prev:
                    out.append((prev, b))
                if n_long:
                    _vp(85.0 + 5.0 * (li + 1) / n_long, T("切分超长语音区间", "Splitting overlong speech regions"))
            out.sort()
            # 合并过短的碎片到相邻段（<0.3s 且合并后 <= max_chunk）
            merged = []
            for a, b in out:
                if merged and (b - a) < int(0.3 * sr) and (b - merged[-1][0]) <= max_chunk * sr:
                    merged[-1] = (merged[-1][0], b)
                else:
                    merged.append((a, b))
            _vp(90, T(f"切分为 {len(merged)} 段", f"{len(merged)} segments"))
            return merged

    # 能量切段 / 回退
    if mode == "energy":
        _vp(20, T("能量切段分析", "Energy split analysis"))
    cuts = split_points(samples_np, sr, target_sec=max_chunk)
    starts = [0] + cuts
    ends = cuts + [total]
    out = [(a, b) for a, b in zip(starts, ends) if b - a >= int(0.15 * sr)]
    _vp(90, T(f"切分为 {len(out)} 段", f"{len(out)} segments"))
    return out


# ---------------------------------------------------------------- 识别
# Windows CreateProcess 命令行上限为 32767 字符。
# 识别时用临时目录作 cwd、只传 c0000.wav 这样的短相对文件名，718 段也只需约 7 千字符，
# 长视频可以一次调用 speech.exe，无需分批；仅极端超长音频才按长度回退分批。
SPEECH_BATCH_MAX_SEGMENTS = 100000
SPEECH_BATCH_MAX_CMD_CHARS = 30000


def plan_speech_batches(base_cmd, wavs,
                        max_segments=SPEECH_BATCH_MAX_SEGMENTS,
                        max_cmd_chars=SPEECH_BATCH_MAX_CMD_CHARS):
    base_len = len(subprocess.list2cmdline(base_cmd))
    batches = []
    cur = []
    cur_len = base_len
    for w in wavs:
        add = 1 + len(subprocess.list2cmdline([w]))
        if cur and (len(cur) >= max_segments or cur_len + add > max_cmd_chars):
            batches.append(cur)
            cur = []
            cur_len = base_len
        if not cur and cur_len + add > max_cmd_chars:
            raise RuntimeError(T(f"单个分段路径过长，无法调用 speech.exe: {w}",
                                 f"Segment path is too long to call speech.exe: {w}"))
        cur.append(w)
        cur_len += add
    if cur:
        batches.append(cur)
    return batches


def run_speech(model, device, wavs, intended=False, extra_args=None, timeout=3600,
               progress_cb=None, log_cb=None, voiceprint=None):
    base_cmd = [SPEECH_EXE, "asr", model, "--device", device, "--timestamps", "--format", "json"]
    if intended:
        base_cmd += ["--transcript-mode", "intended"]
    if voiceprint:
        base_cmd += ["--add-voice", f"spk={voiceprint}", "--voice", "spk"]
    if extra_args:
        base_cmd += extra_args
    # 尽量用公共目录 + 相对文件名调用，避免 Windows 命令行过长触发 WinError 206
    cwd = None
    wav_args = list(wavs)
    try:
        common = os.path.commonpath([os.path.abspath(w) for w in wavs])
        if common and os.path.isdir(common):
            cwd = common
            wav_args = [os.path.relpath(os.path.abspath(w), cwd) for w in wavs]
    except Exception:
        cwd = None
        wav_args = list(wavs)
    batches = plan_speech_batches(base_cmd, wav_args)
    if not batches:
        return [], ""
    total = len(wavs)
    if len(batches) > 1 and log_cb:
        try:
            log_cb(T(f"分段较多：共 {total} 段，自动分 {len(batches)} 批调用 speech.exe（避免超过 Windows 命令行上限）",
                     f"Many segments: {total} total, calling speech.exe in {len(batches)} batch(es) to stay under the Windows command-line limit"))
        except Exception:
            pass
    env = os.environ.copy()
    env["SPEECH_NO_UPDATE_CHECK"] = "1"
    results = []
    err_all = []
    done_before = 0

    for bi, batch in enumerate(batches, 1):
        if len(batches) > 1 and log_cb:
            try:
                log_cb(T(f"识别批次 {bi}/{len(batches)}: {len(batch)} 段（累计完成 {done_before}/{total}）",
                         f"Recognition batch {bi}/{len(batches)}: {len(batch)} segments ({done_before}/{total} done so far)"))
            except Exception:
                pass
        cmd = base_cmd + batch
        # 逐行读取 speech.cpp 输出：每完成 1 段就会输出一行 JSON，可据此给出大致进度
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            cwd=cwd, text=True, encoding="utf-8", errors="replace", bufsize=1, **RUN_FLAGS)
        batch_results = []
        err_lines = []
        out_lines = []

        def _drain_out(_batch_results=batch_results, _done_before=done_before):
            try:
                for line in proc.stdout:
                    out_lines.append(line)
                    s = line.strip()
                    if s.startswith("{"):
                        try:
                            _batch_results.append(json.loads(s))
                            if progress_cb:
                                try:
                                    progress_cb(_done_before + len(_batch_results), total)
                                except Exception:
                                    pass
                        except Exception:
                            pass
            except Exception:
                pass

        def _drain_err(_err_lines=err_lines):
            try:
                for line in proc.stderr:
                    _err_lines.append(line)
            except Exception:
                pass

        t_out = threading.Thread(target=_drain_out, daemon=True)
        t_err = threading.Thread(target=_drain_err, daemon=True)
        t_out.start()
        t_err.start()
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()
            raise RuntimeError(T(f"speech.cpp 识别超时（>{timeout}s，第 {bi}/{len(batches)} 批）",
                                 f"speech.cpp recognition timed out (>{timeout}s, batch {bi}/{len(batches)})"))
        finally:
            t_out.join(timeout=3)
            t_err.join(timeout=3)
        out = "".join(out_lines)
        err = "".join(err_lines)
        err_all.append(err)
        if rc not in (0, 3) and not batch_results:
            tail = err[-800:] if err.strip() else f"exit code {rc}"
            raise RuntimeError(T(f"speech.cpp 识别失败（第 {bi}/{len(batches)} 批，{len(batch)} 段）:\n",
                                 f"speech.cpp recognition failed (batch {bi}/{len(batches)}, {len(batch)} segments):\n") + tail)
        # speech.exe 会回显传入的文件名；相对路径调用时还原成绝对路径供上层按文件匹配
        if cwd:
            for r in batch_results:
                if isinstance(r, dict):
                    f = r.get("file") or ""
                    if f and not os.path.isabs(f):
                        r["file"] = os.path.normpath(os.path.join(cwd, f))
        results.extend(batch_results)
        done_before += len(batch)
    return results, "".join(err_all)


def analyze_stereo_binaural(left, right, sr):
    """50ms 帧能量 + 左右声道相关性分析，判断是否为独立双耳语音。
    返回 dict: {"independent": bool, "corr": float, "both_active": float, "reason": str}"""
    try:
        np = _numpy()
        l = np.asarray(left, dtype=np.float32) / 32768.0
        r = np.asarray(right, dtype=np.float32) / 32768.0
        n = len(l)
        if n == 0:
            return {"independent": False, "corr": 1.0, "both_active": 0.0, "reason": "no audio"}
        frame = max(1, int(sr * 0.05))
        m = (n // frame) * frame
        if m < frame * 4:
            return {"independent": False, "corr": 1.0, "both_active": 0.0, "reason": "audio too short"}
        lf = l[:m].reshape(-1, frame)
        rf = r[:m].reshape(-1, frame)
        rms_l = np.sqrt((lf * lf).mean(axis=1))
        rms_r = np.sqrt((rf * rf).mean(axis=1))
        peak = float(max(np.percentile(rms_l, 95), np.percentile(rms_r, 95), 1e-6))
        floor = max(1e-5, 0.03 * peak)
        active_l = rms_l > floor
        active_r = rms_r > floor
        active = active_l | active_r
        n_active = int(active.sum())
        if n_active < 3:
            return {"independent": False, "corr": 1.0, "both_active": 0.0, "reason": "almost silence"}
        both = active_l & active_r
        both_frac = float(both.sum()) / float(n_active)
        # 仅用双声道都有能量的帧算相关性
        idx = np.where(both)[0]
        if len(idx) < 3:
            return {"independent": False, "corr": 1.0, "both_active": both_frac, "reason": "only one side active"}
        le = lf[idx]
        re = rf[idx]
        num = float(np.sum(le * re))
        den = float(np.sqrt(np.sum(le * le) * np.sum(re * re))) + 1e-12
        corr = max(-1.0, min(1.0, num / den))
        # 独立双耳语音：左右都有持续语音，且波形相关性低
        independent = (both_frac >= 0.35 and corr < 0.35)
        if not independent and corr >= 0.35:
            reason = f"correlation={corr:.2f} (mix)"
        elif both_frac < 0.35:
            reason = f"both_active={both_frac:.2f} (one-sided -> mix)"
        else:
            reason = f"correlation={corr:.2f}, both_active={both_frac:.2f} (binaural)"
        return {"independent": bool(independent), "corr": float(corr),
                "both_active": float(both_frac), "reason": reason}
    except Exception as e:
        return {"independent": False, "corr": 1.0, "both_active": 0.0, "reason": f"analysis failed: {e}"}


def merge_dual_lines(left_lines, right_lines):
    """把左右声道各自成行后的字幕按时间合并，不标说话人；近似重复行自动去重。"""
    items = [(dict(ln), 0) for ln in left_lines] + [(dict(ln), 1) for ln in right_lines]
    items.sort(key=lambda x: (x[0]["start"], x[1], x[0]["end"]))
    merged = []
    dup = 0
    for ln, _ch in items:
        if ln["end"] <= ln["start"]:
            ln["end"] = round(ln["start"] + 0.2, 3)
        text = (ln.get("text") or "").strip()
        if not text:
            continue
        is_dup = False
        for prev in merged[-5:]:
            if (prev["text"].strip() == text
                    and abs(prev["start"] - ln["start"]) <= 0.35
                    and abs(prev["end"] - ln["end"]) <= 0.6):
                is_dup = True
                break
        if is_dup:
            dup += 1
            continue
        ln["text"] = text
        merged.append(ln)
    merged.sort(key=lambda x: (x["start"], x["end"]))
    return merged, dup


def transcribe_file(src, args, temp_dir, logfile=None):
    base = os.path.splitext(os.path.basename(src))[0]
    wav_path = os.path.join(temp_dir, "full.wav")
    stage_t0 = {}
    stage_last_bucket = {}
    last_ui_pct = {}
    last_ui_time = {}

    def _emit_stage_ui(key, pct, detail):
        cb = STAGE_CB
        if cb:
            try:
                cb(key, pct, detail)
            except Exception:
                pass
        # 兼容旧 PROGRESS_CB：把三段映射成总体 0~100%
        cb2 = PROGRESS_CB
        if cb2:
            try:
                idx = STAGE_KEYS.index(key)
                frac = 0.0 if pct is None else max(0.0, min(100.0, float(pct))) / 100.0
                overall = int(max(0, min(100, (idx + frac) * 100.0 / 3.0)))
                title = STAGE_TITLES[key]
                txt = title if pct is None else f"{title} {int(round(float(pct)))}%"
                cb2(overall, txt)
            except Exception:
                pass

    def report_stage(key, pct, detail="", log_progress=True):
        """三段各自维护 0~100% 进度：日志按 10% 一档，GUI 独立进度条。
        pct=None 表示该阶段无法获知精确进度（供 GUI 做不确定动画）。"""
        title = STAGE_TITLES[key]
        first = key not in stage_t0
        if first:
            stage_t0[key] = time.time()
            stage_last_bucket[key] = 0
            if log_progress:
                log(T(f"[{title}] 开始" + (f"（{detail}）" if detail else ""),
                      f"[{title}] Start" + (f" ({detail})" if detail else "")), logfile)
        if pct is None:
            _emit_stage_ui(key, None, detail)
            return
        pct = max(0.0, min(100.0, float(pct)))
        now = time.time()
        emit = (first or pct >= 100.0
                or pct - last_ui_pct.get(key, -101.0) >= 1.0
                or now - last_ui_time.get(key, 0.0) >= 0.5)
        if emit:
            last_ui_pct[key] = pct
            last_ui_time[key] = now
            _emit_stage_ui(key, pct, detail)
        if log_progress:
            bucket = 100 if pct >= 100.0 else int(pct // 10) * 10
            if bucket >= 10 and bucket > stage_last_bucket.get(key, 0):
                stage_last_bucket[key] = bucket
                if bucket < 100:
                    log(T(f"[{title}] 进度约 {bucket}%", f"[{title}] Progress ~{bucket}%"), logfile)
                else:
                    dt = time.time() - stage_t0.get(key, now)
                    suffix = (f"（{detail}）" if detail else "") if IS_ZH else (f" ({detail})" if detail else "")
                    log(T(f"[{title}] 完成，用时 {dt:.1f}s{suffix}", f"[{title}] Done in {dt:.1f}s{suffix}"), logfile)

    def _reset_stage(key):
        stage_t0.pop(key, None)
        stage_last_bucket.pop(key, 0)
        last_ui_pct.pop(key, None)
        last_ui_time.pop(key, 0.0)

    log(T(f"解码音频: {src}", f"Decoding audio: {src}"), logfile)
    report_stage("decode", 0)

    def _decode_prog(p):
        if p is None:
            report_stage("decode", None, T("ffmpeg 正在解码", "ffmpeg decoding"), log_progress=False)
        else:
            # 99% 是 ffmpeg 收尾/随后读取 WAV，不在日志里强行凑出“90%”
            report_stage("decode", p, log_progress=(p < 99.0))

    stereo_requested = bool(getattr(args, "stereo_split", False))
    src_channels = probe_audio_channels(src) if stereo_requested else 1
    dual_requested = stereo_requested and (src_channels is None or src_channels >= 2)
    if stereo_requested:
        if src_channels == 1:
            log(T("双耳分轨：源音频为单声道，自动按普通单声道识别",
                  "Binaural split: source audio is mono; using normal mono recognition"), logfile)
        elif src_channels and src_channels >= 2:
            log(T(f"双耳分轨：检测到 {src_channels} 声道，先解码左右声道做相关性分析",
                  f"Binaural split: detected {src_channels} channels; decoding L/R for correlation analysis first"), logfile)
        else:
            log(T("双耳分轨：未能确认源音频声道数，按双声道解码尝试",
                  "Binaural split: could not confirm channel count; trying stereo decoding"), logfile)
    fix_info = decode_to_wav(src, wav_path, progress_cb=_decode_prog,
                             channels=2 if dual_requested else 1)
    if fix_info:
        if fix_info.get("mode") == "rate":
            log(T(f"检测到源文件音频采样率标记异常，已按 {float(fix_info['value']):.2f}Hz 校正时间轴（避免字幕逐渐偏晚）",
                  f"Source audio sample-rate flag is invalid; timeline corrected using {float(fix_info['value']):.2f} Hz (prevents subtitles from drifting late)"), logfile)
        else:
            log(T(f"检测到音频解码长度与容器时长不符（约放大 {float(fix_info['value']):.3f} 倍），已自动校正时间轴",
                  f"Decoded audio length does not match container duration (stretched about {float(fix_info['value']):.3f}x); timeline corrected automatically"), logfile)

    with wave.open(wav_path, "rb") as w:
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
        nch = w.getnchannels()
    try:
        np = _numpy()
    except Exception:
        np = None
    if dual_requested and (nch < 2 or np is None):
        if np is None:
            log(T("双耳分轨：缺少 numpy，回退左右平均混音识别",
                  "Binaural split: numpy is unavailable; falling back to L/R average mix"), logfile)
        else:
            log(T("双耳分轨：解码结果不是双声道，回退单声道识别",
                  "Binaural split: decoded audio is not stereo; falling back to mono recognition"), logfile)
        dual_requested = False

    voiceprint = getattr(args, "focus_voiceprint", None)

    if dual_requested:
        arr = np.frombuffer(raw, dtype="<i2").reshape(-1, 2)
        left = arr[:, 0].astype(np.int16, copy=True)
        right = arr[:, 1].astype(np.int16, copy=True)
        total_sec = len(left) / float(sr)
        log(T(f"时长 {total_sec:.1f}s，开始双耳相关性分析...",
              f"Duration {total_sec:.1f}s; starting binaural correlation analysis..."), logfile)
        report_stage("decode", 100, T(f"时长 {total_sec:.1f}s", f"Duration {total_sec:.1f}s"))
        info = analyze_stereo_binaural(left, right, sr)
        log(T(f"双耳分析：L/R 相关性={info['corr']:.3f}，双声道同时活跃={info['both_active'] * 100:.0f}% → {info['reason']}",
              f"Binaural analysis: L/R correlation={info['corr']:.3f}, both active={info['both_active'] * 100:.0f}% → {info['reason']}"), logfile)
        if info["independent"]:
            log(T("双耳分轨：判定为独立双耳语音，左右声道分别识别后合并输出",
                  "Binaural split: independent binaural speech detected; recognizing L and R separately and merging the output"), logfile)
            streams = [
                (T("左声道", "Left channel"), left, left.astype("<i2").tobytes(), "L"),
                (T("右声道", "Right channel"), right, right.astype("<i2").tobytes(), "R"),
            ]
        else:
            log(T("双耳分轨：判定为普通立体声/混音，自动按左右平均混音识别",
                  "Binaural split: regular stereo/mix detected; using L/R average mix"), logfile)
            mix = ((left.astype(np.int32) + right.astype(np.int32)) // 2).astype(np.int16)
            streams = [("", mix, mix.astype("<i2").tobytes(), "")]
    else:
        samples = array.array("h")
        samples.frombytes(raw)
        if np is not None:
            samples_np = np.frombuffer(raw, dtype=np.int16).copy()
        else:
            samples_np = samples
        total_sec = len(samples_np) / float(sr)
        log(T(f"时长 {total_sec:.1f}s，开始切分/识别...",
              f"Duration {total_sec:.1f}s; starting segmentation / recognition..."), logfile)
        report_stage("decode", 100, T(f"时长 {total_sec:.1f}s", f"Duration {total_sec:.1f}s"))
        streams = [("", samples_np, raw, "")]

    if voiceprint:
        src_txt = T("手动参考", "Manual reference")
        log(T(f"已启用说话人 Focus（ReDimNet2-B6，{src_txt}），识别时跟随参考声纹",
              f"Speaker Focus enabled (ReDimNet2-B6, {src_txt}); recognition follows the reference voiceprint"), logfile)

    def _recognize_stream(samples_np, raw_bytes, tag="", subdir=""):
        tag_prefix = f"{tag} " if tag else ""
        stream_dir = temp_dir
        if subdir:
            stream_dir = os.path.join(temp_dir, subdir)
            os.makedirs(stream_dir, exist_ok=True)
        _reset_stage("vad")
        report_stage("vad", 0, T(f"{tag_prefix}检测语音并切段", f"{tag_prefix}Detecting speech and splitting").strip())
        vad_wav_path = wav_path
        if subdir and (args.vad or "").lower() == "silero":
            vad_wav_path = os.path.join(stream_dir, "stream.wav")
            seg_full = array.array("h")
            seg_full.frombytes(raw_bytes)
            write_wav(vad_wav_path, seg_full, sr)

        def _vad_prog(pct, detail=""):
            d = f"{tag_prefix}{detail}".strip() if detail else tag
            report_stage("vad", pct, d)

        chunks = build_chunks(samples_np, sr, args, vad_wav_path, logfile, progress_cb=_vad_prog)
        log(T(f"{tag_prefix}切分为 {len(chunks)} 段 (方式: {args.vad})",
              f"{tag_prefix}Split into {len(chunks)} segment(s) (mode: {args.vad})"), logfile)

        chunk_wavs = []
        chunk_offsets = []
        chunk_durs = []
        n_chunks = max(1, len(chunks))
        for i, (a, b) in enumerate(chunks):
            cw = os.path.join(stream_dir, f"c{i:04d}.wav")
            seg = array.array("h")
            seg.frombytes(raw_bytes[2 * a:2 * b])
            write_wav(cw, seg, sr)
            chunk_wavs.append(cw)
            chunk_offsets.append(a / sr)
            chunk_durs.append((b - a) / sr)
            report_stage("vad", 90.0 + 9.5 * (i + 1) / n_chunks,
                         T(f"{tag_prefix}写分段 {i + 1}/{n_chunks}", f"{tag_prefix}Writing segment {i + 1}/{n_chunks}").strip())
        report_stage("vad", 100, T(f"{tag_prefix}共 {len(chunk_wavs)} 段", f"{tag_prefix}{len(chunk_wavs)} segment(s)").strip())
        if not chunk_wavs:
            return []

        log(T(f"{tag_prefix}片段数 {len(chunk_wavs)}，调用 Haas-ja-v1.5 ({args.device})...",
              f"{tag_prefix}{len(chunk_wavs)} segment(s); calling Haas-ja-v1.5 ({args.device})..."), logfile)
        _reset_stage("recognize")
        report_stage("recognize", 0, T(f"{tag_prefix}0/{len(chunk_wavs)} 段", f"{tag_prefix}0/{len(chunk_wavs)} segments").strip())
        t0 = time.time()

        def _on_chunks(done, total):
            total = max(1, total)
            report_stage("recognize", min(99.0, 100.0 * done / total),
                         T(f"{tag_prefix}{done}/{total} 段", f"{tag_prefix}{done}/{total} segments").strip())

        results, err = run_speech(args.model, args.device, chunk_wavs,
                                  intended=(args.mode == "intended"),
                                  extra_args=args.speech_arg or None,
                                  progress_cb=_on_chunks,
                                  log_cb=lambda m: log(m, logfile),
                                  voiceprint=voiceprint)
        elapsed = time.time() - t0
        log(T(f"{tag_prefix}识别完成: 用时 {elapsed:.1f}s，RTFx {total_sec / max(elapsed, 1e-6):.1f}",
              f"{tag_prefix}Recognition done in {elapsed:.1f}s, RTFx {total_sec / max(elapsed, 1e-6):.1f}"), logfile)
        report_stage("recognize", 100, T(f"{tag_prefix}{len(chunk_wavs)}/{len(chunk_wavs)} 段",
                                          f"{tag_prefix}{len(chunk_wavs)}/{len(chunk_wavs)} segments").strip())

        tokens = []
        texts = []
        by_file = {os.path.normcase(os.path.abspath(r.get("file", ""))): r for r in results}
        for i, cw in enumerate(chunk_wavs):
            r = by_file.get(os.path.normcase(os.path.abspath(cw)))
            if not r:
                # 结果数量与分段一致时可按输入顺序回退（speech.exe 按输入顺序输出）
                if len(results) == len(chunk_wavs) and i < len(results):
                    r = results[i]
                else:
                    log(T(f"[警告] {tag_prefix}未找到分段识别结果: {os.path.basename(cw)}",
                          f"[Warning] {tag_prefix}No recognition result found for segment: {os.path.basename(cw)}"), logfile)
                    continue
            off = chunk_offsets[i]
            toks = r.get("tokens") or []
            if toks:
                for tk in toks:
                    t = (tk.get("text") or "")
                    if not t:
                        continue
                    tokens.append({"start": float(tk.get("start", 0)) + off,
                                   "end": float(tk.get("end", 0)) + off,
                                   "text": t})
            elif r.get("text"):
                texts.append(r["text"])
                tokens.append({"start": off, "end": off + max(0.5, chunk_durs[i]),
                               "text": r["text"]})
        for tk in tokens:
            tk["start"] = round(max(0.0, tk["start"]), 3)
            tk["end"] = round(max(tk["start"] + 0.01, tk["end"]), 3)
        tokens.sort(key=lambda x: x["start"])
        # 去掉完全重叠/乱序的 token
        fixed = []
        for tk in tokens:
            if fixed and tk["start"] < fixed[-1]["start"] - 0.2:
                continue
            fixed.append(tk)
        return fixed

    if len(streams) == 2:
        left_tokens = _recognize_stream(streams[0][1], streams[0][2], streams[0][0], streams[0][3])
        right_tokens = _recognize_stream(streams[1][1], streams[1][2], streams[1][0], streams[1][3])
        left_lines = build_lines(left_tokens, max_chars=args.max_chars)
        right_lines = build_lines(right_tokens, max_chars=args.max_chars)
        lines, dup = merge_dual_lines(left_lines, right_lines)
        log(T(f"双耳分轨合并：左声道 {len(left_lines)} 行 + 右声道 {len(right_lines)} 行 → {len(lines)} 行"
              + (f"（去重 {dup} 行）" if dup else ""),
              f"Binaural merge: left {len(left_lines)} lines + right {len(right_lines)} lines → {len(lines)} lines"
              + (f" ({dup} duplicates removed)" if dup else "")), logfile)
        all_tokens = sorted(left_tokens + right_tokens, key=lambda x: (x["start"], x["end"]))
        return all_tokens, total_sec, lines

    tokens = _recognize_stream(streams[0][1], streams[0][2])
    return tokens, total_sec, None


# ---------------------------------------------------------------- 成行
PUNCT_END = set("。！？!?…")
PUNCT_SOFT = set("、，,；;：:")

def build_lines(tokens, max_chars=30, max_duration=6.5, gap_break=1.0, soft_min_chars=5):
    lines = []
    cur = []
    cur_start = None
    cur_end = None
    for tk in tokens:
        text = tk["text"]
        if not text.strip():
            continue
        if not cur:
            cur = [tk]
            cur_start, cur_end = tk["start"], tk["end"]
            continue
        gap = tk["start"] - cur_end
        cur_text = "".join(t["text"] for t in cur)
        new_text = cur_text + text
        dur_if = tk["end"] - cur_start
        should_break = False
        if gap >= gap_break:
            should_break = True
        elif cur_end - cur_start >= max_duration:
            should_break = True
        elif len(new_text) > max_chars:
            should_break = True
        if should_break:
            lines.append({"start": cur_start, "end": max(cur_end, cur_start + 0.2), "text": cur_text.strip()})
            cur = [tk]
            cur_start, cur_end = tk["start"], tk["end"]
        else:
            cur.append(tk)
            cur_end = max(cur_end, tk["end"])
            # 句末标点且长度够了就换行
            if text and text[-1] in PUNCT_END and len(new_text) >= soft_min_chars:
                lines.append({"start": cur_start, "end": max(cur_end, cur_start + 0.2), "text": new_text.strip()})
                cur = []
                cur_start = cur_end = None
    if cur:
        cur_text = "".join(t["text"] for t in cur).strip()
        if cur_text:
            lines.append({"start": cur_start, "end": max(cur_end, cur_start + 0.2), "text": cur_text})
    for i in range(len(lines) - 1):
        if lines[i]["end"] > lines[i + 1]["start"]:
            lines[i]["end"] = max(lines[i]["start"] + 0.2, lines[i + 1]["start"] - 0.02)
    return lines


# ---------------------------------------------------------------- 输出
def fmt_srt_time(t):
    if t < 0:
        t = 0
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def fmt_lrc_time(t):
    if t < 0:
        t = 0
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    if h:
        return f"[{h:02d}:{m:02d}:{s:02d}.{cs:02d}]"
    return f"[{m:02d}:{s:02d}.{cs:02d}]"


def write_srt(path, lines):
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        for i, ln in enumerate(lines, 1):
            f.write(f"{i}\n{fmt_srt_time(ln['start'])} --> {fmt_srt_time(ln['end'])}\n{ln['text']}\n\n")


def write_lrc(path, lines, title=None):
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        if title:
            f.write(f"[ti:{title}]\n")
        f.write("[by:Haas-ja-v1.5]\n")
        for ln in lines:
            text = ln["text"].replace("\r", " ").replace("\n", " ")
            f.write(f"{fmt_lrc_time(ln['start'])}{text}\n")


def write_vtt(path, lines):
    def t(t):
        ms = int(round(max(t, 0) * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("WEBVTT\n\n")
        for ln in lines:
            f.write(f"{t(ln['start'])} --> {t(ln['end'])}\n{ln['text']}\n\n")


# ---------------------------------------------------------------- 主流程
def process_one(src, args, logfile=None):
    base = os.path.splitext(os.path.basename(src))[0]
    out_dir = args.output_dir if args.output_dir else os.path.dirname(os.path.abspath(src))
    os.makedirs(out_dir, exist_ok=True)
    formats = [x.strip().lower() for x in args.formats.split(",") if x.strip()]
    focus_specs = list(getattr(args, "focus_voiceprints", None) or [])
    focus_merge = bool(getattr(args, "focus_merge", True))
    if focus_specs and not focus_merge:
        all_targets = [os.path.join(out_dir, f"{base}_{sname}.{fmt}") for sname, _ in focus_specs for fmt in formats]
    else:
        all_targets = [os.path.join(out_dir, base + "." + fmt) for fmt in formats]
    if not args.overwrite and all_targets and all(os.path.isfile(p) and os.path.getsize(p) > 0 for p in all_targets):
        log(T(f"跳过(字幕已存在): {os.path.basename(src)}", f"Skipped (subtitle already exists): {os.path.basename(src)}"), logfile)
        return True
    temp_dir = tempfile.mkdtemp(prefix="haas_ja_")
    try:
        def _targets_for(title):
            return {fmt: os.path.join(out_dir, title + "." + fmt) for fmt in formats}

        def _write_set(title, targets, tokens, lines, speaker=None):
            for fmt in formats:
                p = targets[fmt]
                if fmt == "srt":
                    write_srt(p, lines)
                elif fmt == "lrc":
                    write_lrc(p, lines, title=title)
                elif fmt == "vtt":
                    write_vtt(p, lines)
                elif fmt == "json":
                    payload = {"file": src, "tokens": tokens, "lines": lines}
                    if speaker:
                        payload["speaker"] = speaker
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False, indent=1)

        if focus_specs:
            results = []
            n_specs = len(focus_specs)
            for si, (sname, vp) in enumerate(focus_specs, 1):
                log(T(f"Focus 角色 {si}/{n_specs}: {sname}",
                      f"Focus role {si}/{n_specs}: {sname}"), logfile)
                args.focus_voiceprint = vp
                tokens, total_sec, prebuilt_lines = transcribe_file(src, args, temp_dir, logfile)
                lines = prebuilt_lines if prebuilt_lines is not None else (
                    build_lines(tokens, max_chars=args.max_chars) if tokens else [])
                results.append((sname, tokens, lines))
                log(T(f"Focus 角色 {sname} 完成: {len(lines)} 行",
                      f"Focus role {sname} done: {len(lines)} line(s)"), logfile)
            if not any(tokens for _, tokens, _ in results):
                log(T(f"[警告] 未识别到任何文字: {os.path.basename(src)}",
                      f"[Warning] No text recognized: {os.path.basename(src)}"), logfile)
                return False
            if focus_merge:
                all_tokens = []
                for _, tokens, _ in results:
                    all_tokens.extend(tokens)
                all_tokens.sort(key=lambda x: (x["start"], x["end"]))
                candidates = []
                for _, _, lines in results:
                    candidates.extend(lines)
                candidates.sort(key=lambda x: (x["start"], x["end"]))
                merged_lines, dup = [], 0
                for ln in candidates:
                    dup_hit = False
                    for prev in merged_lines[-5:]:
                        if (prev.get("text") == ln.get("text")
                                and abs(prev["start"] - ln["start"]) <= 0.6
                                and abs(prev["end"] - ln["end"]) <= 1.2):
                            dup_hit = True
                            break
                    if dup_hit:
                        dup += 1
                    else:
                        merged_lines.append(ln)
                merged_lines.sort(key=lambda x: (x["start"], x["end"]))
                targets = _targets_for(base)
                _write_set(base, targets, all_tokens, merged_lines)
                cb = PROGRESS_CB
                if cb:
                    try:
                        cb(100, T("写入字幕完成", "Writing subtitles done"))
                    except Exception:
                        pass
                if n_specs > 1:
                    log(T(f"Focus 多角色合轨完成: {n_specs} 个角色 → {len(merged_lines)} 行"
                          + (f"（去重 {dup} 行）" if dup else ""),
                          f"Focus multi-role merge done: {n_specs} roles → {len(merged_lines)} lines"
                          + (f" ({dup} duplicates removed)" if dup else "")), logfile)
                log(T("字幕/歌词写入完成", "Subtitle / lyrics written"), logfile)
                log(T(f"完成: {os.path.basename(src)} -> {', '.join(os.path.basename(p) for p in targets.values())} ({len(merged_lines)} 行)",
                      f"Done: {os.path.basename(src)} -> {', '.join(os.path.basename(p) for p in targets.values())} ({len(merged_lines)} lines)"), logfile)
                return True
            written, total_lines = 0, 0
            out_names = []
            for sname, tokens, lines in results:
                if not tokens:
                    log(T(f"[警告] Focus 角色 {sname} 未识别到文字，跳过该角色",
                          f"[Warning] Focus role {sname} recognized no text; skipping this role"), logfile)
                    continue
                title = f"{base}_{sname}"
                targets = _targets_for(title)
                _write_set(title, targets, tokens, lines, speaker=sname)
                written += 1
                total_lines += len(lines)
                out_names.extend(os.path.basename(p) for p in targets.values())
            if written == 0:
                log(T(f"[警告] 未识别到任何文字: {os.path.basename(src)}",
                      f"[Warning] No text recognized: {os.path.basename(src)}"), logfile)
                return False
            cb = PROGRESS_CB
            if cb:
                try:
                    cb(100, T("写入字幕完成", "Writing subtitles done"))
                except Exception:
                    pass
            log(T(f"Focus 分轨字幕/歌词写入完成（{written} 个角色）",
                  f"Focus split-track files written ({written} role(s))"), logfile)
            log(T(f"完成: {os.path.basename(src)} -> {', '.join(out_names)} ({total_lines} 行)",
                  f"Done: {os.path.basename(src)} -> {', '.join(out_names)} ({total_lines} lines)"), logfile)
            return True

        targets = _targets_for(base)
        tokens, total_sec, prebuilt_lines = transcribe_file(src, args, temp_dir, logfile)
        if not tokens:
            log(T(f"[警告] 未识别到任何文字: {os.path.basename(src)}", f"[Warning] No text recognized: {os.path.basename(src)}"), logfile)
            return False
        lines = prebuilt_lines if prebuilt_lines is not None else build_lines(tokens, max_chars=args.max_chars)
        _write_set(base, targets, tokens, lines)
        cb = PROGRESS_CB
        if cb:
            try:
                cb(100, T("写入字幕完成", "Writing subtitles done"))
            except Exception:
                pass
        log(T("字幕/歌词写入完成", "Subtitle / lyrics written"), logfile)
        log(T(f"完成: {os.path.basename(src)} -> {', '.join(os.path.basename(p) for p in targets.values())} ({len(lines)} 行)",
              f"Done: {os.path.basename(src)} -> {', '.join(os.path.basename(p) for p in targets.values())} ({len(lines)} lines)"), logfile)
        return True
    except Exception as e:
        log(T(f"[错误] {os.path.basename(src)}: {e}", f"[Error] {os.path.basename(src)}: {e}"), logfile)
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=T("Haas-ja-v1.5 日语音频/视频 -> SRT/LRC 字幕歌词",
                                              "Haas-ja-v1.5 Japanese audio/video -> SRT/LRC subtitles & lyrics"))
    ap.add_argument("inputs", nargs="*", help=T("音频/视频文件或文件夹", "Audio/video files or folders"))
    ap.add_argument("--model", default=None, help=T("模型 gguf 路径(留空按 --quant 选择)", "Model gguf path (empty = choose by --quant)"))
    ap.add_argument("--quant", default="q8_0", choices=list(MODEL_PRESETS.keys()),
                    help=T("模型精度: q8_0(默认,快)", "Model quantization: q8_0 (default, fast)"))
    ap.add_argument("--device", default=None, help=T("speech.cpp 设备 ID（默认自动读取 speech.exe devices：优先 Vulkan/GPU，否则 CPU）",
                                                     "speech.cpp device ID (default: read speech.exe devices; prefers Vulkan/GPU, falls back to CPU)"))
    ap.add_argument("--mode", default="verbatim", choices=["verbatim", "intended"],
                    help=T("verbatim=原话(含语气词) intended=整理后的意思", "verbatim = original wording (with fillers); intended = cleaned-up meaning"))
    ap.add_argument("--formats", default="srt,lrc", help=T("输出格式, 逗号分隔: srt,lrc,vtt,json", "Output formats, comma-separated: srt,lrc,vtt,json"))
    ap.add_argument("--output-dir", default=None, help=T("输出目录（默认源文件同目录）", "Output folder (default: next to source)"))
    ap.add_argument("--overwrite", action="store_true", help=T("覆盖已有字幕", "Overwrite existing subtitles"))
    ap.add_argument("--chunk", type=float, default=DEFAULT_CHUNK_SEC, help=T(f"每段目标秒数(默认 {DEFAULT_CHUNK_SEC}，来自 {DEFAULTS_CONFIG_NAME})",
                                                                            f"Target seconds per segment (default {DEFAULT_CHUNK_SEC}, from {DEFAULTS_CONFIG_NAME})"))
    ap.add_argument("--vad", default="whisper", choices=["whisper", "energy", "silero", "none"],
                    help=T("切段方式: whisper=Whisper-VAD ASMR(默认), energy=能量切段, silero=Silero-VAD v6.3, none=整段",
                           "Segmentation: whisper=Whisper-VAD ASMR (default), energy, silero=Silero-VAD v6.3, none=whole clip"))
    ap.add_argument("--vad-threshold", type=float, default=None,
                    help=T(f"VAD 阈值（不填时读取 {DEFAULTS_CONFIG_NAME} 的默认值）", f"VAD threshold (default from {DEFAULTS_CONFIG_NAME})"))
    ap.add_argument("--vad-min-speech", type=int, default=None,
                    help=T(f"VAD 最短语音(ms)（不填时读取 {DEFAULTS_CONFIG_NAME} 的默认值）", f"VAD min speech (ms) (default from {DEFAULTS_CONFIG_NAME})"))
    ap.add_argument("--vad-min-silence", type=int, default=None,
                    help=T(f"VAD 最短静音(ms)（不填时读取 {DEFAULTS_CONFIG_NAME} 的默认值）", f"VAD min silence (ms) (default from {DEFAULTS_CONFIG_NAME})"))
    ap.add_argument("--vad-pad", type=int, default=None,
                    help=T(f"VAD 语音前后补边(ms)（不填时读取 {DEFAULTS_CONFIG_NAME} 的默认值）", f"VAD speech padding (ms) (default from {DEFAULTS_CONFIG_NAME})"))
    ap.add_argument("--vad-threads", type=int, default=0, help=T("Whisper-VAD ONNX 线程数(0=默认)", "Whisper-VAD ONNX threads (0=default)"))
    ap.add_argument("--focus-ref", action="append", default=[],
                    help=T("启用说话人 Focus（ReDimNet2-B6），可重复传入多个参考音频，每个参考音频对应一个角色（每个 0.5～60 秒干净独白）",
                           "Enable Speaker Focus (ReDimNet2-B6); repeat to pass multiple reference clips, one role per clip (0.5–60 s clean monologue each)"))
    ap.add_argument("--focus-split", action="store_true", default=False,
                    help=T("Focus 多角色时按角色分别输出字幕/歌词（默认合并为一条轨）",
                           "With multiple Focus roles, write a separate subtitle/lyrics track per role (default: merge into one track)"))
    ap.add_argument("--stereo-split", action="store_true", default=False,
                    help=T("双耳分轨识别：先做左右声道相关性分析，判为独立双耳语音才分轨分别识别，最后合并输出",
                           "Binaural split: analyze L/R correlation, separate recognition only for independent binaural speech, then merge output"))
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help=T(f"单行字幕最大字符数(默认 {DEFAULT_MAX_CHARS}，来自 {DEFAULTS_CONFIG_NAME})",
                                                                              f"Max chars per subtitle line (default {DEFAULT_MAX_CHARS}, from {DEFAULTS_CONFIG_NAME})"))
    ap.add_argument("--log-file", default=None, help=T("日志文件路径", "Log file path"))
    ap.add_argument("--speech-arg", action="append", default=[], help=T("透传给 speech asr 的额外参数", "Extra arguments passed to speech asr"))
    args = ap.parse_args()
    if not args.device:
        args.device = default_speech_device()
    for _w in DEFAULTS_CONFIG_WARNINGS:
        print(T(f"[警告] {_w}", f"[Warning] {_w}"), file=sys.stderr)
    _vd = VAD_DEFAULTS.get(args.vad, {})
    if args.vad_threshold is None:
        args.vad_threshold = float(_vd.get("threshold", 0.5))
    if args.vad_min_speech is None:
        args.vad_min_speech = int(_vd.get("min_speech", 300))
    if args.vad_min_silence is None:
        args.vad_min_silence = int(_vd.get("min_silence", 100))
    if args.vad_pad is None:
        args.vad_pad = int(_vd.get("pad", 200))
    if not args.model:
        args.model = MODEL_PRESETS[args.quant]

    if not os.path.isfile(SPEECH_EXE):
        print(T(f"找不到 {SPEECH_EXE}", f"Not found: {SPEECH_EXE}"))
        sys.exit(1)
    if not os.path.isfile(args.model):
        print(T(f"找不到模型 {args.model}", f"Model not found: {args.model}"))
        sys.exit(1)

    args.focus_voiceprints = None
    args.focus_voiceprint = None
    args.focus_merge = not bool(getattr(args, "focus_split", False))
    focus_refs = list(args.focus_ref or [])
    if focus_refs:
        try:
            names = focus_speaker_names(focus_refs)
            specs = []
            for idx, (sname, ref) in enumerate(zip(names, focus_refs), 1):
                log(T(f"准备 Focus 角色 {idx}/{len(focus_refs)}：{sname}",
                      f"Preparing Focus role {idx}/{len(focus_refs)}: {sname}"),
                    args.log_file)
                vp = ensure_focus_voiceprint(
                    ref, args.model, log_cb=lambda m: log(m, args.log_file), device=args.device)
                specs.append((sname, vp))
            args.focus_voiceprints = specs
        except Exception as e:
            print(T(f"[错误] {e}", f"[Error] {e}"))
            sys.exit(1)

    files = collect_inputs(args.inputs)
    if not files:
        print(T("未提供输入文件。用法: 把音频/视频拖到批处理文件上，或 python haas_transcribe.py 文件...",
                "No input files. Usage: drag audio/video onto the launcher, or run: python haas_transcribe.py FILE..."))
        sys.exit(2)
    ok = fail = 0
    for src in files:
        if process_one(src, args, args.log_file):
            ok += 1
        else:
            fail += 1
    print(T(f"\n全部完成: 成功 {ok} 个, 失败 {fail} 个", f"\nAll done: {ok} succeeded, {fail} failed"))
    sys.exit(0 if fail == 0 else 1)


if __name__ == "__main__":
    main()