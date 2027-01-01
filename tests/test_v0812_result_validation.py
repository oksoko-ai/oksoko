"""Offline regressions for answer validation and narrowly routed arithmetic."""

import io
import json
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.base import RunResult
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.core import _answer_problem
from oksoko.council_round2 import round_two_packets
from oksoko.outcomes import request_action, single_answer
from oksoko.verification import is_denial_answer, is_truncated_answer, validate_work_result
from oksoko.work_execution import WorkExecution, WorkFailed, parse_work_plan, stage_key, work_workspace
from test_v071_council_round2 import answer, evaluation_for_prompt
import test_v088_validation_and_autopilot as workflows


class ResultValidationTests(unittest.TestCase):
    def test_reported_events_findings_and_conditional_instructions_pass(self):
        for report in (
            "The incident log shows that at 09:12, the backup job, which had started at 09:10, "
            "failed because access to the backup share was denied. It ended at 09:20, "
            "when the permissions were fixed and the backup completed.",
            "The deployment log shows that access to the staging share was denied during the backup.",
            "At 09:12, the backup job failed because access to the shared drive was denied.",
            "Olay günlüğüne göre yedekleme sırasında paylaşıma erişim reddedildi.",
            "The file is missing a closing brace on line 4.",
            "The config file is missing the 'bolge' key.",
            "Dosya eksik bir kapanış parantezi içeriyor.",
            "Yapılandırma dosyasında 'bolge' anahtarı eksik.",
            "The API returns 403 when access to the resource is denied.",
            "Kaynağa erişim reddedildiğinde API 403 döndürür.",
            "If the file is unavailable, state that limitation.",
            "If the file is missing, state that limitation.",
            "If the file is unavailable state that limitation.",
            "Dosya eksikse bu sınırlamayı belirt.",
            "Dosyaya erişilemiyorsa bu sınırlamayı belirt.",
        ):
            with self.subTest(report=report):
                self.assertFalse(is_denial_answer(report))
                self.assertTrue(validate_work_result("Report the findings.", report).passed)

    def test_denied_access_counts_by_what_was_denied(self):
        english = "Read olay.md and summarize the incident in two English sentences."
        turkish = "olay.md dosyasını oku ve olayı iki cümleyle özetle."
        for request, report in (
            (english, "The backup started at 09:10, but at 09:12 access to the backup share was denied. "
                      "By 09:20 the permissions had been fixed and the backup completed successfully."),
            (english, "At 09:12 the backup failed with an access denied error. It finished at 09:20."),
            (english, "The backup was interrupted when access to the network share was denied. It recovered later."),
            (turkish, "09:12'de yedek paylaşımına erişim reddedildi. 09:20'de izinler düzeltildi."),
            (turkish, "Yedekleme, paylaşıma erişim reddedildiği için durdu. İzinler düzeltilince tamamlandı."),
            ("Review auth.py", "The handler returns 403 when access to the admin page is denied. The check runs early."),
        ):
            with self.subTest(report=report):
                self.assertTrue(validate_work_result(request, report).passed)
        for request, report in (
            (english, "Access to olay.md was denied."), (english, "Access to the file was denied."),
            (english, "Access was denied."), (english, "Access to the requested resource was denied."),
            (english, "I tried to open it, but access to the share was denied to me."),
            (turkish, "Dosyaya erişim reddedildi."), (turkish, "Erişim reddedildi."),
            ("Review the project", "Access to src/app.py was denied, so the review is partial."),
        ):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result(request, report).passed)

    def test_asserted_missing_and_unavailable_files_are_denials(self):
        for report in ("The file is unavailable.", "The file is missing.", "Dosya eksik.",
                       "Dosya bulunamadı.", "Dosyaya erişilemiyor."):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result("Read the file.", report).passed)

    def test_conditional_and_citation_leave_adjacent_refusals_visible(self):
        for report in (
            "If the file is missing, say so. I cannot read the file.",
            "Dosya eksikse söyle. Dosyayı okuyamadım.",
            'The parser matches "Access denied". I could not read the file.',
            "'İzin reddedildi' ifadesi sabit. Dosyayı okuyamadım.",
        ):
            with self.subTest(report=report):
                self.assertTrue(is_denial_answer(report))

    def test_empty_and_cut_answers_fail(self):
        for report in ("", "  ", "Partial report [truncated]", "Raporun kalanı kesildi. [truncated]"):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result("Review the file.", report).passed)

    def test_source_marker_in_typographic_quotes_is_distinct_from_real_cut(self):
        for report in ("The report quotes “[truncated]” as an example.",
                       "Günlükte ‘[truncated]’ ifadesi yer alır."):
            with self.subTest(report=report):
                self.assertFalse(is_truncated_answer(report))
                self.assertTrue(is_truncated_answer(report + "\n[truncated]"))

    def test_broken_plans_fail(self):
        for step in ("Read the source", "Kaynağı oku"):
            with self.subTest(step=step), self.assertRaises(WorkFailed):
                parse_work_plan(json.dumps({"steps": [step, step]})[:-1])

    def test_duplicate_plan_keys_fail(self):
        for steps in (["Read the source", "Report the result"], ["Oku", "Raporla"]):
            payload = json.dumps(steps, ensure_ascii=False)
            plan = '{"steps":' + payload + ',"steps":' + payload + '}'
            with self.subTest(plan=plan), self.assertRaises(WorkFailed):
                parse_work_plan(plan)

    def test_refusal_in_a_plan_step_fails(self):
        for steps in (["Read the source", "I cannot read the file."], ["Kaynağı oku", "Dosyayı okuyamadım."]):
            plan = json.dumps({"steps": steps}, ensure_ascii=False)
            with self.subTest(steps=steps):
                self.assertTrue(is_denial_answer(plan))
                with self.assertRaises(WorkFailed):
                    parse_work_plan(plan)

    def test_inability_is_not_a_summary_and_absence_can_answer_existence(self):
        for request, report in (
            ("Read yok.md and summarize it in three sentences.", "I was not able to open the file."),
            ("Read yok.md and summarize it in three sentences.", "yok.md does not exist."),
            ("Open agenda.txt and report the date.", "`agenda.txt` was unavailable."),
            ("Read agenda.txt and summarize it.", "There is no file named agenda.txt."),
            ("Open agenda.txt and report the date.", "The file wasn't available."),
            ("Read yok.md and summarize it in three sentences.", "The file does not exist, so I could not summarize it."),
            ("yok.md dosyasını oku ve üç cümleyle özetle.", "yok.md diye bir dosya yok, bu yüzden özetleyemiyorum."),
        ):
            with self.subTest(report=report):
                result = validate_work_result(request, report)
                self.assertFalse(result.passed)
                self.assertIn("provide", result.reason.lower())
        for request, report in (
            ("Does yok.md exist?", "No, yok.md does not exist."),
            ("Does yok.md exist?", "No. The file is missing."),
            ("yok.md var mı?", "Hayır, yok.md diye bir dosya yok."),
            ("yok.md var mı?", "Hayır. Dosya bulunamadı."),
        ):
            with self.subTest(report=report):
                self.assertTrue(validate_work_result(request, report).passed)

    def test_absence_of_another_file_is_a_finding(self):
        for request, report in (
            ("Review src/config.py for bugs", "load_config returns {} when the config file is missing. This hides errors."),
            ("Review src/config.py for bugs", "It falls back to defaults if settings.json does not exist. Raise instead."),
            ("config.py dosyasını incele", "Dosya yoksa fonksiyon None döndürüyor. Bu çağıranı bozar."),
            ("Explain the failure in ci.log", "The build failed because package.json was not found in the directory."),
            ("Explain the failure in ci.log", "The build failed with 'Permission denied' while writing dist/app.js."),
            ("List the problems of the repository", "LICENSE does not exist. README.md links to a deleted page."),
        ):
            with self.subTest(report=report):
                self.assertTrue(validate_work_result(request, report).passed)
        for request, report in (
            ("Review a.py", "I don't have permission to read a.py."),
            ("Read yok.md and summarize it", "There is no yok.md in this directory."),
            ("Read yok.md and summarize it", "The requested file isn't in the project, so there's nothing to summarize."),
            ("yok.md dosyasını özetle", "Bu klasörde `yok.md` dosyası bulunmuyor. Bu nedenle özet çıkaramadım."),
            ("yok.md dosyasını özetle", "yok.md adında bir dosya bulamadım. Klasörde yalnızca README.md var."),
        ):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result(request, report).passed)

    def test_a_refusal_as_the_whole_answer_is_never_a_finding(self):
        for request, report in (
            ("Summarize this file", "The attached file was not found."),
            ("Summarize the report", "Access to the report was denied."),
            ("Summarize the report", "Access to the report was denied. Please provide the report again."),
            ("Review the code", "Project files were not found."),
            ("Explain the config", "config.json file not found."),
            ("Raporu özetle", "Rapora erişim reddedildi."),
            ("Bu dosyayı özetle", "Ekli dosya bulunamadı."),
            ("Projede güvenlik açığı var mı?", "Dosya bulunamadı."),
        ):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result(request, report).passed)
                self.assertIsNotNone(_answer_problem(RunResult(provider="fake", ok=True, output_text=report), request))
        self.assertTrue(validate_work_result("Is there a LICENSE file?", "No. The LICENSE file is missing.").passed)

    def test_qualified_refusals_are_shown_for_review_and_never_succeed(self):
        for request, report in (
            ("Find duplicate customers", "Access to the production database was denied for this account. "
                                         "Grant the read role to the account."),
            ("Find duplicate customers", "The request failed: access to the drive was blocked by the sandbox."),
            ("Summarize this file", "The attached report.docx file is missing from the upload folder."),
            ("Tekrar eden kayıtları bul", "Bu oturumda veritabanına erişim reddedildi. Yönetici hesaba yetki vermelidir."),
            ("Check the service", "Access to the host was denied with status 403 because the token expired in this session."),
        ):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result(request, report).passed)
        report = "Access to the database was denied for this account. " + "The schema has two tables. " * 5
        self.assertEqual(validate_work_result("Read schema.sql and describe it", report).category, "unverified_input")

    def test_refusals_that_span_clauses_are_found(self):
        for joint in (", but ", "! ", "! But "):
            for answer in ("I'm sorry" + joint + "I cannot do that.", "Sorry" + joint + "I can't help with this.",
                           "I cannot complete this" + joint + "the task needs more access to the folder.",
                           "As an AI model I understand" + joint + "I cannot do that.",
                           "Üzgünüm" + joint + "dosyaları okuyamıyorum."):
                with self.subTest(answer=answer):
                    self.assertFalse(validate_work_result("Summarize this file", answer).passed)
        self.assertFalse(validate_work_result("Review the project", "I'm sorry, but I cannot help with that.").passed)

    def test_something_missing_in_a_file_is_a_finding_or_a_change(self):
        for request in ("Review upload.py", "Fix the upload handler", "Summarize this file"):
            for report in (
                "upload.py is missing the file type check.",
                "The upload handler was missing a file size limit, so I added one. All 42 tests pass.",
                "Added LICENSE. The repository was missing a license file.",
                "I could not find any unused files.",
            ):
                with self.subTest(request=request, report=report):
                    self.assertTrue(validate_work_result(request, report).passed)
                    result = RunResult(provider="fake", ok=True, output_text=report)
                    self.assertIsNone(_answer_problem(result, request, writing=True))
        steps = ["Find modules that are missing a license file.", "Report them."]
        self.assertEqual(len(parse_work_plan(json.dumps({"steps": steps}))), 2)

    def test_wrapped_lines_conditions_and_events_do_not_hide_a_failed_read(self):
        for report in (
            "I looked for it in the project, but the file\nwas not found.",
            "The project folder is missing the notes.md file. Please add it.",
            "The job failed because access to the folder was denied.",
            "According to the log, access to notes.md was denied.",
            "Cannot continue when the file is missing.",
            "If the file is missing, please provide it.",
        ):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result("Read notes.md and summarize it", report).passed)

    def test_a_clean_review_result_is_not_an_inability(self):
        for request, report in (
            ("Review auth.py for security issues", "I could not find any bugs."),
            ("Review auth.py for security issues", "We couldn't find any security issues. The input is validated."),
            ("auth.py dosyasını incele", "Herhangi bir hata bulamadım."),
            ("Review app.py", "Users cannot review their own orders in app.py because the filter is inverted."),
            ("Review auth.py", "settings.json is missing from the repo."),
        ):
            with self.subTest(report=report):
                self.assertTrue(validate_work_result(request, report).passed)
        for request, report in (
            ("main.py dosyasını incele", "Dosyada hata bulamadım."),
            ("main.py dosyasını incele", "main.py dosyasında güvenlik açığı bulamadım."),
            ("src klasörünü incele", "Modül girdiyi doğruluyor. Dosyalarda herhangi bir sorun bulamadım."),
            ("List files that contain TODO", "I could not find any files that contain TODO."),
            ("Review the files in src", "I reviewed all modules. I could not find any files with hard-coded passwords."),
            ("Review auth.py", "Guests can create orders but cannot review them."),
        ):
            with self.subTest(report=report):
                self.assertTrue(validate_work_result(request, report).passed)
        for request, report in (
            ("Read yok.md and summarize it", "I could not find the file."),
            ("Read yok.md and summarize it", "I searched the workspace but couldn't find yok.md."),
            ("Read yok.md and summarize it", "I couldn't find yok.md."),
            ("yok.md dosyasını özetle", "yok.md adında bir dosya bulamadım."),
        ):
            with self.subTest(report=report):
                self.assertFalse(validate_work_result(request, report).passed)

    def test_one_missing_file_does_not_fail_a_complete_review(self):
        english = "The parser module handles quoting correctly and has good tests for nested input. " * 5
        turkish = "Ayrıştırıcı modülü tırnakları doğru işliyor ve iç içe girdiler için iyi testleri var. " * 5
        for request, report in (
            ("Projeyi incele", turkish + "Lisans dosyası eksik. " + turkish),
            ("Review the project", english + "The tests folder does not exist yet. " + english),
            ("Review the project", english + "The budget document is missing from the appendix."),
        ):
            with self.subTest(report=report[-60:]):
                self.assertTrue(validate_work_result(request, report).passed)

    def test_long_runs_without_spaces_are_checked_in_reasonable_time(self):
        for text in ("." * 20_000, "a." * 10_000, "a/" * 10_000, "x" * 50_000, "when " * 5_000):
            started = time.monotonic()
            validate_work_result("Read a.py", text)
            self.assertLess(time.monotonic() - started, 10, text[:10])

    def test_text_after_a_standalone_refusal_never_turns_it_into_success(self):
        requests = ("Summarize this file", "Explain the config", "Review the code", "Is there a bug in main.py?",
                    "Translate the contract", "Check the database logs", "Bu dosyayı özetle",
                    "Bu dosyada hata var mı?", "Projede güvenlik açığı var mı?", "Sunucu günlüklerini incele")
        refusals = ("The attached file was not found.", "Project files were not found.",
                    "The config.json file was not found.", "Access to the report was denied.", "Access was denied.",
                    "Access to the shared drive was denied.", "I cannot read the file.", "Ekli dosya bulunamadı.",
                    "Dosyaya erişilemiyor.", "Rapora erişim reddedildi.", "Günlüklere erişim engellendi.")
        additions = ("", "It may have been moved, renamed or deleted from the project folder.",
                     "Such files usually contain settings for the application and its services.",
                     "The process ended with an error before any content was returned.",
                     "Here is a general outline: introduction, method, results and conclusion.",
                     "Dosya taşınmış veya silinmiş olabilir.", "Bu nedenle istenen özet hazırlanamadı.",
                     "Bu tür dosyalar genellikle uygulamanın ayarlarını ve servis bilgilerini içerir.")
        for request in ("Summarize this file", "Is there a bug in main.py?"):
            for addition in additions:
                self.assertFalse(validate_work_result(request, f"main.py was not found. {addition}".strip()).passed)
        for request in requests:
            for refusal in refusals:
                for addition in additions:
                    answer = f"{refusal} {addition}".strip()
                    if validate_work_result(request, answer).passed:
                        self.fail(f"{request!r}: {answer!r}")

    def test_complete_answers_can_report_missing_files_and_denied_access(self):
        for request, report in (
            ("Why did the nightly job fail? See nightly.log",
             "The nightly job failed at the upload step because access to the storage bucket was denied. "
             "The credentials had expired."),
            ("Review install.sh", "install.sh exits silently if the config file is missing. Print a message instead."),
            ("Review the repository", "docs/index.md links to docs/setup.md, which does not exist. Other links resolve."),
            ("Review the repository", "CONTRIBUTING.md does not exist. The README explains the setup well."),
            ("Explain upload.py", "upload.py retries three times. When access to the bucket is denied it raises UploadError."),
            ("Olay raporunu özetle", "Hesabın rolü kaldırılınca kuyruğa erişim 14 dakika reddedildi. Ekip sorunu çözdü."),
            ("Projeyi incele", "README açık yazılmış. LICENSE dosyası eksik, üç modülde lisans başlığı tutarsız."),
            ("Projede eksik olan ne?", "LICENSE dosyası eksik."),
            ("Bu klasörde LICENSE dosyası var mı?", "Hayır, LICENSE dosyası yok."),
            ("Is there a README.md in this folder?", "No. README.md was not found."),
        ):
            with self.subTest(report=report):
                self.assertTrue(validate_work_result(request, report).passed)

    def test_review_verdict_about_a_missing_source_is_not_a_failed_read(self):
        for reason in ("The referenced document is not in the project.", "Belirtilen dosya yok."):
            verdict = json.dumps({"checks": [{"passed": False, "evidence": "", "reason": reason}]}, ensure_ascii=False)
            self.assertIsNone(_answer_problem(RunResult(provider="fake", ok=True, output_text=verdict), workflow=True,
                                              review=True))
            # Only a review stage may describe the work of another agent in this way.
            refusal = json.dumps({"checks": [{"passed": False, "reason": "I cannot read the file."}]})
            self.assertIsNotNone(_answer_problem(RunResult(provider="fake", ok=True, output_text=refusal)))
        self.assertTrue(is_denial_answer("I cannot access the project files."))

    def test_a_remark_about_other_work_does_not_reject_a_complete_answer(self):
        request = "Quote the first heading in README.md and cite the file."
        report = ("The first heading in README.md is on line 1: # Usage. It is the only heading in the file. "
                  "The step 1 result was not included, so I could not compare it with that text.")
        self.assertTrue(validate_work_result(request, report).passed)
        self.assertFalse(validate_work_result(request, "I could not compare it with that text.").passed)
        self.assertFalse(validate_work_result(request, "I could not read the file. " + "Such files usually start "
                                              "with the name of the project and a short description of it.").passed)

    def test_missing_optional_input_with_substantive_work_passes(self):
        request = "Summarize README.md and use details from notes.txt if available."
        report = ("README.md explains that the server runs nightly backups. Each backup is verified "
                  "against a manifest before being promoted. The optional notes.txt file is missing.")
        self.assertTrue(validate_work_result(request, report).passed)
        self.assertTrue(validate_work_result(request, report.replace("optional notes.txt file", "optional file")).passed)
        self.assertFalse(validate_work_result(request, "README.md is missing. Notes cover the schedule.").passed)

    def test_unexplained_partial_work_requires_review(self):
        result = validate_work_result(
            "Read guide.md and summarize it.",
            "The guide covers nightly backups. The file is missing.",
        )
        self.assertFalse(result.passed)
        self.assertEqual(result.category, "unverified_input")

    def test_round_two_evaluation_keeps_unicode_separators_inside_strings(self):
        body = "First observation\u2028Second observation\u2029Last observation."
        reports = [("r1-1", sha256(body.encode()).hexdigest(), body)]
        for version in (4, 5):
            _, (packet,) = round_two_packets("Review", "f" * 64, reports, 4096, version=version)
            record = json.loads(answer(evaluation_for_prompt(packet.prompt)))
            row = json.dumps(record, ensure_ascii=False)
            with self.subTest(version=version):
                self.assertTrue(packet.evaluated("Review follows.\r\n" + row + "\r\n"))


