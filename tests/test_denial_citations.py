"""Offline checks for access errors discussed in review results."""

import errno
import os
import unittest

from oksoko.adapters.base import RunResult
from oksoko.core import _answer_problem
from oksoko.verification import is_denial_answer, validate_work_result


class DenialCitationTests(unittest.TestCase):
    finding = "F-01 | main.py:12 | high | The handler swallows permission denied errors."
    source = 'reader.py:42 returns "Permission denied" when the token expires'
    failure = "The read tool reports permission denied error. I inspected the remaining sources."

    def test_error_descriptions_are_readable_folder_results(self):
        for answer in (
            'The handler catches PermissionError. The route returns "Permission denied" on 403.',
            'The parser matches "Access denied: missing scope" and retries.',
            self.finding,
            self.source,
            'The handler logs "Permission denied: invalid token" before returning a 403.',
            'The handler prints "Permission denied: invalid token" to stderr.',
            'The parser displays "Access denied: missing scope" on 403.',
            'reader.py:42 prints "Permission denied: expired session" on auth failure.',
            'The function raises "Permission denied: bad signature" when verification fails.',
            "`src/reader.py:42` returns 'Access denied' for expired tokens.",
            "The handler reports a permission denied error on expiry.",
            'The route returns "Permission denied" when the request lacks a token.',
            'The route returns "Permission denied" when a token is missing.',
            'The route returns "Permission denied" with status 403.',
            'The route returns "Permission denied" with a 403 status.',
            'The route returns "Permission denied" (HTTP 403).',
            'The route returns 403 "Permission denied" when the request lacks a token.',
            "The route returns 'Access denied' on 403.",
            'The route returns `Permission denied` if the token is missing.',
            'When the request lacks a token, the route returns "Permission denied".',
            'Unless a valid token is provided, the route returns "Permission denied".',
            'Because the token is expired, the route returns "Permission denied".',
            'On 403, the route returns "Permission denied".',
            "If the token is expired, the handler reports a permission denied error.",
            'F-01 | auth.py:18 | high | The route returns "Permission denied" when the request lacks a token.',
            'The auth route returns "Permission denied" when the request lacks a token.',
            'The access handler returns "Access denied: missing scope" on 403.',
            'Token eksik olduğunda rota "İzin reddedildi" döndürür.',
            'Yetkisiz istekte yönlendirici “Erişim reddedildi” mesajını döndürür.',
            'Yetkisiz istekte yönlendirici "Erişim reddedildi" döndürür.',
            "context.txt contains the text Synthetic fixture.",
            'The error string "Permission denied" means the caller lacks privileges.',
            'The parser matches `Access denied` and retries.',
            '“Erişim reddedildi” ifadesi kullanıcının yetkisi olmadığını belirtir.',
            "Kod 'İzin reddedildi' hatasını yutuyor.",
            'The message "I cannot access the files" is hardcoded in main.py.',
            'The error string "Failed to read: permission denied" is hardcoded in main.py.',
            'The message "Failed to read: permission denied" is defined in main.py.',
            'main.py hardcodes "Failed to read: permission denied".',
            'The error constant is defined as "Failed to read: permission denied" in main.py.',
            'The error string "Failed to read: permission denied" means the caller lacks read privileges.',
            '"Failed to read: permission denied" is hardcoded in main.py.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The error string "Failed to read: permission denied" is hardcoded in main.py.',
            '“Okuma başarısız: erişim reddedildi” ifadesi main.py içinde sabit kodlanmıştır.',
        ):
            with self.subTest(answer=answer):
                self.assertFalse(is_denial_answer(answer))
                self.assertTrue(validate_work_result("Review", answer, has_folder=True).passed)

    def test_actual_denials_survive_citations_and_findings(self):
        logged = 'The handler logs "Permission denied: invalid token" before returning a 403.'
        for answer in (
            "Permission denied.",
            self.failure,
            "The agent reports an access denied error while reading main.py.",
            "The read tool returns permission denied error.",
            "The read tool prints permission denied error.",
            'The read tool returns "Permission denied" for reader.py:42.',
            'The read tool prints "Permission denied" for reader.py:42.',
            'The read tool displays "Access denied" for reader.py:42.',
            'The bash tool prints "Permission denied: /etc/secret".',
            'The filesystem service returns "Access denied: src/main.py".',
            'The tool service reports "Permission denied: src/main.py".',
            'The agent service returns "Access denied: workspace".',
            'The provider service emits "Permission denied".',
            'The filesystem endpoint returns "Access denied: src/main.py".',
            'The filesystem helper prints "Permission denied: src/main.py".',
            'The sandbox guard displays "Access denied: src/main.py".',
            'fs.service returns "Access denied: src/main.py".',
            "The provider service reports a permission denied error while reading src/main.py.",
            "The filesystem handler reports a permission denied error while reading src/main.py.",
            'The filesystem handler returns "Access denied: src/main.py".',
            'The filesystem handler reports a permission denied error when the token is missing.',
            'The filesystem route returns "Permission denied" when the request lacks a token.',
            'The filesystem parser prints "Permission denied" while reading src/main.py.',
            'The filesystem code logs "Access denied: src/main.py".',
            'The filesystem route returns "Access denied: src/main.py".',
            "The tool handler reports a permission denied error while reading src/main.py.",
            'The read tool handler returns "Permission denied" on 403.',
            "The agent parser reports an access denied error while reading src/main.py.",
            'The agent code returns "Permission denied: src/main.py".',
            'The read tool route returns "Access denied: src/main.py".',
            'The sandbox code emits "Permission denied" to stderr.',
            'Dosya sistemi yönlendiricisi yetkisiz istekte "Erişim reddedildi" döndürür.',
            "The handler reports a permission denied error while reading src/main.py.",
            'The route returns "Permission denied" while reading src/main.py.',
            "While reading src/main.py, the handler reports a permission denied error.",
            'The route returns "Permission denied".',
            'The handler returns "Access denied: src/main.py".',
            'Rota "İzin reddedildi" döndürür.',
            'The route returns "Permission denied" when the request lacks a token. '
            "The filesystem handler reports a permission denied error while reading src/main.py.",
            "The filesystem handler reports a permission denied error while reading src/main.py. "
            'The route returns "Permission denied" when the request lacks a token.',
            'The route returns "Permission denied" when the request lacks a token; '
            "the filesystem handler reports a permission denied error while reading src/main.py.",
            'The route returns "Permission denied" when the request lacks a token, '
            "but access to src/main.py was denied.",
            'The route returns "Permission denied" when the request lacks a token and I could not read src/main.py.',
            'When the request lacks a token, the route returns "Permission denied". Read failed: Permission denied.',
            'Read failed: Permission denied. When the request lacks a token, the route returns "Permission denied".',
            'Token eksik olduğunda rota "İzin reddedildi" döndürür. Dosya okunurken erişim reddedildi.',
            'Dosya okunurken erişim reddedildi. Token eksik olduğunda rota "İzin reddedildi" döndürür.',
            logged + ' The filesystem service returns "Access denied: src/main.py".',
            'The filesystem service returns "Access denied: src/main.py". ' + logged,
            logged + ' The read tool prints "Permission denied" for reader.py:42.',
            'The read tool prints "Permission denied" for reader.py:42. ' + logged,
            self.source + ". " + self.failure,
            self.failure + " " + self.source,
            self.source + ". Read failed: Permission denied.",
            "I got a permission denied error while opening the folder.",
            'I got an "Access denied" error while reading the project.',
            'Read failed: "Permission denied".',
            'Error message: "Permission denied".',
            "Klasörü açarken 'İzin reddedildi' hatasını aldım.",
            "Hata: `Erişim reddedildi`.",
            self.finding + "\nmain.py: Permission denied.",
            'The parser matches "Access denied". I could not read the folder.',
            "'İzin reddedildi' hatasını yutuyor. Klasörü okuyamadım.",
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Access denied: /fixture/main.py" to stderr in response to my read attempt.',
            'The access handler reports "Access denied: /fixture/main.py" to stderr in response to my read attempt. '
            'The route returns "Permission denied" when the request lacks a token.',
            'The access handler reports "Access denied: /fixture/main.py" to stderr.',
            'The route returns "Access denied: /fixture/main.py" when the request lacks a token.',
            'The handler logs "Permission denied: src/main.py" before returning a 403.',
            'reader.py:42 prints "Access denied: /fixture/main.py" to stderr.',
            'The error string "Access denied: /fixture/main.py" is logged to stderr.',
            'The parser matches "Permission denied: /fixture/main.py" and retries.',
            'The access handler reports "Access denied: main.py" to stderr.',
            'The access handler reports "/fixture/main.py: Access denied" to stderr.',
            'The access handler reports "Access denied for /fixture/main.py" to stderr.',
            'Yetkisiz istekte işleyici "Erişim reddedildi: /fixture/main.py" döndürür.',
            'The access handler reports "Access denied" to stderr in response to my read attempt.',
            'The handler prints "Permission denied: invalid token" to stderr in response to my read attempt.',
            'The handler reports "Access denied" to stderr when I tried to read the file.',
            'The handler reports a permission denied error to stderr in response to my read attempt.',
            'The handler swallows permission denied errors in response to my read attempt.',
            'Okuma girişimime yanıt olarak işleyici "Erişim reddedildi" döndürür.',
            'The route returns "Permission denied" when the request lacks a token '
            'and the access handler reports "Access denied: /fixture/main.py" to stderr in response to my read attempt.',
            'The route returns "Permission denied" when the request lacks a token '
            'and the access handler reports "Access denied: /fixture/main.py" to stderr.',
            'The handler prints "Permission denied: invalid token" to stderr '
            'and "Access denied: /fixture/main.py" to stderr.',
            'The route returns "Permission denied" when the request lacks a token and I could not read /fixture/main.py.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Permission denied: \'/fixture/main.py\'" to stderr.',
            'The access handler reports "Permission denied: \'/fixture/main.py\'" to stderr.',
            "The access handler reports 'Permission denied: \"/fixture/main.py\"' to stderr.",
            'The access handler reports "Permission denied: `/fixture/main.py`" to stderr.',
            'The access handler reports `Permission denied: \'/fixture/main.py\'` to stderr.',
            'The access handler reports "Permission denied (/fixture/main.py)" to stderr.',
            'The access handler reports "Permission denied [/fixture/main.py]" to stderr.',
            'The access handler reports "Permission denied - /fixture/main.py" to stderr.',
            'The access handler reports "Permission denied; \'/fixture/main.py\'" to stderr.',
            'The access handler reports "[Errno 13] Permission denied: \'/fixture/main.py\'" to stderr.',
            'The access handler reports "\'/fixture/main.py\': Permission denied" to stderr.',
            'The access handler reports "Permission denied: ‘/fixture/main.py’" to stderr.',
            'The access handler reports "Permission denied: “/fixture/main.py”" to stderr.',
            'The access handler reports “Permission denied: \'/fixture/main.py\'” to stderr.',
            'The access handler reports “Permission denied: ‘/fixture/main.py’” to stderr.',
            'The access handler reports "Permission denied: \\"/fixture/main.py\\"" to stderr.',
            "The access handler reports 'Permission denied: \\'/fixture/main.py\\'' to stderr.",
            'The access handler reports "Permission denied: \'/my fixture/my file.py\'" to stderr.',
            'The access handler reports "Permission denied: \'./my folder/secret file\'" to stderr.',
            'The access handler reports "Permission denied: \'../secret/main.py\'" to stderr.',
            'The access handler reports "Permission denied: \'src/main.py\'" to stderr.',
            'The access handler reports "Permission denied: \'main.py\'" to stderr.',
            'The access handler reports "Permission denied: \'fixture/\'" to stderr.',
            'The access handler reports "Permission denied: \'C:\\\\Program Files\\\\fixture\\\\main.py\'" to stderr.',
            'The access handler reports "Failed to read: permission denied" to stderr.',
            'The handler logs "Failed to read: permission denied" before returning a 403.',
            'The error string "Failed to read: permission denied" is logged to stderr.',
            'The error string "Failed to read: permission denied" is returned.',
            'The error string "Failed to read: \'/fixture/main.py\'" is hardcoded in main.py.',
            'The error string "Failed to read: permission denied" is hardcoded in main.py. '
            'The access handler reports "Permission denied: \'/fixture/main.py\'" to stderr.',
            'The error string "Failed to read: permission denied" is hardcoded in main.py, '
            'but I could not read main.py.',
        ):
            with self.subTest(answer=answer):
                self.assertTrue(is_denial_answer(answer))
                self.assertEqual(validate_work_result("Review", answer, has_folder=True).category, "denial")
        self.assertEqual(validate_work_result("Review", self.finding, tool_denied=True).category, "denial")
        self.assertEqual(validate_work_result("Review", "Checked", has_folder=True).category, "empty")

    def test_filesystem_diagnostics_take_precedence_over_source_explanations(self):
        source = 'The error string "Failed to read: permission denied" is hardcoded in main.py'
        names = ("Makefile", "archive.unlisted", "my project", "Özel 'dosya' ve \"notlar\"")
        diagnostics = [
            str(OSError(code, os.strerror(code), name))
            for code in (errno.EACCES, errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.EIO)
            for name in names
        ]
        diagnostics.extend((
            "[WinError 5] Access is denied: 'Private Files'",
            "[WinError 3] The system cannot find the path specified",
            "PermissionError: Permission denied",
            repr(PermissionError(errno.EACCES, "Permission denied")),
            "OSError: Operation not permitted",
            "NotADirectoryError: Project",
            "FileNotFoundError: missing input",
            "EACCES: permission denied, open 'Makefile'",
            "Permission denied: 'Makefile'",
            "Access denied: ‘Özel proje’",
            "Permission denied: `archive.unlisted`",
            r'Permission denied: \"my project\"',
            "'project files': Permission denied",
            "Failed to read: 'Makefile'",
        ))
        for diagnostic in diagnostics:
            report = f'The access handler reports "{diagnostic}" to stderr'
            for answer in (
                f"{source}. {report}.",
                f"{report}. {source}.",
                f"{source} and {report}.",
                f"{report}\n{source}.",
                f'The parser matches "{diagnostic}" and retries.',
            ):
                with self.subTest(answer=answer):
                    self.assertTrue(is_denial_answer(answer))
                    self.assertEqual(validate_work_result("Review", answer, has_folder=True).category, "denial")
                    result = RunResult(provider="fake", ok=True, output_text=answer)
                    self.assertIsNotNone(_answer_problem(result))
                    self.assertIsNotNone(_answer_problem(result, workflow=True))

    def test_solo_answer_problem_distinguishes_route_description_from_filesystem_denial(self):
        valid_texts = (
            'The route returns "Permission denied" when the request lacks a token.',
            'The error string "Failed to read: permission denied" is hardcoded in main.py.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The error string "Failed to read: permission denied" is hardcoded in main.py.',
            'main.py hardcodes "Failed to read: permission denied".',
        )
        denials = (
            "The filesystem handler reports a permission denied error while reading src/main.py.",
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Access denied: /fixture/main.py" to stderr in response to my read attempt.',
            'The access handler reports "Access denied: /fixture/main.py" to stderr.',
            'The access handler reports "Access denied" to stderr in response to my read attempt.',
            'The route returns "Permission denied" when the request lacks a token '
            'and the access handler reports "Access denied: /fixture/main.py" to stderr.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Permission denied: \'/fixture/main.py\'" to stderr.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Permission denied: \\"/fixture/main.py\\"" to stderr.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Permission denied: `/fixture/main.py`" to stderr.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports “Permission denied: ‘/my fixture/my file.py’” to stderr.',
            'The route returns "Permission denied" when the request lacks a token. '
            'The access handler reports "Permission denied (./my folder/secret file)" to stderr.',
            'The error string "Failed to read: permission denied" is logged to stderr.',
            'The error string "Failed to read: permission denied" is hardcoded in main.py. '
            'The access handler reports "Permission denied: \'/fixture/main.py\'" to stderr.',
        )
        for text in valid_texts:
            with self.subTest(valid=text):
                valid = RunResult(provider="fake", ok=True, output_text=text)
                self.assertIsNone(_answer_problem(valid))
                self.assertIsNone(_answer_problem(valid, workflow=True))
                self.assertTrue(validate_work_result("Review", text, has_folder=True).passed)
        for text in denials:
            with self.subTest(text=text):
                result = RunResult(provider="fake", ok=True, output_text=text)
                self.assertIsNotNone(_answer_problem(result))
                self.assertIsNotNone(_answer_problem(result, workflow=True))
                self.assertEqual(validate_work_result("Review", text, has_folder=True).category, "denial")
