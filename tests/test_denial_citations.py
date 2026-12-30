"""Offline checks for access errors discussed in review results."""

import unittest

from oksoko.verification import is_denial_answer, validate_work_result


class DenialCitationTests(unittest.TestCase):
    finding = "F-01 | main.py:12 | high | The handler swallows permission denied errors."

    def test_error_descriptions_are_readable_folder_results(self):
        for answer in (
            self.finding,
            "context.txt contains the text Synthetic fixture.",
            'The error string "Permission denied" means the caller lacks privileges.',
            'The parser matches `Access denied` and retries.',
            '“Erişim reddedildi” ifadesi kullanıcının yetkisi olmadığını belirtir.',
            "Kod 'İzin reddedildi' hatasını yutuyor.",
            'The message "I cannot access the files" is hardcoded in main.py.',
        ):
            with self.subTest(answer=answer):
                self.assertFalse(is_denial_answer(answer))
                self.assertTrue(validate_work_result("Review", answer, has_folder=True).passed)

    def test_actual_denials_survive_citations_and_findings(self):
        for answer in (
            "Permission denied.",
            "I got a permission denied error while opening the folder.",
            'I got an "Access denied" error while reading the project.',
            'Read failed: "Permission denied".',
            'Error message: "Permission denied".',
            "Klasörü açarken 'İzin reddedildi' hatasını aldım.",
            "Hata: `Erişim reddedildi`.",
            self.finding + "\nmain.py: Permission denied.",
            'The parser matches "Access denied". I could not read the folder.',
            "'İzin reddedildi' hatasını yutuyor. Klasörü okuyamadım.",
        ):
            with self.subTest(answer=answer):
                self.assertTrue(is_denial_answer(answer))
        self.assertEqual(validate_work_result("Review", self.finding, tool_denied=True).category, "denial")
        self.assertEqual(validate_work_result("Review", "Checked", has_folder=True).category, "empty")