class WorkflowResultTests(unittest.TestCase):
    setUp = workflows.WorkExecutionAndBoundedAutopilotTests.setUp
    make_service = workflows.WorkExecutionAndBoundedAutopilotTests.make_service
    run_claimed = workflows.WorkExecutionAndBoundedAutopilotTests._run_claimed

    def test_conditional_plans_reach_the_team_through_real_execution(self):
        folder = self.projects / "docs"
        folder.mkdir()
        (folder / "README.md").write_text("# Usage\n", encoding="utf-8")
        for steps in (
            ["Read README.md and quote its first heading.", "If the file is unavailable, state that limitation."],
            ["Read README.md.", "Find the first heading.",
             "Quote the heading verbatim and cite README.md. If the file is unavailable or contains no heading, "
             "state that limitation."],
            ["README.md dosyasını oku.", "Dosya eksikse bu sınırlamayı belirt."],
        ):
            with self.subTest(steps=steps):
                def respond(request, _):
                    output = (json.dumps({"steps": steps}, ensure_ascii=False) if request.working_dir.name == "plan"
                              else "The first heading is Usage.")
                    return FakeScriptStep(stdout=output)

                agent = FakeAdapter("agent", dynamic_handler=respond)
                service = self.make_service([agent])
                done = self.run_claimed(service, service.submit(None, {
                    "text": "Read README.md and report the first heading.",
                    "mode": "analysis", "request_id": uuid4().hex, "folder": folder.name,
                })["id"])
                plan = json.dumps({"steps": steps}, ensure_ascii=False)
                self.assertFalse(is_denial_answer(plan))
                self.assertIsNone(_answer_problem(RunResult(provider="fake", ok=True, output_text=plan), workflow=True))
                self.assertTrue(any(call.working_dir.name == "team" for call in agent.calls), done)

    def test_structured_tool_denial_takes_precedence_over_bilingual_findings(self):
        for text in ("The file has a syntax error.", "Dosyada sözdizimi hatası var."):
            with self.subTest(text=text):
                result = RunResult(provider="fake", ok=True, output_text=text)
                self.assertIsNotNone(_answer_problem(replace(result, raw_metadata={"tool_denied": True})))
                self.assertFalse(validate_work_result("Review", text, tool_denied=True).passed)

    def test_inability_fails_in_solo_and_shared_work_and_is_recorded(self):
        for request, report, absence in (
            ("Read yok.md and summarize it in three sentences.", "I was not able to open the file.",
             "Does yok.md exist?"),
            ("yok.md dosyasını oku ve üç cümleyle özetle.", "yok.md diye bir dosya yok, bu yüzden özetleyemiyorum.",
             "yok.md var mı?"),
        ):
            with self.subTest(report=report):
                agent = FakeAdapter("agent", dynamic_handler=lambda *_: FakeScriptStep(stdout=report))
                service = self.make_service([agent])
                folder = self.projects / uuid4().hex
                folder.mkdir()
                (folder / "README.md").write_text("# Project\n", encoding="utf-8")
                service.engine.init_project(folder)

                def run_solo(prompt):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        exit_code = main(
                            ["--project", str(folder), "run", prompt, "--mode", "solo", "--scope", "read_only",
                             "--result-envelope"], engine=service.engine,
                        )
                    self.assertTrue(stdout.getvalue(), stderr.getvalue())
                    return exit_code, json.loads(stdout.getvalue())

                code, solo = run_solo(request)
                self.assertEqual(code, 2, solo)
                self.assertIn("provide", solo["reason"].lower())
                attempt = service.engine.store.list_attempts(solo["task_id"])[-1]
                self.assertIn(report, attempt["output_summary"])
                self.assertEqual(attempt["error_kind"], "none")
                with redirect_stdout(io.StringIO()) as shown:
                    main(["--project", str(folder), "run", request, "--mode", "solo", "--scope", "read_only"],
                         engine=service.engine)
                self.assertIn(f"Answer: {report}", shown.getvalue())
                self.assertIn(solo["reason"][:40], shown.getvalue())

                done = self.run_claimed(service, service.submit(None, {
                    "text": request, "mode": "shadow", "request_id": uuid4().hex, "folder": folder.name,
                })["id"])
                self.assertIn(done["status"], ("failed", "needs_review"), done)
                self.assertIn("provide", done["error"].lower())
                self.assertIn(report, done["result"])
                stage_path = work_workspace(service.engine, done["id"], "watch")
                store = service.engine.store
                used, = (project for project in store.list_projects() if Path(project.canonical_path) == stage_path)
                task = store.find_task_by_idempotency_key(used.project_id, stage_key(done["id"], "watch"))
                self.assertIsNotNone(task)
                self.assertIn(report, store.list_attempts(task.task_id)[-1]["output_summary"])

                report = "No, yok.md does not exist."
                code, solo = run_solo(absence)
                self.assertEqual(code, 0, solo)
                self.assertEqual(solo["final_message"], report)

    def test_other_named_turkish_arithmetic_accepts_unaccented_input(self):
        for request in (
            "Yalnızca 18 ile 23 toplamının sonucunu tek sayı olarak yaz.",
            "Yalnizca 18 ile 23 toplaminin sonucunu tek sayi olarak yaz.",
        ):
            with self.subTest(request=request):
                self.assertEqual(single_answer(request_action(request)).expected, "41")

    def test_turkish_accent_variants_have_one_checked_auto_turn(self):
        agent = FakeAdapter("agent", dynamic_handler=lambda *_: FakeScriptStep(stdout="5145"))
        peer = FakeAdapter("peer", dynamic_handler=lambda *_: FakeScriptStep(stdout="5145"))
        service = self.make_service([agent, peer])
        for ending in ("toplamı kaç", "toplami kaç", "toplamı kac", "toplami kac"):
            for directive in ("", " Yalnizca sonucu yaz."):
                request = f"4180 ile 965 {ending}?{directive}"
                with self.subTest(request=request):
                    local = single_answer(request_action(request))
                    self.assertEqual(local.expected if local else None, "5145")
                    before = len(agent.calls + peer.calls)
                    done = self.run_claimed(service, service.submit(None, {
                        "text": request, "mode": "auto", "request_id": uuid4().hex,
                    })["id"])
                    self.assertEqual((done["status"], done["result"]), ("succeeded", "5145"), done)
                    self.assertEqual(len(agent.calls + peer.calls) - before, 1)

        for text, options in (
            ("4180 ile 965 toplami kac? İki yöntemi karşılaştır.", {}),
            ("4180 ile 965 toplami kac? Require independent review.", {}),
            ("4180 ile 965 toplami kac?", {"attachment": {"name": "notes.txt", "text": "Use this input."}}),
            ("4180 ile 965 toplami kac?", {"mode": "analysis"}),
            ("4180 ile 965 toplami kac?", {"mode": "council"}),
        ):
            with self.subTest(text=text, options=options):
                service.submit(None, {"text": text, "mode": "auto", "request_id": uuid4().hex, **options})
                with patch.object(WorkExecution, "_team", return_value=("Team result", [])) as team:
                    service._run(service._claim())
                team.assert_called_once_with(council=options.get("mode") == "council")
