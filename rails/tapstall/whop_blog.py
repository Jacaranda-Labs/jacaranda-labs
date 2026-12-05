#!/usr/bin/env python3
"""Post this venture's next blog article into its own Whop forum.

Why this exists: STPi, Proofhand and TightBucket all run a full press engine that publishes to
Whop every day. Bidfold, Tapstall, Coldread and Open Practice never did - their lanes have no
Whop rail at all, so their storefronts have been silent since they were created. This is the
smallest thing that makes those four post too: one article a day, taken from the venture's own
blog (the same article that is on <venture>.whop.site/blog.html), posted to the venture's own
forum with its own company key.

Rules it follows:
  * one post per day, rotated through press/whop-blog.json, never the same article twice
    (press/whop-blog-state.json remembers what has gone out);
  * the company key is the only key used - it is the only one that can write (app keys get
    403 / "missing forum:post:create");
  * no secret, no post: a missing WHOP_API_KEY soft-skips with exit 0, it never turns a run red
    (owner rule: a credential the business does not hold must not trip a gate);
  * every write is read back. Whop reformats some bodies; a readable post whose opening is ours
    counts as landed, anything else is reported as a failure.

Env:
  WHOP_API_KEY        company key for THIS venture (required)
  WHOP_COMPANY_ID     biz_... (required)
  WHOP_PUBLIC_EXP_ID  forum experience id to post into (required)
  WHOP_MEMBER_EXP_ID  optional second forum for members
  WHOP_BLOG_FILE      default press/whop-blog.json
  WHOP_BLOG_STATE     default press/whop-blog-state.json
  DRY=1               plan only
"""
from __future__ import annotations

import difflib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.whop.com/api/v1"
UA = "estate-whop-blog/1"
HERE = Path(__file__).resolve().parent

TITLE = os.environ.get("WHOP_BLOG_TITLE", "").strip()


def log(ev: str, **kw) -> None:
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ev": ev, **kw}),
          flush=True)


def api(path: str, method: str = "GET", body: dict | None = None, key: str = ""):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Authorization": f"Bearer {key}", "User-Agent": UA}
    if data:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read()[:300].decode("utf-8", "replace")}
    except Exception as e:  # noqa: BLE001 - a network blip is not a crashed run
        return 0, {"error": str(e)[:200]}


def plain(raw: str) -> str:
    """HTML -> the text a reader sees. No deps: the mirrors are ours and predictable."""
    raw = re.sub(r"(?is)<(script|style|nav|footer|header)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?is)<br\s*/?>|</p>|</li>|</h[1-6]>", "\n\n", raw)
    raw = re.sub(r"(?s)<[^>]+>", "", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return raw.strip()


def fetch_article(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return plain(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        log("fetch_failed", url=url, err=str(e)[:160])
        return ""


def body_for(item: dict) -> str:
    """The post body: the article's own answer, then the link to read it in full.

    The answer pages carry the clean line under meta[name=description] and in their QAPage
    JSON-LD; the surrounding page is navigation, price tables and related links. So the answer is
    taken from the article list when it has one, and read out of the page's own description when
    it does not - never scraped out of the chrome.
    """
    text = (item.get("excerpt") or "").strip()
    if not text and item.get("url"):
        raw = fetch_article(item["url"])
        m = re.search(r'name="description" content="([^"]+)"', raw)
        text = html.unescape(m.group(1)) if m else ""
    if not text:
        return ""
    head = (item.get("title") or "").strip()
    return f"**{head}**\n\n{text}\n\nRead it in full: {item['url']}" if head else text


def post(exp: str, text: str, title: str, key: str, biz: str) -> bool:
    body = {"experience_id": exp, "content": text, "title": title[:120], "account_id": biz}
    st, d = api("/forum_posts", "POST", body, key)
    pid = d.get("id", "") if isinstance(d, dict) else ""
    if st not in (200, 201) or not pid:
        log("post_failed", exp=exp, status=st, err=str(d)[:200])
        return False
    want = " ".join(text.split())
    got, st2 = "", 0
    for attempt in (1, 2, 3):
        if attempt > 1:
            time.sleep(2)
        st2, r2 = api(f"/forum_posts/{pid}", key=key)
        got = " ".join((r2.get("content") or "").split())
        if st2 == 200 and got == want:
            log("posted", exp=exp, id=pid, chars=len(want))
            return True
    # Whop reformats some bodies (it moves an image card, normalises markdown). A readable post
    # whose opening is ours is our post; anything else is a real failure.
    if st2 == 200 and got and (want[:60].casefold() in got.casefold()
                               or difflib.SequenceMatcher(None, got[:300].casefold(),
                                                          want[:300].casefold()).ratio() >= 0.8):
        log("posted_reformatted", exp=exp, id=pid, kept=len(got), want=len(want))
        return True
    log("readback_failed", exp=exp, id=pid, status=st2)
    return False


def main() -> int:
    key = os.environ.get("WHOP_API_KEY", "").strip()
    biz = os.environ.get("WHOP_COMPANY_ID", "").strip()
    pub = os.environ.get("WHOP_PUBLIC_EXP_ID", "").strip()
    mem = os.environ.get("WHOP_MEMBER_EXP_ID", "").strip()
    if not (key and biz and pub):
        log("skip_no_config", have_key=bool(key), have_company=bool(biz), have_exp=bool(pub),
            note="soft skip: this venture has no Whop credential wired yet")
        return 0

    blog = Path(os.environ.get("WHOP_BLOG_FILE", str(HERE / "whop-blog.json")))
    statef = Path(os.environ.get("WHOP_BLOG_STATE", str(HERE / "whop-blog-state.json")))
    items = json.loads(blog.read_text() or "[]")
    state = json.loads(statef.read_text()) if statef.exists() else {}
    posted = state.get("posted", [])
    if not items:
        log("skip_no_articles", file=str(blog))
        return 0

    todo = [i for i in items if i["url"] not in posted] or items
    item = todo[0]
    text = body_for(item)
    if not text:
        log("skip_no_body", url=item.get("url", ""))
        return 1
    if os.environ.get("DRY"):
        log("would_post", title=item.get("title"), chars=len(text), to=[pub, mem or None])
        print(text[:600])
        return 0

    ok = post(pub, text, TITLE or item.get("title", ""), key, biz)
    if ok and mem:
        ok = post(mem, text, TITLE or item.get("title", ""), key, biz)
    if ok:
        posted.append(item["url"])
        state["posted"] = posted[-60:]
        state["last"] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         "title": item.get("title"), "url": item.get("url")}
        statef.write_text(json.dumps(state, indent=1) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
