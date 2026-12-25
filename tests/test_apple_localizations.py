import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from app_store.stores.apple import AppleAdapter, StoreError


def localization(locale, text):
    return {"id": locale, "attributes": {"locale": locale, "whatsNew": text,
            "description": locale, "keywords": locale, "supportUrl": "https://example.org"}}


class AppleLocalizationTests(unittest.TestCase):
    def setUp(self):
        self.apple = AppleAdapter({"country": "us"})
        self.current = [localization("en-US", "draft"), localization("es-ES", " ")]
        self.previous = [localization("en-US", "old"), localization("es-ES", "anterior")]
        self.notes = {"zh-CN": "简体", "zh-TW": "繁體", "en-US": "new"}

    def sync(self):
        versions = [{"id": key, "attributes": {"createdDate": date, "appStoreState": state}}
                    for key, date, state in [("draft", "03", "REJECTED"),
                                             ("older", "01", "READY_FOR_DISTRIBUTION"),
                                             ("live", "02", "READY_FOR_SALE")]]
        request = Mock(side_effect=[{"data": self.current}, {"data": versions},
                                    {"data": self.previous}, {}, {}])
        self.apple._asc_request = request
        release = SimpleNamespace(metadata={"release_notes_l10n": self.notes}, release_notes="")
        self.apple._set_version_localizations("app", "current", release)
        calls = request.call_args_list
        self.assertIn("filter[platform]=IOS", calls[1].args[1])
        self.assertIn("/live/", calls[2].args[1])
        return [(c.args[0], c.args[1], c.kwargs["body"]["data"]["attributes"]) for c in calls[3:]]

    def test_board_does_not_add_chinese_and_missing_spanish_is_filled(self):
        self.assertEqual(self.sync(), [
            ("PATCH", "/appStoreVersionLocalizations/en-US", {"whatsNew": "new"}),
            ("PATCH", "/appStoreVersionLocalizations/es-ES", {"whatsNew": "anterior"})])

    def test_keep_manual_text_without_board_notes(self):
        self.notes.clear()
        self.current[1]["attributes"]["whatsNew"] = "manual"
        self.assertEqual(self.sync(), [])

    def test_restore_missing_language_without_board_notes(self):
        self.notes.clear()
        self.current.pop()
        self.assertEqual(self.sync(), [("POST", "/appStoreVersionLocalizations",
                                       self.previous[1]["attributes"])])

    def test_no_cross_language_fallback(self):
        self.previous.pop()
        self.notes.clear()
        self.assertEqual(self.sync(), [])

    def test_failed_lookup_does_not_trigger_creation(self):
        self.apple._asc_request = Mock(side_effect=StoreError("lookup failed"))
        with self.assertRaises(StoreError):
            self.apple._set_version_localizations("app", "current", SimpleNamespace(
                metadata={}, release_notes="text"))
        self.apple._asc_request.assert_called_once()
