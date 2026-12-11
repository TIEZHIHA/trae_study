# -*- coding: utf-8 -*-
"""
默沙东诊疗手册采集（补语料规模）：
  python msd_crawl.py --source home --limit 400
  python msd_crawl.py --source professional --limit 300

做三件事：
  1. 从官方 sitemap 取专题页 URL，按类目轮转抽样，避免只爬到一个科室；
  2. 按 h2 分节解析（症状/诊断/治疗/并发症/预后/预防/病因/关键点），
     只保留正文，剔除参考文献与导航噪声；
  3. 全量正文写 data/corpus/msd/topics.jsonl（供 RAG 切块），
     症状/检查/预防的显式列表项写 data/inbox/msd/*.md（供图谱入库）。

约束：
  - 遵守 robots：跳过 /monograph/、/drug-names-* 等 Disallow 路径；
  - 单请求间隔默认 0.6s，失败退避重试一次，不并发；
  - 以 URL 去重，重复运行只补新页；
  - 解析不出的页记失败原因，不猜测内容。
"""
import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path

import config

SITEMAPS = {
    "home": "https://www.msdmanuals.cn/sitemaps/home-topic.xml.gz",
    "professional": "https://www.msdmanuals.cn/sitemaps/professional-topic.xml.gz",
}
SOURCE_NAMES = {"home": "默沙东诊疗手册（大众版）", "professional": "默沙东诊疗手册（专业版）"}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 MedQA-Crawler/1.0")
SKIP_CATEGORIES = {
    "children-s-health-issues", "quick-facts-children-s-health-issues",
    "special-subjects", "quick-facts-special-subjects",
    "injuries-and-poisoning", "quick-facts-injuries-and-poisoning",
    "drugs", "resources", "quick-facts-men-s-health-issues",
}
ROBOTS_DENY = ("/monograph/", "/drug-names-", "/multimedia/", "/sitecore/", "/custom/")

_SECTION_RULES = (
    (("症状", "体征", "临床表现"), "症状"),
    (("诊断", "检查", "评估"), "检查"),
    (("治疗", "处理", "管理"), "治疗"),
    (("并发症",), "并发症"),
    (("预后", "病程", "转归"), "预后"),
    (("预防",), "预防"),
    (("病因", "危险因素", "病理生理"), "病因"),
    (("关键点", "要点"), "关键点"),
    (("概述", "简介"), "简介"),
)
_NOISE = ("关于", "免责声明", "参考文献", "相关话题", "多媒体", "返回顶部", "版权所有")


def load_urls(source, cache_dir):
    """读取 sitemap；本地有缓存就不再联网。文件实际是明文 XML（后缀 .gz 会误导）。"""
    cache = Path(cache_dir) / f"{source}-topic.xml"
    if not cache.exists():
        import requests
        resp = requests.get(SITEMAPS[source], headers={"User-Agent": UA}, timeout=90)
        resp.raise_for_status()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(resp.content)
    text = cache.read_text(encoding="utf-8-sig", errors="replace")
    return re.findall(r"<loc>(.*?)</loc>", text)


def select_urls(urls, limit):
    """按一级类目轮转取样，保证科室覆盖；跳过导航页与 Disallow 路径。"""
    buckets = {}
    for url in urls:
        parts = url.split("/")
        if len(parts) < 6:
            continue
        category = parts[4]
        if category in SKIP_CATEGORIES:
            continue
        if any(x in url for x in ROBOTS_DENY):
            continue
        if url.rstrip("/").endswith(("overview", "introduction")):
            continue
        buckets.setdefault(category, []).append(url)

    picked, seen = [], set()
    queues = [sorted(v) for _, v in sorted(buckets.items())]
    while len(picked) < limit and any(queues):
        for q in queues:
            if not q or len(picked) >= limit:
                continue
            url = q.pop(0)
            if url not in seen:
                seen.add(url)
                picked.append(url)
    return picked


def _clean(text):
    text = re.sub(r"<[^>]+>", "", text or "").replace("&nbsp;", " ")
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", text).strip()


def _kind(title, name):
    bare = title.replace(name, "").lstrip("的 ")
    for keys, kind in _SECTION_RULES:
        if any(k in bare for k in keys):
            return kind, bare or title
    return "", bare


