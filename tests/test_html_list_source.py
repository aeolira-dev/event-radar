import unittest

from event_radar.sources.base import SourceConfig
from event_radar.sources.html_list import HtmlListAdapter

PAGE = """
<li><a href="./202612/t20261201_1.html" title="关于印发《虚拟电厂参与电力市场交易工作指引》的通知" target="_blank">x</a></li>
<li><a href="/x/1/index.html">中国人民银行举行新任局处级干部宪法宣誓仪式</a><span>2026-12-04</span></li>
<li><a href="/about.html">关于我们的页面介绍</a></li>
<li><a href="/old/t20200101_9.html">很久以前的一条旧政策通知</a></li>
"""


class HtmlListTests(unittest.TestCase):
    def test_parse_filter_and_dates(self):
        cfg = SourceConfig(
            id="gov_cn:t", type="html_list", enabled=True, url="https://a.gov.cn/xxgk/tz/",
            extra={"link_pattern": r"t\d{8}_", "max_age_days": 36500, "author": "测试部"},
        )
        items = HtmlListAdapter(cfg, http_fetch=lambda *a: PAGE.encode()).fetch()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].url, "https://a.gov.cn/xxgk/tz/202612/t20261201_1.html")
        self.assertTrue(items[0].title.startswith("关于印发"))
        self.assertEqual(items[0].published_at, "2026-12-01T09:00:00+08:00")

    def test_max_age_and_keywords(self):
        cfg = SourceConfig(
            id="gov_cn:t", type="html_list", enabled=True, url="https://a.gov.cn/",
            extra={"max_age_days": 30, "exclude_keywords": ["宪法宣誓"]},
        )
        items = HtmlListAdapter(cfg, http_fetch=lambda *a: PAGE.encode()).fetch()
        self.assertFalse(any("宪法宣誓" in i.title for i in items))
        self.assertFalse(any("t20200101" in i.url for i in items))



class UrlDateTests(unittest.TestCase):
    def test_url_embedded_dates(self):
        page = (
            '<a href="/safe/2026/0929/27935.html" title="外汇领域行刑反向衔接工作指引">x</a>'
            '<a href="/art/2026/11/14/art_104_1.html" title="国家医保局关于印发药品目录的通知">y</a>'
        )
        cfg = SourceConfig(id="gov_cn:u", type="html_list", enabled=True, url="https://a.gov.cn/", extra={"max_age_days": 36500})
        items = HtmlListAdapter(cfg, http_fetch=lambda *a: page.encode()).fetch()
        self.assertEqual([i.published_at[:10] for i in items], ["2026-09-29", "2026-11-14"])


if __name__ == "__main__":
    unittest.main()
