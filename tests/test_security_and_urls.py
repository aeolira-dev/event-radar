"""Tests for URL canonicalization, media URL hygiene, and secret-leak guards."""

from __future__ import annotations

import unittest

from event_radar.security import (
    SecretLeakError,
    SecretLeakGuard,
    canonicalize_url,
    sanitize_media_urls,
)


class TestSecurityAndUrls(unittest.TestCase):
    def test_canonicalize_url_strips_tracking_params_and_sorts_query(self) -> None:
        raw = (
            "HTTPS://Example.COM:443/news/article/?"
            "utm_source=twitter&b=2&spm=a1.b2&ref=homepage&a=1&fbclid=xyz&from=timeline#section1"
        )
        cleaned = canonicalize_url(raw)
        self.assertEqual(cleaned, "https://example.com/news/article?a=1&b=2")

    def test_canonicalize_url_idempotent_across_tracking_variants(self) -> None:
        u1 = canonicalize_url("https://nvidianews.nvidia.com/releases/123?utm_campaign=launch&id=9")
        u2 = canonicalize_url("https://nvidianews.nvidia.com/releases/123/?id=9&ref=rss&spm=123")
        self.assertEqual(u1, u2)

    def test_sanitize_media_urls_blocks_data_uris_and_non_http(self) -> None:
        urls = [
            "https://static.cninfo.com.cn/finalpage/2026-12-09/12345.PDF?utm_source=test",
            "data:application/pdf;base64,JVBERi0xLjQK...",
            "file:///etc/passwd",
            "https://static.cninfo.com.cn/finalpage/2026-12-09/12345.PDF",
        ]
        cleaned = sanitize_media_urls(urls)
        self.assertEqual(cleaned, ["https://static.cninfo.com.cn/finalpage/2026-12-09/12345.PDF"])

    def test_secret_leak_guard_detects_patterns_and_env_values(self) -> None:
        guard = SecretLeakGuard(
            env={
                "LLM_API_KEY": "my_custom_super_secret_key_999",
                "DATA_REPO_TOKEN": "token_value_should_never_leak",
                "NORMAL_VAR": "hello",
            }
        )
        # Clean text passes
        guard.assert_clean("NVIDIA unveils GB300 AI rack architecture.", context="unit_test")

        # Env literal leak blocked
        with self.assertRaises(SecretLeakError):
            guard.assert_clean("debug dump: my_custom_super_secret_key_999", context="l0")

        # Regex credential patterns blocked
        for sample in (
            "token ghp_1234567890abcdefghijklmnop",
            "github_pat_1234567890abcdefghijklmnop",
            "key sk-abcdef1234567890xyz",
            "api_key=sk-proj-abcdef1234567890xyz",
            "sk-ant-api03-1234567890abcdefghij",
            "Authorization: Bearer abcdef1234567890xyz",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=11111111-2222-3333",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abcdef12-3456-7890",
            "https://api.telegram.org/bot12345678:AABBCCDDEEFFGGHHIIJJKKLLMM/sendMessage",
        ):
            with self.assertRaises(SecretLeakError, msg=f"Failed to block: {sample}"):
                guard.assert_clean(sample, context="notify")

        redacted = guard.redact("leaked sk-abcdef1234567890xyz and token_value_should_never_leak")
        self.assertNotIn("sk-abcdef1234567890xyz", redacted)
        self.assertNotIn("token_value_should_never_leak", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_secret_leak_guard_avoids_url_slug_and_base64_false_positives(self) -> None:
        guard = SecretLeakGuard(env={})
        safe_samples = (
            "https://www.bloomberg.com/news/articles/2026-12-09/sk-hynix-ramps-hbm4-production-capacity",
            "https://www.reuters.com/technology/sk-telecom-ai-datacenter-investment-2026-12-09/",
            "https://news.google.com/rss/articles/CBMiT2h0dHBzOi8vZXhhbXBsZS5jb20v-sk-AbCdEf1234567890GhIjKlMnOpQrStUv",
            "https://news.google.com/rss/articles/CBMiT2h0dHBz_sk-AbCdEf1234567890GhIjKlMnOpQr",
        )
        for sample in safe_samples:
            guard.assert_clean(sample, context="url_false_positive_regression")


if __name__ == "__main__":
    unittest.main()
