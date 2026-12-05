from app.delivery import clean_url, linkify_markdown


def test_clean_url_drops_tracking_and_encodes():
    u = clean_url("https://a.com/新闻/x(1)?id=7&utm_source=rss&fbclid=z#top")
    assert u == "https://a.com/%E6%96%B0%E9%97%BB/x%281%29?id=7"
    assert " " not in u and "utm_" not in u


def test_clean_url_keeps_non_http_untouched():
    assert clean_url("javascript:alert(1)") == "javascript:alert(1)"


def test_linkify_only_bare_url_lines():
    text = "1. 标题 https://x.com/in-title\n来源 · 刚刚\nhttps://a.com/p(1)"
    out = linkify_markdown(text)
    assert out.splitlines()[0] == "1. 标题 https://x.com/in-title"
    assert out.splitlines()[2] == "[查看原文](https://a.com/p%281%29)"
