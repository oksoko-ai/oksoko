"""RC9 credential coverage and performance checks using synthetic inputs."""

import json
import random
import time
import unittest
from functools import partial
from pathlib import Path
from timeit import Timer

from oksoko.security import frame_untrusted_memory, redact_data, redact_secrets, sanitize_persisted_text


FIXTURES = Path(__file__).with_name("fixtures") / "rc9"


class RedactionTests(unittest.TestCase):
    def test_redaction_coverage_matches_rc8_baseline(self):
        corpus = json.loads((FIXTURES / "redaction_corpus.json").read_text())
        for row in corpus:
            with self.subTest(row=row["name"]):
                for secret in row["absent"]:
                    self.assertNotIn(secret, row["rc8_output"])
                    self.assertNotIn(secret, redact_secrets(row["input"]))

    def test_patterns_linear_on_adversarial_inputs(self):
        rows = (
            ("hex", "0123456789abcdef"),
            ("scheme", "a0+.-abc"),
            ("PEM", "-----BEGIN RSA PRIVATE KEY-----\n"),
            ("quoted header", '"authorization": "sample '),
            ("plain header", "Authorization: something "),
            ("separator whitespace", "A" * 40 + " " * 1024 + ":" + "\t" * 1024),
        )
        for name, unit in rows:
            small_size = 64 * 1024
            large_size = 4 * small_size
            large_text = (unit * (large_size // len(unit) + 1))[:large_size]
            small_timer = Timer(partial(redact_secrets, large_text[:small_size]), timer=time.process_time)
            large_timer = Timer(partial(redact_secrets, large_text), timer=time.process_time)

            # Batch the fast cases so the smaller input uses at least 10 ms of CPU time.
            calls = 1
            while small_timer.timeit(number=calls) < 0.01:
                calls *= 2
            small_seconds = min(small_timer.repeat(repeat=3, number=calls)) / calls
            large_seconds = min(large_timer.repeat(repeat=3, number=calls)) / calls

            with self.subTest(name=name, small_seconds=small_seconds, large_seconds=large_seconds):
                self.assertLessEqual(large_seconds, 0.5)
                # A 4x input allows 8x growth with headroom for linear scaling.
                # Quadratic growth would take 16x as long.
                self.assertLessEqual(large_seconds, 8 * small_seconds)
            print(f"RC9 redaction {name}: {small_seconds:.5f}s / {large_seconds:.5f}s CPU per call")

    def test_redact_then_truncate_never_leaks_partial_secret(self):
        secret = "fixture-private-" * 8
        content = "A" * 4080 + " PASSWORD=" + secret + "\n" + "B" * 8000
        masked = sanitize_persisted_text(content)
        self.assertNotIn("fixture-", masked)
        self.assertIn("[truncated by Oksoko", masked)
        pem = "N" * 3800 + "\n-----BEGIN PRIVATE KEY-----\n" + secret * 48 + "\n-----END PRIVATE KEY-----"
        self.assertNotIn("fixture-private", frame_untrusted_memory("memory", pem))

    def test_empty_url_username_and_multiline_assignments_are_masked(self):
        for delimiter in ('"""', "'''"):
            escaped_quote = "\\" + delimiter[0]
            text = f"PASSWORD={delimiter}{escaped_quote}hidden\nsecond-secret{delimiter}\nstatus=ready"
            expected = f"PASSWORD={delimiter}[REDACTED]{delimiter}\nstatus=ready"
            with self.subTest(delimiter=delimiter):
                self.assertEqual(redact_secrets(text), expected)
                self.assertEqual(redact_secrets(expected), expected)
                self.assertEqual(redact_secrets(f"TOKEN={delimiter}one\nsecond"),
                                 f"TOKEN={delimiter}[REDACTED]")
        self.assertEqual(redact_secrets("https://:placeholder@example.invalid/path"),
                         "https://[REDACTED_USER]:[REDACTED]@example.invalid/path")
        self.assertEqual(redact_secrets("https://example.invalid:443/path"),
                         "https://example.invalid:443/path")

    def test_bare_json_header_masks_the_full_value_and_preserves_other_fields(self):
        text = '{"Authorization": Digest realm=fixture, response=sample, "ready": true, "Cookie": opaque}'
        masked = redact_secrets(text)
        self.assertEqual(json.loads(masked), {
            "Authorization": "[REDACTED]", "ready": True, "Cookie": "[REDACTED]",
        })
        self.assertEqual(redact_secrets(masked), masked)

    def test_long_sensitive_fields_and_values_remain_covered(self):
        token = "fixture-value-" * 6000
        name = "A" * 20000 + "_TOKEN_" + "x" * 20000
        out = redact_secrets(f'{{"{name}": "{token}"}}')
        self.assertEqual(json.loads(out)[name], "[REDACTED]")
        long_url = "x" * 20000 + "://user:" + token + "@example.invalid/path"
        self.assertNotIn(token, redact_secrets(long_url))
        self.assertNotIn(token, redact_secrets("-----BEGIN RSA PRIVATE KEY-----\n" + token))

    def test_audit_nonidempotent_counterexamples(self):
        samples = (
            'hf_"password": "xxxxxxxx"Authorization: [REDACTED]xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxhttps://u:p@h/]',
            '"password": "hf_xxxxxxxxxxxxxxxxxxxxxxxxxxx="Authorization: xxxxxxxxxxxxxxxxxxxxxxxxxx"password": ""password": "xxxxxxxxxxxxxxxxxxxxxxxxxx',
            'hf_"password": "Basic dXNlcjpwYXNzAIzaxxxxxxxxxxxxxxx"Authorization: xxxxxxxxxxxxxxxxxxxxxxxeyJabcdefghijk.eyJabcdefghijk.abcdefghijksk-ant-',
        )
        for sample in samples:
            safe = redact_secrets(sample)
            self.assertNotIn("xxxxxxxx", safe)
            self.assertEqual(redact_secrets(safe), safe)

    def test_authorization_context_matrix(self):
        schemes = ("Token", "Basic", "ApiKey", "Bearer", "Digest", "AWS4-HMAC-SHA256", "Custom")
        formats = (
            'curl -H "Authorization: {value}" https://example.invalid',
            "curl -H 'Authorization: {value}' https://example.invalid",
            'app --header="Proxy-Authorization: {value}" https://example.invalid',
            '{json}',
            'authorization: {value}',
            '"X-Authorization: {value}" https://example.invalid',
            "authorization: {value}\r\n folded=fixture-folded-secret",
        )
        for scheme in schemes:
            for template in formats:
                value = f"{scheme} fixture-opaque-1234"
                item = template.format(value=value, json=json.dumps({"Authorization": value, "ready": True}))
                masked = redact_secrets(item)
                self.assertNotIn("fixture-opaque-1234", masked)
                self.assertNotIn("fixture-folded-secret", masked)
                if "https://" in item:
                    self.assertIn("https://example.invalid", masked)
                if template == "{json}":
                    self.assertEqual(json.loads(masked), {"Authorization": "[REDACTED]", "ready": True})
                self.assertEqual(redact_data({"output": item})["output"], masked)
                self.assertEqual(redact_secrets(masked), masked)
        header = "'Authorization: Digest realm=\"fixture-realm\", response=\"fixture-response\"' http://example.invalid"
        self.assertEqual(redact_secrets(header), "'Authorization: [REDACTED]' http://example.invalid")
        self.assertEqual(redact_secrets("authorization_url: https://example.invalid"),
                         "authorization_url: https://example.invalid")

    def test_redaction_is_idempotent_seeded_fuzz(self):
        rand = random.Random(20261128)
        tokens = ("fixture", "data:", " \"", "' ", "x=y", "[REDACTED]", "\\", "\n", "  ")
        formats = (
            'Token="{secret}"',
            "API_KEY={secret}",
            "https://fixture:{secret}@example.invalid/path",
            "Bearer {secret}",
            "'Authorization: Custom {secret}'",
            '"Authorization": "Basic {secret}"',
            "\nProxy-Authorization: Digest response={secret}\n",
        )
        for index in range(20000):
            secret = f"fixtureopaquevalue{index:05d}"
            # Whitespace isolates the credential-bearing token from its randomized surroundings.
            left = "".join(rand.choices(tokens, k=rand.randrange(6)))
            right = "".join(rand.choices(tokens, k=rand.randrange(6)))
            source = left + " " + rand.choice(formats).format(secret=secret) + " " + right
            masked = redact_secrets(source)
            self.assertNotIn(secret, masked)
            self.assertEqual(redact_secrets(masked), masked)

    def test_fencing_counters_remain_integers(self):
        integers = {"fencing_token": 1, "new_fencing_token": 2, "expected_fencing_token": 3,
                    "parent_fencing_token": 4, "token_count": 5}
        self.assertEqual(redact_data(integers), integers)
        self.assertEqual(redact_data({"fencing_token": "fixture"}), {"fencing_token": "[REDACTED]"})