def parse_page(html, url, source):
    """返回 {name, sections, graph}；正文按 h2 分节，列表项单独留给图谱。"""
    html = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    head = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
    name = _clean(head.group(1)) if head else ""
    name = re.split(r"[（(｜|_\-]", name)[0].strip()
    if not name:
        return None, "缺少 h1 标题"

    marks = list(re.finditer(r"<h2[^>]*>(.*?)</h2>", html, re.S))
    sections, graph = [], {"symptom": [], "check": [], "prevent": []}
    for i, mark in enumerate(marks):
        title = _clean(mark.group(1))
        if not title or any(x in title for x in _NOISE):
            continue
        kind, bare = _kind(title, name)
        if not kind:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(html)
        block = html[mark.end():end]
        items, list_items, seen = [], [], set()
        for m in re.finditer(r"<(p|li)[^>]*>(.*?)</\1>", block, re.S):
            text = _clean(m.group(2))
            if len(text) < 2 or text in seen or any(x == text for x in _NOISE):
                continue
            seen.add(text)
            items.append(text)
            if m.group(1).lower() == "li":
                list_items.append(text)
        if not items:
            continue
        sections.append({"kind": kind, "title": bare, "text": "\n".join(items)})
        if kind == "症状":
            graph["symptom"].extend(list_items)
        elif kind == "检查":
            graph["check"].extend(list_items)
        elif kind == "预防":
            graph["prevent"].extend(list_items)

    if not sections:
        # 综述型页面：h2 是亚型名而非小节名，正文仍收进 RAG
        for i, mark in enumerate(marks[:8]):
            title = _clean(mark.group(1))
            if not title or any(x in title for x in _NOISE):
                continue
            end = marks[i + 1].start() if i + 1 < len(marks) else len(html)
            block = html[mark.end():end]
            items, seen = [], set()
            for m in re.finditer(r"<(p|li)[^>]*>(.*?)</\1>", block, re.S):
                text = _clean(m.group(2))
                if len(text) < 4 or text in seen:
                    continue
                seen.add(text)
                items.append(text)
            if items:
                sections.append({"kind": "简介", "title": title[:40], "text": "\n".join(items)})

    if not sections:
        return None, "未解析到有效小节"
    return {"name": name, "url": url, "source": source,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "sections": sections, "graph": graph}, ""


def _graph_items(items):
    out = []
    for x in items:
        x = x.strip(" .。·-—")
        if 2 <= len(x) <= 40 and x not in out:
            out.append(x)
    return out[:20]


def write_inbox(record, out_dir, used_names):
    graph = record["graph"]
    fields = [("症状", _graph_items(graph["symptom"])),
              ("检查", _graph_items(graph["check"])),
              ("预防", _graph_items(graph["prevent"]))]
    fields = [(t, v) for t, v in fields if v]
    if not fields or record["name"] in used_names:
        return False
    used_names.add(record["name"])
    lines = [f"# {record['name']}", "",
             f"来源: {record['source']}",
             f"来源链接: {record['url']}",
             "来源等级: B", ""]
    intro = next((s["text"] for s in record["sections"] if s["kind"] == "简介"), "")
    if intro:
        lines += [f"简介: {intro.splitlines()[0]}", ""]
    for title, values in fields:
        lines.append(f"## {title}")
        lines += [f"- {v}" for v in values]
        lines.append("")
    safe = re.sub(r'[\\/:*?"<>|]', "-", record["name"]).strip() or "未命名"
    (Path(out_dir) / f"{safe}.md").write_text("\n".join(lines).rstrip() + "\n",
                                              encoding="utf-8")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=tuple(SITEMAPS), default="home")
    ap.add_argument("--limit", type=int, default=400)
    ap.add_argument("--sleep", type=float, default=0.6)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    corpus_dir = Path(config.BASE_DIR) / "data" / "corpus" / "msd"
    inbox_dir = Path(config.BASE_DIR) / "data" / "inbox" / "msd"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    inbox_dir.mkdir(parents=True, exist_ok=True)
    jsonl = corpus_dir / "topics.jsonl"

    done = set()
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(line)["url"])
            except (ValueError, KeyError):
                continue

    urls = [u for u in select_urls(load_urls(args.source, corpus_dir / "sitemaps"), args.limit * 3)
            if u not in done][:args.limit]
    print(f"[msd] source={args.source} 待抓 {len(urls)}，已入库 {len(done)}")
    if args.dry_run:
        print("\n".join(urls[:10]))
        return 0

    from crawler import fetch_html
    used_names, ok, inbox_written, failed = set(), 0, 0, []
    started = time.time()
    with open(jsonl, "a", encoding="utf-8") as f:
        for idx, url in enumerate(urls, 1):
            html, err = fetch_html(url, timeout=20, retries=1)
            if html is None:
                failed.append({"url": url, "reason": err})
                print(f"[{idx}/{len(urls)}] FAIL {url} {err}")
                time.sleep(args.sleep)
                continue
            record, reason = parse_page(html, url, SOURCE_NAMES[args.source])
            if not record:
                failed.append({"url": url, "reason": reason})
                print(f"[{idx}/{len(urls)}] SKIP {url} {reason}")
                time.sleep(args.sleep)
                continue
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            ok += 1
            if record["name"] not in used_names and write_inbox(record, inbox_dir, used_names):
                inbox_written += 1
            if idx % 20 == 0 or idx == len(urls):
                print(f"[{idx}/{len(urls)}] ok={ok} inbox={inbox_written} "
                      f"fail={len(failed)} {time.time() - started:.0f}s")
            time.sleep(args.sleep)

    report = {"source": args.source, "requested": len(urls), "ok": ok,
              "inbox_written": inbox_written, "failed": len(failed),
              "elapsed_s": round(time.time() - started, 1),
              "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "failures": failed}
    (corpus_dir / f"report-{args.source}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[msd] 完成 ok={ok} inbox={inbox_written} fail={len(failed)} "
          f"{report['elapsed_s']}s -> {jsonl}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
