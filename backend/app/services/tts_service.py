"""
VITS TTS service.
Model được load bởi ModelManager, service chỉ xử lý inference.
"""
import io
import logging
import os
import time
import uuid
import threading

import torch
import numpy as np
import scipy.io.wavfile
import scipy.signal
from typing import Tuple, Any

from app.core.config import OUTPUT_DIR, DEVICE

logger = logging.getLogger(__name__)
_inference_lock = threading.RLock()

_VOICE_SPEED_RATES = {
    "slow": 0.68,
    "normal": 0.92,
    "fast": 1.25,
}
# Formant-aware (pitch_ratio, formant_ratio) calibrated on the real VITS models:
#   facebook/mms-tts-eng (native male ~90-135 Hz)  -> male: (1.0, 1.0),  female: (1.85, 1.18) (~175-250 Hz)
#   facebook/mms-tts-vie (native mid  ~90-160 Hz)  -> male: (0.76, 0.88), female: (1.60, 1.17) (~155-230 Hz)
_VOICE_GENDER_PROFILES = {
    "eng_Latn": {"male": (1.0, 1.0), "female": (1.85, 1.18)},
    "vie_Latn": {"male": (0.76, 0.88), "female": (1.60, 1.17)},
}


def normalize_voice_speed(voice_speed: str | None) -> str:
    if not voice_speed:
        return "normal"
    cleaned = str(voice_speed).strip().lower()
    if cleaned not in _VOICE_SPEED_RATES:
        raise ValueError(f"Unsupported voice_speed: {voice_speed}")
    return cleaned


def normalize_voice_gender(voice_gender: str | None) -> str:
    if not voice_gender:
        return "female"
    cleaned = str(voice_gender).strip().lower()
    if cleaned not in {"male", "female"}:
        raise ValueError(f"Unsupported voice_gender: {voice_gender}")
    return cleaned


def resolve_speaking_rate(voice_speed: str | None) -> float:
    return _VOICE_SPEED_RATES[normalize_voice_speed(voice_speed)]


def _formant_pitch_shift(
    audio_data: np.ndarray,
    sampling_rate: int,
    pitch_ratio: float,
    formant_ratio: float,
) -> np.ndarray:
    """Duration-preserving pitch and formant shift using pure NumPy/SciPy STFT phase vocoder.

    Scales fundamental frequency (F0) by ``pitch_ratio`` and vocal-tract spectral
    envelope by ``formant_ratio`` without changing speech duration or relying on
    librosa/numba (fast and safe on both CPU and Google Colab).
    """
    x = np.asarray(audio_data, dtype=np.float32)
    orig_len = len(x)
    if orig_len < 512 or (abs(pitch_ratio - 1.0) < 1e-3 and abs(formant_ratio - 1.0) < 1e-3):
        return x

    n_fft = 1024
    hop = 256
    _, _, Zxx = scipy.signal.stft(x, fs=sampling_rate, nperseg=n_fft, noverlap=n_fft - hop, window="hann")
    n_bins, n_frames = Zxx.shape
    if n_frames < 2:
        return x

    stretch = float(pitch_ratio)
    time_steps = np.arange(0, n_frames - 1, 1.0 / stretch, dtype=np.float64)
    if len(time_steps) < 2:
        return x

    mag_all = np.abs(Zxx).astype(np.float64)
    phase_all = np.angle(Zxx).astype(np.float64)
    phase_acc = phase_all[:, 0].copy()
    omega = 2.0 * np.pi * hop * np.arange(n_bins, dtype=np.float64) / n_fft

    env_scale = float(formant_ratio) / float(pitch_ratio)
    freq_idx = np.arange(n_bins, dtype=np.float64)
    win = np.hanning(19)
    win /= win.sum()
    src_env_idx = np.clip(freq_idx / env_scale, 0.0, n_bins - 1.0)

    out_frames = np.empty((n_bins, len(time_steps)), dtype=np.complex64)
    for out_i, step in enumerate(time_steps):
        idx = int(step)
        frac = step - idx
        mag = (1.0 - frac) * mag_all[:, idx] + frac * mag_all[:, idx + 1]
        if abs(env_scale - 1.0) > 1e-3:
            env = np.convolve(mag, win, mode="same") + 1e-8
            warped_env = np.interp(src_env_idx, freq_idx, env, left=env[0], right=env[-1])
            mag = mag * (warped_env / env)
        out_frames[:, out_i] = (mag * np.exp(1j * phase_acc)).astype(np.complex64)
        dphase = phase_all[:, idx + 1] - phase_all[:, idx] - omega
        dphase -= 2.0 * np.pi * np.round(dphase / (2.0 * np.pi))
        phase_acc += omega + dphase

    _, stretched = scipy.signal.istft(out_frames, fs=sampling_rate, nperseg=n_fft, noverlap=n_fft - hop, window="hann")
    x_new = np.interp(
        np.linspace(0.0, len(stretched) - 1.0, orig_len, dtype=np.float64),
        np.arange(len(stretched), dtype=np.float64),
        stretched.astype(np.float64),
    ).astype(np.float32)

    if not np.isfinite(x_new).all():
        return x
    in_rms = float(np.sqrt(np.mean(x * x)) + 1e-8)
    out_rms = float(np.sqrt(np.mean(x_new * x_new)) + 1e-8)
    if out_rms > 1e-6:
        x_new = x_new * min(2.0, in_rms / out_rms)
    peak = float(np.max(np.abs(x_new)))
    if peak > 0.98:
        x_new = x_new * (0.98 / peak)
    return x_new.astype(np.float32, copy=False)


