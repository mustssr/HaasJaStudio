# -*- coding: utf-8 -*-
"""TransWithAI Whisper-VAD-EncDec-ASMR-onnx 封装
- 16k 单声道 float32 输入, 30s/块, 20ms/帧, 输出帧级语音概率
- 与 faster_whisper_transwithai (vad_manager.py) 完全相同的 Silero 风格后处理
"""
import os

import numpy as np

SR = 16000
FRAME_MS = 20
CHUNK_SEC = 30.0


class WhisperVadOnnx:
    def __init__(self, model_path, feature_dir=None, num_threads=None,
                 prefer_directml=True, status_cb=None):
        import onnxruntime as ort

        self._ort = ort
        self.model_path = model_path
        self._num_threads = num_threads
        self.status_cb = status_cb
        self.provider = "CPUExecutionProvider"
        self.backend = "CPU"
        self.backend_error = None
        self.session = None
        if prefer_directml:
            try:
                if "DmlExecutionProvider" in ort.get_available_providers():
                    self.session = ort.InferenceSession(
                        model_path,
                        providers=["DmlExecutionProvider", "CPUExecutionProvider"],
                        sess_options=self._new_session_options())
                    self.provider = "DmlExecutionProvider"
                    self.backend = "DirectML (GPU)"
                else:
                    self.backend_error = "当前 onnxruntime 不包含 DmlExecutionProvider"
            except Exception as e:
                self.session = None
                self.backend_error = f"DirectML 初始化失败，改用 CPU: {e}"
        if self.session is None:
            self.session = ort.InferenceSession(
                model_path, providers=["CPUExecutionProvider"],
                sess_options=self._new_session_options())
            self.provider = "CPUExecutionProvider"
            self.backend = "CPU"
        self._notify_status()
        self.input_name = self.session.get_inputs()[0].name
        self.output_names = [o.name for o in self.session.get_outputs()]
        self.frame_duration_ms = FRAME_MS
        self.chunk_samples = int(CHUNK_SEC * SR)
        self._init_mel()

    def _new_session_options(self):
        opts = self._ort.SessionOptions()
        if self._num_threads:
            opts.inter_op_num_threads = self._num_threads
            opts.intra_op_num_threads = self._num_threads
        return opts

    def _notify_status(self):
        if self.status_cb is not None:
            try:
                self.status_cb(self.backend, self.backend_error)
            except Exception:
                pass

    def _switch_to_cpu(self, reason):
        self.session = self._ort.InferenceSession(
            self.model_path, providers=["CPUExecutionProvider"],
            sess_options=self._new_session_options())
        self.provider = "CPUExecutionProvider"
        self.backend = "CPU"
        self.backend_error = reason
        self._notify_status()

    # ---------- 纯 numpy 的 Whisper 80-mel 特征提取（与 transformers WhisperFeatureExtractor 等价，免依赖 torch/transformers） ----------
    def _init_mel(self):
        np_ = np
        n_fft, n_mels, sr, n_bins = 400, 80, SR, 201
        f_sp = 200.0 / 3.0
        min_log_hz = 1000.0
        min_log_mel = 15.0
        logstep = np_.log(6.4) / 27.0

        def hz_to_mel(f):
            f = np_.asarray(f, dtype=np_.float64)
            return np_.where(f >= min_log_hz, min_log_mel + np_.log(np_.maximum(f, 1e-10) / min_log_hz) / logstep, f / f_sp)

        def mel_to_hz(m):
            m = np_.asarray(m, dtype=np_.float64)
            return np_.where(m >= min_log_mel, min_log_hz * np_.exp(logstep * (m - min_log_mel)), m * f_sp)

        mels = np_.linspace(hz_to_mel(0.0), hz_to_mel(8000.0), n_mels + 2)
        filter_freqs = mel_to_hz(mels)
        fft_freqs = np_.linspace(0.0, sr // 2, n_bins)
        slopes = filter_freqs[None, :] - fft_freqs[:, None]
        fdiff = np_.diff(filter_freqs)
        down = -slopes[:, :-2] / fdiff[:-1]
        up = slopes[:, 2:] / fdiff[1:]
        mf = np_.maximum(0.0, np_.minimum(down, up))
        enorm = 2.0 / (filter_freqs[2:n_mels + 2] - filter_freqs[:n_mels])
        mf = (mf * enorm[None, :]).astype(np_.float32)     # (201, 80)
        self.mel_filters = mf
        self.window = np_.hamming(0) if False else np_.hanning(n_fft + 1)[:-1].astype(np_.float32)  # 周期 Hann

    def _log_mel(self, chunk):
        w = np.asarray(chunk, dtype=np.float32)
        if len(w) < self.chunk_samples:
            w = np.pad(w, (0, self.chunk_samples - len(w)))
        elif len(w) > self.chunk_samples:
            w = w[:self.chunk_samples]
        # 中心 reflect 填充，分帧 hop=160
        wp = np.pad(w, (200, 200), mode="reflect")
        n_frames = 1 + (len(wp) - 400) // 160
        idx = np.arange(400)[None, :] + 160 * np.arange(n_frames)[:, None]
        frames = wp[idx] * self.window[None, :]
        spec = np.fft.rfft(frames, n=400, axis=1)
        power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)   # (n_frames, 201)
        mel = power @ self.mel_filters                                   # (n_frames, 80)
        log_spec = np.log10(np.maximum(mel, 1e-10)).astype(np.float32)
        log_spec = log_spec[:-1, :]                                     # (frames, 80) 丢弃最后一帧 -> 3000
        log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
        log_spec = (log_spec + 4.0) / 4.0
        return log_spec.T[None, :, :].astype(np.float32)                # (1, 80, 3000)

    def probs_chunk(self, chunk):
        input_features = self._log_mel(chunk)
        try:
            out = self.session.run(self.output_names, {self.input_name: input_features})
        except Exception as e:
            if self.provider != "DmlExecutionProvider":
                raise
            # DirectML 在个别驱动/模型上可能运行期失败：自动切回 CPU 并重试一次
            self._switch_to_cpu(f"DirectML 推理失败，已回退 CPU: {e}")
            out = self.session.run(self.output_names, {self.input_name: input_features})
        logits = out[0][0]
        return 1.0 / (1.0 + np.exp(-logits.astype(np.float32)))

    def audio_probs(self, audio, progress_cb=None):
        all_p = []
        n_chunks = (len(audio) + self.chunk_samples - 1) // self.chunk_samples if len(audio) else 0
        for ci, i in enumerate(range(0, len(audio), self.chunk_samples), 1):
            all_p.append(self.probs_chunk(audio[i:i + self.chunk_samples]))
            if progress_cb is not None:
                try:
                    progress_cb(ci, n_chunks)
                except Exception:
                    pass
        return np.concatenate(all_p) if all_p else np.zeros(0, np.float32)


