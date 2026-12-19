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
from typing import Tuple, Any

from app.core.config import OUTPUT_DIR, DEVICE

logger = logging.getLogger(__name__)
_inference_lock = threading.RLock()

_VOICE_SPEED_RATES = {
    "slow": 0.72,
    "normal": 0.85,
    "fast": 1.12,
}
# Measured native F0:
#   facebook/mms-tts-eng ~89 Hz (male)  -> male: 0.0 st, female: +5.5 st
#   facebook/mms-tts-vie ~156 Hz (mid)  -> male: -3.0 st, female: +3.5 st
_VOICE_GENDER_SEMITONES = {
    "eng_Latn": {"male": 0.0, "female": 5.5},
    "vie_Latn": {"male": -3.0, "female": 3.5},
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


def _apply_voice_gender(
    audio_data: np.ndarray,
    sampling_rate: int,
    target_lang: str,
    voice_gender: str,
) -> np.ndarray:
    lang_key = "vie_Latn" if target_lang in {"vi", "vie_Latn"} else "eng_Latn"
    semitones = _VOICE_GENDER_SEMITONES[lang_key].get(voice_gender, 0.0)
    if abs(semitones) < 1e-3 or len(audio_data) < max(512, sampling_rate // 10):
        return audio_data
    try:
        import librosa
        shifted = librosa.effects.pitch_shift(
            np.asarray(audio_data, dtype=np.float32),
            sr=sampling_rate,
            n_steps=semitones,
            n_fft=1024,
        )
        if shifted.size > 0 and np.isfinite(shifted).all():
            peak = float(np.max(np.abs(shifted)))
            if peak > 0.98:
                shifted = shifted * (0.98 / peak)
            return shifted.astype(np.float32, copy=False)
    except Exception as error:
        logger.warning("tts_gender_pitch_shift_skipped error_type=%s", type(error).__name__)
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
