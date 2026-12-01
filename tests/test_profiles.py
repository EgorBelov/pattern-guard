import json
import tempfile
import unittest
from pathlib import Path

from moderation.profile import (
    Attention,
    Profile,
    ProfileStore,
    UnknownProfile,
    digest,
    find_stop_words,
    normalize,
)


class StopWordTests(unittest.TestCase):
    def test_normalization_folds_case_yo_and_zero_width(self):
        self.assertEqual(normalize("  ЁЛКА\u200b "), "елка")

    def test_match_is_case_and_yo_insensitive(self):
        self.assertEqual(find_stop_words("Ёлка в углу", ["елка"]), ["елка"])

    def test_exact_form_is_required_without_wildcard(self):
        self.assertEqual(find_stop_words("Ёлку уже нарядили", ["елка"]), [])

    def test_trailing_wildcard_matches_word_forms(self):
        self.assertEqual(find_stop_words("конкуренты жмут", ["конкурент*"]), ["конкурент*"])

    def test_matching_respects_word_boundaries(self):
        self.assertEqual(find_stop_words("неконкурентный рынок", ["конкурент"]), [])

    def test_phrases_are_matched_across_whitespace(self):
        self.assertEqual(find_stop_words("наш промо\tкод", ["промо код"]), ["промо код"])


class ProfileValidationTests(unittest.TestCase):
    def test_duplicate_stop_words_are_rejected_after_normalization(self):
        with self.assertRaises(ValueError):
            Profile(stop_words=["Ёлка", "елка"])

    def test_wildcard_is_allowed_only_at_the_end(self):
        with self.assertRaises(ValueError):
            Profile(stop_words=["кон*курент"])

    def test_digest_changes_with_settings(self):
        self.assertNotEqual(digest(Profile()), digest(Profile(stop_words=["конкурент"])))

    def test_default_profile_keeps_current_behaviour(self):
        store = ProfileStore()
        profile = store.resolve("default")
        self.assertTrue(profile.profile.attention.profanity)
        self.assertTrue(profile.profile.attention.spam)
        self.assertTrue(profile.profile.attention.harassment.enabled)
        self.assertFalse(profile.profile.attention.negative_intensity.enabled)


class ProfileStoreTests(unittest.TestCase):
    def test_profiles_are_loaded_from_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "blog.json").write_text(json.dumps({
                "attention": {"profanity": False},
                "stop_words": ["конкурент"],
            }), encoding="utf-8")
            store = ProfileStore.from_directory(folder)
            profile = store.resolve("blog")
            self.assertFalse(profile.profile.attention.profanity)
            self.assertEqual(profile.profile.stop_words, ["конкурент"])

    def test_missing_directory_keeps_only_the_default_profile(self):
        store = ProfileStore.from_directory(Path("does-not-exist"))
        self.assertEqual(store.resolve("default").id, "default")
        with self.assertRaises(UnknownProfile):
            store.resolve("blog")

    def test_file_can_override_the_default_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "default.json").write_text(
                json.dumps({"attention": {"profanity": False}}), encoding="utf-8",
            )
            store = ProfileStore.from_directory(folder)
            self.assertFalse(store.resolve("default").profile.attention.profanity)


if __name__ == "__main__":
    unittest.main()