def speech_timestamps(probs, threshold=0.5, min_speech_ms=250, min_silence_ms=100,
                      speech_pad_ms=30, max_speech_s=None, neg_threshold=None):
    """Silero 风格双阈值(VAD)后处理，返回 [{start,end}] 秒"""
    frame_ms = FRAME_MS
    min_speech_f = int(min_speech_ms / frame_ms)
    min_silence_f = int(min_silence_ms / frame_ms)
    pad_f = int(speech_pad_ms / frame_ms)
    max_f = int(max_speech_s * 1000 / frame_ms) if max_speech_s else len(probs)
    if neg_threshold is None:
        neg_threshold = max(threshold - 0.15, 0.01)

    triggered = False
    speeches = []
    cur = {}
    temp_end = 0
    for i, p in enumerate(probs):
        p = float(p)
        if p >= threshold and not triggered:
            triggered = True
            cur["start"] = i
            temp_end = 0
            continue
        if triggered and "start" in cur:
            if i - cur["start"] > max_f:
                cur["end"] = cur["start"] + max_f
                speeches.append(cur)
                cur = {}
                triggered = False
                temp_end = 0
                continue
        if p < neg_threshold and triggered:
            if not temp_end:
                temp_end = i
            if i - temp_end >= min_silence_f:
                cur["end"] = temp_end
                if cur["end"] - cur["start"] >= min_speech_f:
                    speeches.append(cur)
                cur = {}
                triggered = False
                temp_end = 0
        elif p >= threshold and temp_end:
            temp_end = 0
    if triggered and "start" in cur:
        cur["end"] = len(probs)
        if cur["end"] - cur["start"] >= min_speech_f:
            speeches.append(cur)

    for idx, s in enumerate(speeches):
        if idx == 0:
            s["start"] = max(0, s["start"] - pad_f)
        else:
            s["start"] = max(speeches[idx - 1]["end"], s["start"] - pad_f)
        if idx < len(speeches) - 1:
            s["end"] = min(speeches[idx + 1]["start"], s["end"] + pad_f)
        else:
            s["end"] = min(len(probs), s["end"] + pad_f)
    return [{"start": s["start"] * frame_ms / 1000.0, "end": s["end"] * frame_ms / 1000.0} for s in speeches]


def detect_regions(audio, model_path, threshold=0.5, min_speech_ms=250, min_silence_ms=100,
                   speech_pad_ms=30, max_speech_s=None, num_threads=None, progress_cb=None,
                   prefer_directml=True, status_cb=None):
    """audio: float32 numpy @16k；返回 [{start,end}] 秒；progress_cb(done_chunks, total_chunks) 可选"""
    vad = WhisperVadOnnx(model_path, num_threads=num_threads,
                         prefer_directml=prefer_directml, status_cb=status_cb)
    probs = vad.audio_probs(audio, progress_cb=progress_cb)
    return speech_timestamps(probs, threshold=threshold, min_speech_ms=min_speech_ms,
                             min_silence_ms=min_silence_ms, speech_pad_ms=speech_pad_ms,
                             max_speech_s=max_speech_s)


if __name__ == "__main__":
    import sys
    import time

    base = os.path.dirname(os.path.abspath(__file__))
    mp = os.path.join(base, "models", "whisper-vad", "whisper_vad.onnx")
    wav = sys.argv[1] if len(sys.argv) > 1 else None
    if wav:
        import wave
        with wave.open(wav, "rb") as w:
            raw = w.readframes(w.getnframes())
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        t = time.time()
        regs = detect_regions(audio, mp, num_threads=8)
        print(f"{len(regs)} regions in {time.time() - t:.2f}s")
        for r in regs[:40]:
            print(f"  {r['start']:.2f} - {r['end']:.2f} ({r['end'] - r['start']:.2f}s)")
        if len(regs) > 40:
            print(" ...")
        print("total speech: %.1fs / %.1fs" % (sum(r['end'] - r['start'] for r in regs), len(audio) / SR))