def _apply_voice_gender(
    audio_data: np.ndarray,
    sampling_rate: int,
    target_lang: str,
    voice_gender: str,
) -> np.ndarray:
    lang_key = "vie_Latn" if target_lang in {"vi", "vie_Latn"} else "eng_Latn"
    pitch_ratio, formant_ratio = _VOICE_GENDER_PROFILES[lang_key].get(voice_gender, (1.0, 1.0))
    if (abs(pitch_ratio - 1.0) < 1e-3 and abs(formant_ratio - 1.0) < 1e-3) or len(audio_data) < max(512, sampling_rate // 10):
        return audio_data
    try:
        return _formant_pitch_shift(audio_data, sampling_rate, pitch_ratio, formant_ratio)
    except Exception:
        logger.warning("tts_gender_pitch_shift_failed", exc_info=True)
        return audio_data


def _get_tts_model(target_lang: str) -> Tuple[Any, Any]:
    """Lấy VITS model + tokenizer phù hợp với ngôn ngữ từ ModelManager."""
    from app.ai.model_manager import model_manager
    if target_lang == "vie_Latn":
        model = model_manager.tts_model_vie
        tokenizer = model_manager.tts_tokenizer_vie
    else:
        model = model_manager.tts_model_eng
        tokenizer = model_manager.tts_tokenizer_eng

    if model is None or tokenizer is None:
        raise RuntimeError("TTS model hoặc tokenizer chưa được load. Gọi ModelManager.load_all() trước.")
    return model, tokenizer


def generate_speech_bytes(
    text: str,
    target_lang: str = "eng_Latn",
    voice_speed: str = "normal",
    voice_gender: str = "female",
) -> bytes:
    """
    Tạo WAV audio bytes trên RAM (không ghi file).
    Hỗ trợ tùy chỉnh tốc độ nói (slow/normal/fast) trực tiếp qua VITS speaking_rate
    và giới tính giọng nói (male/female) qua pitch shift bảo toàn trường độ.
    """
    if not text or not text.strip():
        return b""

    resolved_speed = normalize_voice_speed(voice_speed)
    resolved_gender = normalize_voice_gender(voice_gender)
    speaking_rate = resolve_speaking_rate(resolved_speed)

    with _inference_lock:
        model, tokenizer = _get_tts_model(target_lang)
        inputs = tokenizer(text, return_tensors="pt").to(model.device)
        with torch.inference_mode():
            output = model(
                **inputs,
                speaking_rate=speaking_rate,
                noise_scale=0.667,
                noise_scale_dp=0.8,
            ).waveform
        audio_data = output.cpu().numpy().squeeze().astype(np.float32, copy=False)
        if not np.isfinite(audio_data).all():
            raise RuntimeError("TTS produced non-finite audio samples")
        sampling_rate = int(model.config.sampling_rate)

    audio_data = _apply_voice_gender(audio_data, sampling_rate, target_lang, resolved_gender)

    # Ghi vào bộ đệm RAM thay vì file
    buf = io.BytesIO()
    scipy.io.wavfile.write(buf, sampling_rate, audio_data)
    return buf.getvalue()


def generate_speech(
    text,
    output_path,
    target_lang="eng_Latn",
    voice_speed: str = "normal",
    voice_gender: str = "female",
):
    if not text:
        return {"latency": 0.0}

    start_time = time.time()

    wav_bytes = generate_speech_bytes(
        text,
        target_lang,
        voice_speed=voice_speed,
        voice_gender=voice_gender,
    )
    with open(output_path, "wb") as destination:
        destination.write(wav_bytes)

    latency = round(time.time() - start_time, 2)

    return {
        "latency": latency
    }


def synthesize_audio(text: str, target_lang: str = "eng_Latn") -> str:
    """Generate TTS audio and return the output filename."""
    filename = f"{uuid.uuid4()}.wav"
    output_path = os.path.join(OUTPUT_DIR, filename)
    generate_speech(text, output_path, target_lang=target_lang)
    return filename


def delete_audio_file(filename: str) -> None:
    """Best-effort cleanup for synthesized audio files."""
    if not filename:
        return

    file_path = os.path.join(OUTPUT_DIR, filename)
    try:
        os.remove(file_path)
    except FileNotFoundError:
        return
    except Exception:
        # Avoid raising cleanup errors in the main pipeline.
        return
