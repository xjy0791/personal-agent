"""新闻源解析：RSS 2.0 / Atom（XML 解析失败时退回正则提取）、Hugging Face Daily Papers JSON，以及 URL 规范化、日期解析、关键词匹配。

只做解析，不访问网络，便于测试。XML 用 defusedxml 解析，防止恶意 XML（实体炸弹等）。
"""

from __future__ import annotations

import hashlib
import html
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from defusedxml import ElementTree as SafeET

from app.utils import TZ_CN

TRACKING_PARAMS = {"spm", "ref", "ref_src", "fbclid", "gclid", "from", "source", "utm"}


# ---------------------------------------------------------------- 文本与链接
def clean_text(text: str | None, limit: int | None = None) -> str:
    if not text:
        return ""
    s = text.replace("<![CDATA[", "").replace("]]>", "")
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(html.unescape(s))
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def normalize_url(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def item_id(url: str) -> str:
    return hashlib.sha1(normalize_url(url).encode("utf-8")).hexdigest()[:12]


def title_key(title: str) -> str:
    """用于判断标题近似：小写，去掉标点和空白（保留中日韩文字）。"""
    return re.sub(r"[\W_]+", "", title.lower())


# ---------------------------------------------------------------- 日期
_LOOSE_DT = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([+-]\d{2}:?\d{2}|Z)?")


def parse_date(text: str | None) -> datetime | None:
    """解析 RSS / Atom / 国内站点常见的日期写法，返回带时区的时间；没有时区的按北京时间处理。"""
    if not text:
        return None
    s = text.strip()
    try:
        dt = parsedate_to_datetime(s)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (TypeError, ValueError, IndexError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ_CN)
    except ValueError:
        pass
    m = _LOOSE_DT.search(s)
    if not m:
        return None
    y, mo, d, h, mi, sec, tz = m.groups()
    iso = f"{y}-{int(mo):02d}-{int(d):02d}T{int(h):02d}:{mi}:{sec or '00'}"
    if tz and tz != "Z":
        tz = tz if ":" in tz else tz[:3] + ":" + tz[3:]
        iso += tz
    elif tz == "Z":
        iso += "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ_CN)


# ---------------------------------------------------------------- RSS / Atom
def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


_FIELDS = ("title", "description", "summary", "content", "encoded", "pubdate", "published", "updated", "date", "guid", "id")


def _from_record(rec: dict[str, str]) -> dict[str, Any] | None:
    url = (rec.get("link") or "").strip()
    if not url.startswith("http"):
        guid = (rec.get("guid") or rec.get("id") or "").strip()
        url = guid if guid.startswith("http") else ""
    title = clean_text(rec.get("title"))
    if not url or not title:
        return None
    summary = clean_text(rec.get("description") or rec.get("summary") or rec.get("encoded") or rec.get("content"), 1500)
    dt = parse_date(rec.get("pubdate") or rec.get("published") or rec.get("updated") or rec.get("date"))
    return {
        "id": item_id(url),
        "url": url,
        "title": title,
        "summary": summary,
        "published": dt.astimezone(UTC).isoformat(timespec="seconds") if dt else None,
    }


def _parse_xml(content: bytes) -> list[dict[str, Any]]:
    root = SafeET.fromstring(content)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        rec: dict[str, str] = {}
        for child in el:
            name = _local(child.tag)
            if name == "link":
                href = child.attrib.get("href")
                rel = child.attrib.get("rel", "alternate")
                if href and rel == "alternate":
                    rec.setdefault("link", href)
                elif (child.text or "").strip():
                    rec.setdefault("link", child.text.strip())
            elif name in _FIELDS:
                rec.setdefault(name, "".join(child.itertext()))
        item = _from_record(rec)
        if item:
            items.append(item)
    return items


_BLOCK_RE = re.compile(r"<(item|entry)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)


def _regex_tag(block: str, name: str) -> str | None:
    m = re.search(rf"<{name}\b[^>]*>(.*?)</{name}\s*>", block, re.S | re.I)
    return m.group(1) if m else None


def _parse_regex(text: str) -> list[dict[str, Any]]:
    """XML 不合法时（常见于未转义的 &）的兜底解析。"""
    items = []
    for _, block in _BLOCK_RE.findall(text):
        rec: dict[str, str] = {}
        href = re.search(r"<link\b[^>]*href=[\"']([^\"']+)[\"']", block, re.I)
        link = href.group(1) if href else _regex_tag(block, "link")
        if link:
            rec["link"] = clean_text(link)
        for name, tag in (("title", "title"), ("description", "description"), ("summary", "summary"),
                          ("encoded", "content:encoded"), ("content", "content"), ("pubdate", "pubDate"),
                          ("published", "published"), ("updated", "updated"), ("date", "dc:date"), ("guid", "guid")):
            value = _regex_tag(block, tag)
            if value is not None:
                rec.setdefault(name, value)
        item = _from_record(rec)
        if item:
            items.append(item)
    return items


def parse_feed(content: bytes) -> list[dict[str, Any]]:
    try:
        items = _parse_xml(content)
        if items:
            return items
    except Exception:  # noqa: BLE001 - 不合法的 XML 走正则兜底
        pass
    return _parse_regex(content.decode("utf-8", errors="replace"))


# ---------------------------------------------------------------- JSON 源
def parse_hf_papers(data: Any) -> list[dict[str, Any]]:
    items = []
    for entry in data if isinstance(data, list) else []:
        paper = entry.get("paper") or {}
        pid = paper.get("id") or entry.get("id")
        title = clean_text(paper.get("title") or entry.get("title"))
        if not pid or not title:
            continue
        url = f"https://huggingface.co/papers/{pid}"
        dt = parse_date(entry.get("publishedAt") or paper.get("publishedAt"))
        items.append({
            "id": item_id(url),
            "url": url,
            "title": title,
            "summary": clean_text(paper.get("summary") or entry.get("summary"), 1500),
            "published": dt.astimezone(UTC).isoformat(timespec="seconds") if dt else None,
            "popularity": paper.get("upvotes") or 0,
        })
    return items


def hn_item_to_news(item: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(item, dict) or item.get("type") != "story" or not item.get("title") or item.get("dead"):
        return None
    url = item.get("url") or f"https://news.ycombinator.com/item?id={item.get('id')}"
    ts = item.get("time")
    return {
        "id": item_id(url),
        "url": url,
        "title": clean_text(item["title"]),
        "summary": "",
        "published": datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds") if ts else None,
        "popularity": item.get("score") or 0,
        "discussion": f"https://news.ycombinator.com/item?id={item.get('id')}",
    }


# ---------------------------------------------------------------- 关键词
def compile_keywords(words: list[str]) -> list[re.Pattern[str]]:
    """英文词按整词匹配（避免 “AI” 命中 “said”，允许复数 agents/LLMs），中文按子串匹配；都不区分大小写。"""
    out = []
    for w in words:
        w = str(w).strip()
        if not w:
            continue
        if re.fullmatch(r"[A-Za-z0-9.+\- ]+", w):
            out.append(re.compile(rf"(?<![A-Za-z]){re.escape(w)}(?:s|es)?(?![A-Za-z])", re.I))
        else:
            out.append(re.compile(re.escape(w), re.I))
    return out


def keyword_hits(text: str, patterns: list[re.Pattern[str]]) -> int:
    return sum(1 for p in patterns if p.search(text))
