import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np

_TEST_ENV = {
    "APP_ENV": "local",
    "DATABASE_URL": "sqlite:///:memory:",
    "JWT_SECRET_KEY": "test-secret-key-phase4-tests-must-be-long-enough",
    "AUTH_REQUIRE_MFA": "false", "AUTH_REQUIRE_PRIVILEGED_MFA": "false",
}

with patch.dict(os.environ, _TEST_ENV):
    from app.services import translation_memory as tm
    from app.utils.dictionary import refine_text_rule_based
    from app.services.whisper_service import clean_stt_text, _is_hallucination
    from app.utils.text_utils import split_text_for_streaming
    from app.services.deepfilter_service import denoise_numpy, estimate_frame_snr_db
    from app.db.models import TranslationMemoryEntry, Base


class TranslationQualityTests(unittest.TestCase):
    def setUp(self):
        # Legacy compatibility tests must never read or overwrite runtime data.
        self.tm_temp = tempfile.TemporaryDirectory(prefix="tm-quality-")
        self.addCleanup(self.tm_temp.cleanup)
        for name in ("_memory", "_guest_memory", "_guest_expiry"):
            patcher = patch.object(tm, name, {})
            patcher.start()
            self.addCleanup(patcher.stop)
        tm_file_patcher = patch.object(
            tm, "_TM_FILE", str(Path(self.tm_temp.name) / "translation_memory.json")
        )
        tm_file_patcher.start()
        self.addCleanup(tm_file_patcher.stop)

    def test_tm_direction_awareness_and_isolation(self):
        owner = "test-owner-p4"
        # Add Vietnamese -> English entry
        tm.add("chúc mừng", "congratulations", client_id=owner, source_lang="vi", target_lang="en")
        # Add English -> Vietnamese entry
        tm.add("two", "hai", client_id=owner, source_lang="en", target_lang="vi")

        # Lookup with correct direction succeeds
        self.assertEqual(
            tm.lookup("chúc mừng", client_id=owner, source_lang="vi", target_lang="en"),
            "congratulations"
        )
        self.assertEqual(
            tm.lookup("chúc mừng", client_id=owner, source_lang="vie_Latn", target_lang="eng_Latn"),
            "congratulations"
        )

        # Lookup with reversed direction fails (does not return mismatched translation)
        self.assertIsNone(
            tm.lookup("chúc mừng", client_id=owner, source_lang="en", target_lang="vi")
        )
        self.assertIsNone(
            tm.lookup("two", client_id=owner, source_lang="vi", target_lang="en")
        )

        # Lookup with untagged languages still retrieves the term
        self.assertEqual(
            tm.lookup("chúc mừng", client_id=owner),
            "congratulations"
        )

        # Clean up
        tm.delete("chúc mừng", client_id=owner)
        tm.delete("two", client_id=owner)

    def test_repository_pattern_interface(self):
        repo = tm.get_tm_repository()
        self.assertIsInstance(repo, tm.ITranslationMemoryRepository)

        owner = "test-repo-owner"
        self.assertTrue(repo.add("thử nghiệm", "test", client_id=owner, source_lang="vi", target_lang="en"))
        self.assertEqual(repo.count(owner), 1)
        self.assertEqual(repo.lookup("thử nghiệm", client_id=owner, source_lang="vi", target_lang="en"), "test")
        self.assertIn("thử nghiệm", repo.get_all(owner))

        self.assertTrue(repo.delete("thử nghiệm", client_id=owner))
        self.assertEqual(repo.count(owner), 0)

    def test_fuzzy_tm_is_conservative_direction_aware_and_unambiguous(self):
        owner = "test-fuzzy-owner"
        tm.add(
            "vui lòng gửi báo cáo trước thứ sáu", "please send the report before Friday",
            client_id=owner, source_lang="vi", target_lang="en",
        )
        try:
            self.assertEqual(
                tm.lookup_fuzzy(
                    "vui lòng gửi báo cáo trươc thứ sáu", client_id=owner,
                    source_lang="vi", target_lang="en",
                ),
                "please send the report before Friday",
            )
            self.assertIsNone(tm.lookup_fuzzy(
                "vui lòng gửi báo cáo trươc thứ sáu", client_id=owner,
                source_lang="en", target_lang="vi",
            ))
            self.assertIsNone(tm.lookup_fuzzy(
                "gửi báo cáo", client_id=owner, source_lang="vi", target_lang="en",
            ))
        finally:
            tm.delete("vui lòng gửi báo cáo trước thứ sáu", client_id=owner)

    def test_fuzzy_tm_rejects_changed_number_and_negation(self):
        owner = "test-fuzzy-semantics"
        tm.add(
            "tôi đã nhận 15 đơn hàng", "I received 15 orders",
            client_id=owner, source_lang="vi", target_lang="en",
        )
        tm.add(
            "tôi không đồng ý với phương án này", "I do not agree with this plan",
            client_id=owner, source_lang="vi", target_lang="en",
        )
        try:
            self.assertIsNone(tm.lookup_fuzzy(
                "tôi đã nhận 16 đơn hàng", client_id=owner,
                source_lang="vi", target_lang="en", threshold=0.8,
            ))
            self.assertIsNone(tm.lookup_fuzzy(
                "tôi đồng ý với phương án này", client_id=owner,
                source_lang="vi", target_lang="en", threshold=0.8,
            ))
        finally:
            tm.delete("tôi đã nhận 15 đơn hàng", client_id=owner)
            tm.delete("tôi không đồng ý với phương án này", client_id=owner)

    def test_dictionary_preserves_industry_term(self):
        # "công nghiệp" must not be replaced with "công nghệ"
        phrase = "Cách mạng công nghiệp lần thứ tư"
        refined = refine_text_rule_based(phrase)
        self.assertEqual(refined, phrase)
        self.assertIn("công nghiệp", refined)

    def test_short_zoo_phrase_variants_are_corrected(self):
        variants = (
            ("Sjá þú.", "Sở thú."),
            ("Thở thú", "Sở thú"),
            ("Tờ Thu", "Sở thú"),
        )
        for variant, expected in variants:
            with self.subTest(variant=variant):
                self.assertEqual(refine_text_rule_based(variant), expected)

    def test_stt_preserves_decimal_comma(self):
        # Decimal numbers like 1,5 must keep the comma
        stt_output = clean_stt_text("Giá trị là 1,5 tỷ đồng")
        self.assertIn("1,5", stt_output)

        isolated_decimal = clean_stt_text("1,5")
        self.assertEqual(isolated_decimal, "1,5")

    def test_hallucination_preserves_legitimate_farewell(self):
        # "Hẹn gặp lại" is a legitimate conversation farewell and must not be discarded
        self.assertFalse(_is_hallucination("Hẹn gặp lại"))
        self.assertFalse(_is_hallucination("Hẹn gặp lại bạn ngày mai."))

        # Known hallucination pattern should still be flagged
        self.assertTrue(_is_hallucination("Cảm ơn các bạn đã theo dõi"))
        self.assertTrue(_is_hallucination("Nhớ like và subscribe"))

    def test_tts_chunk_bounding_on_long_unpunctuated_text(self):
        # 100 words without punctuation
        long_sentence = " ".join(["từ" for _ in range(100)])
        chunks = split_text_for_streaming(long_sentence)

        # Must split into multiple bounded chunks
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 150)
            self.assertGreaterEqual(len(chunk), 15)

        # Standard punctuated sentence preserves exact equality
        punct_text = "A synthetic first sentence. Another synthetic sentence!"
        punct_chunks = split_text_for_streaming(punct_text)
        self.assertEqual(" ".join(punct_chunks), punct_text)

    def test_deepfilter_resampling_safe_fallback(self):
        # 16kHz audio input (1 second of synthetic speech/silence)
        synthetic_16k = np.zeros(16000, dtype=np.float32)
        output = denoise_numpy(synthetic_16k, input_sr=16000)
        self.assertIsInstance(output, np.ndarray)
        self.assertEqual(len(output), 16000)

    def test_short_commands_bypass_deepfilter(self):
        command = np.linspace(-0.1, 0.1, 2 * 16000, dtype=np.float32)
        with patch("app.services.deepfilter_service._get_deepfilter",
                   side_effect=AssertionError("DeepFilter must not run for a short command")):
            output = denoise_numpy(
                command, input_sr=16000, min_duration_seconds=3.0,
            )
        self.assertIs(output, command)

    def test_clean_audio_bypasses_optional_neural_denoising(self):
        silence = np.zeros(4000, dtype=np.float32)
        speech = 0.2 * np.sin(
            2 * np.pi * 440 * np.arange(8000, dtype=np.float32) / 16000
        )
        clean = np.concatenate((silence, speech, silence))
        self.assertGreater(estimate_frame_snr_db(clean), 18.0)
        with patch("app.services.deepfilter_service._get_deepfilter",
                   side_effect=AssertionError("Clean audio must bypass DeepFilter")):
            output = denoise_numpy(clean, auto_bypass_snr_db=18.0)
        self.assertIs(output, clean)

    def test_translation_memory_entry_db_schema(self):
        table = Base.metadata.tables.get("translation_memory_entries")
        self.assertIsNotNone(table)
        cols = {c.name for c in table.columns}
        self.assertTrue({"owner_id", "source_lang", "target_lang", "source_text_normalized"}.issubset(cols))

    def test_tts_voice_speed_and_gender_controls(self):
        from app.services import tts_service

        self.assertEqual(tts_service.normalize_voice_speed("Slow"), "slow")
        self.assertEqual(tts_service.normalize_voice_speed("FAST"), "fast")
        self.assertEqual(tts_service.normalize_voice_speed(None), "normal")
        self.assertLess(tts_service.resolve_speaking_rate("slow"), tts_service.resolve_speaking_rate("normal"))
        self.assertGreater(tts_service.resolve_speaking_rate("fast"), tts_service.resolve_speaking_rate("normal"))

        self.assertEqual(tts_service.normalize_voice_gender("Male"), "male")
        self.assertEqual(tts_service.normalize_voice_gender("FEMALE"), "female")
        self.assertEqual(tts_service.normalize_voice_gender(None), "female")

        with self.assertRaises(ValueError):
            tts_service.normalize_voice_speed("turbo")
        with self.assertRaises(ValueError):
            tts_service.normalize_voice_gender("robot")

        # Formant-aware pitch shift returns finite float32 audio with bounded amplitude
        # and shifts duration-preserved pitch clearly higher for female than male.
        sr = 16000
        t = np.arange(sr, dtype=np.float32) / sr
        tone = (0.3 * np.sin(2 * np.pi * 150.0 * t)).astype(np.float32)
        shifted_female = tts_service._apply_voice_gender(tone, sr, "vie_Latn", "female")
        shifted_male = tts_service._apply_voice_gender(tone, sr, "vie_Latn", "male")
        self.assertEqual(shifted_female.dtype, np.float32)
        self.assertEqual(len(shifted_female), len(tone))
        self.assertTrue(np.isfinite(shifted_female).all())
        self.assertTrue(np.isfinite(shifted_male).all())
        self.assertLessEqual(float(np.max(np.abs(shifted_female))), 0.981)
        # Zero-crossing rate confirms female pitch is noticeably higher than male pitch.
        zcr_female = float(np.mean(np.abs(np.diff(np.signbit(shifted_female)))))
        zcr_male = float(np.mean(np.abs(np.diff(np.signbit(shifted_male)))))
        self.assertGreater(zcr_female, zcr_male * 1.5)


if __name__ == "__main__":
    unittest.main()
