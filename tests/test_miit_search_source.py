import json
import time
import unittest

from event_radar.sources.base import SourceConfig
from event_radar.sources.miit_search import MiitSearchAdapter


def _row(title, url, ts_ms):
    return {"groupData": [{"data": {"title": title, "url": url, "publishtime": str(ts_ms), "columnname": "通知"}}]}


class MiitSearchTests(unittest.TestCase):
    def _run(self, payload, **extra):
        cfg = SourceConfig(
            id="gov_cn:miit", type="miit_search", enabled=True,
            url="https://www.miit.gov.cn/search-front-server/api/search/info", extra=extra,
        )
        seen = {}

        def fetch(url, headers, body, timeout):
            seen["url"] = url
            return json.dumps(payload).encode()

        return MiitSearchAdapter(cfg, http_fetch=fetch).fetch(), seen["url"]

    def test_parse_age_and_filters(self):
        now = int(time.time() * 1000)
        old = now - 90 * 86400 * 1000
        payload = {"success": True, "data": {"searchResult": {"dataResults": [
            _row("关于推进算力基础设施高质量发展的通知", "/zwgk/zcwj/art/2026/art_1.html", now),
            _row("很久以前的旧通知", "/zwgk/zcwj/art/2025/art_2.html", old),
            _row("工业和信息化部干部任命公示", "/zwgk/zcwj/art/2026/art_3.html", now),
        ]}}}
        items, url = self._run(payload, max_age_days=30, exclude_keywords=["任命"])
        self.assertEqual([i.title for i in items], ["关于推进算力基础设施高质量发展的通知"])
        self.assertEqual(items[0].url, "https://www.miit.gov.cn/zwgk/zcwj/art/2026/art_1.html")
        self.assertTrue(items[0].published_at.endswith("+08:00"))
        self.assertIn("cateid=51", url)

    def test_api_error_raises(self):
        with self.assertRaises(RuntimeError):
            self._run({"success": False, "message": "分类id不可为空"})


if __name__ == "__main__":
    unittest.main()
