#!/usr/bin/env python3
"""press/replies.py — the reply rail: find a real conversation, add one useful thing, stop.

This is the portable version of what press/auto.py does on STPi, Proofhand and TightBucket (210, 96
and 88 replies respectively, all Bluesky, 4 a day). Those three ventures reply; the other four do
not, because their repos never had the code. This is that code, with no dependency on the rest of
the press engine: urllib only, one config file, one ledger.

WHAT IT DOES
  1. Searches Bluesky for a handful of queries defined in press/reply-config.json (last N hours).
  2. Skips anything we already replied to, anything by us, anything from a bot, anything matching
     the venture's blocklist, anything older than the window.
  3. Drafts ONE reply with an OpenAI-compatible LLM (Groq by default): 1-2 sentences, under 240
     characters, adds something the post missed, concedes what it gets right, no links, no product
     name, no greeting, no hashtags.
  4. Checks the draft against hard guards (length, no URL, no product name, no "as an AI", not a
     near-duplicate of an earlier reply), posts it, and records it in press/reply-state.json.
  5. Stops at the per-day and per-run caps. Dry by default.

WHY THE GUARDS ARE THIS STRICT
  A reply to a stranger is the most visible thing the estate does. Two a day, one idea each, in a
  conversation that was already happening, is a contribution. Anything faster is spam with a face.

    python3 press/replies.py                 # dry run: what it would reply to and with what
    python3 press/replies.py --live           # post (caps still apply)
    python3 press/replies.py --live --max 1
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "reply-config.json"
STATE = HERE / "reply-state.json"
UA = "estate-reply-rail/1.0"
BSKY = "https://bsky.social/xrpc"

STOP = {"with", "your", "from", "that", "this", "have", "what", "when", "small", "business"}
BANNED = re.compile(r"(giveaway|cashapp|\bnft\b|airdrop|dm me|click here|buy now|subscribe to my|"
                    r"follow back|f4f|crypto pump|forex signals)", re.I)
AI_TELL = re.compile(r"(as an ai|i am an ai|language model|i cannot|i'm sorry, but)", re.I)


def cfg() -> dict:
    if not CONFIG.is_file():
        raise SystemExit(f"no {CONFIG.name} - nothing to reply about")
    return json.loads(CONFIG.read_text())


def state() -> dict:
    if STATE.is_file():
        try:
            return json.loads(STATE.read_text())
        except json.JSONDecodeError:
            pass
    return {"replied": [], "day": {}, "texts": []}


def save(st: dict) -> None:
    st["texts"] = st.get("texts", [])[-200:]
    STATE.write_text(json.dumps(st, indent=1) + "\n")


def creds() -> tuple[str, str]:
    ident = (os.environ.get("BSKY_IDENTIFIER") or os.environ.get("BSKY_ID") or "").strip()
    pw = (os.environ.get("BSKY_APP_PASSWORD") or os.environ.get("BSKY_PASS") or "").strip()
    if not (ident and pw):
        raise SystemExit("no Bluesky credentials: set BSKY_IDENTIFIER and BSKY_APP_PASSWORD "
                         "(the workflow maps this repo's own secret names onto them)")
    return ident, pw


def call(path: str, payload: dict | None = None, token: str = "", method: str | None = None) -> dict:
    url = f"{BSKY}/{path}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
    elif method == "GET":
        url = url
    req = urllib.request.Request(
        url, data=data, method=method or ("POST" if data else "GET"),
        headers={"Content-Type": "application/json", "User-Agent": UA,
                 **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read() or b"{}")


def login() -> tuple[str, str]:
    ident, pw = creds()
    s = call("com.atproto.server.createSession", {"identifier": ident, "password": pw})
    return s["accessJwt"], s["did"]


def search(q: str, token: str, limit: int = 25, hours: int = 48) -> list[dict]:
    url = (f"{BSKY}/app.bsky.feed.searchPosts?" +
           urllib.parse.urlencode({"q": q, "limit": limit, "sort": "latest"}))
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        print(f"  search {q!r}: HTTP {exc.code}")
        return []
    cutoff = time.time() - hours * 3600
    out = []
    for p in data.get("posts") or []:
        try:
            created = datetime.fromisoformat(p["record"]["createdAt"].replace("Z", "+00:00"))
        except Exception:                                    # noqa: BLE001
            continue
        if created.timestamp() < cutoff:
            continue
        out.append(p)
    return out


_MODEL: dict[str, str] = {}


def _discover_model(base: str, key: str) -> str:
    """Catalogueues rotate (the estate's own stpi/llm.py learned this in 2026-09: a hardcoded model
    name is a 404 waiting to happen). Ask /models and prefer a chat model."""
    req = urllib.request.Request(f"{base}/models", headers={"Authorization": f"Bearer {key}",
                                                            "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        ids = [m["id"] for m in json.loads(r.read()).get("data", []) if isinstance(m, dict) and "id" in m]
    skip = ("whisper", "tts", "guard", "orpheus", "embed", "safeguard", "compound", "rerank")
    ids = [i for i in ids if not any(x in i.lower() for x in skip)]
    for pref in ("llama-3.3", "llama-4", "gpt-oss", "llama-3.1", "qwen", "mistral", "llama"):
        for i in ids:
            if pref in i.lower():
                return i
    if not ids:
        raise RuntimeError("no chat models available for this key")
    return ids[0]


def draft(topic: str, post_text: str, st: dict) -> str:
    base = os.environ.get("LLM_BASE", "https://api.groq.com/openai/v1").rstrip("/")
    key = os.environ.get("LLM_KEY", "").strip()
    model = _MODEL.get("id") or os.environ.get("LLM_MODEL", "llama-3.3-70b-versatile").strip()
    if not key:
        return ""
    recent = "\n".join(f"- {t}" for t in st.get("texts", [])[-12:])
    sys_p = ("You reply to strangers on Bluesky on behalf of a small software studio. One or two "
             "sentences, at most 240 characters. Add exactly one concrete thing the poster did not "
             "say - a mechanism, a number, a trade-off - and it must be built out of a detail that is "
             "actually in their post. Concede what they got right if they did. Never greet, never "
             "sign, never mention a product, a company, a price or a link, never use a hashtag, never "
             "offer to help, never give advice in the imperative, never say 'great post', never "
             "suggest a tactic they should try. Plain prose, two sentences. If the post is not about "
             "the topic, or you would have to guess what they meant, reply with the word SKIP and "
             "nothing else.")
    user = (f"Topic: {topic}\nPost: {post_text[:700]}\n\n"
            f"Replies you have already sent (do not repeat these ideas or phrasings):\n{recent or '- none'}")
    body = json.dumps({"model": model, "temperature": 0.7, "max_tokens": 700,
                       "reasoning_effort": "low",
                       "messages": [{"role": "system", "content": sys_p},
                                    {"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(f"{base}/chat/completions", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            out = json.loads(r.read())
        ch = (out.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        text = (msg.get("content") or "").strip()
        if not text:
            print(f"  draft: empty completion (finish={ch.get('finish_reason')}, "
                  f"reasoning_chars={len(str(msg.get('reasoning') or ''))})")
        return text
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode(errors="replace")
        if exc.code in (400, 404) and "model" in detail.lower() and "id" not in _MODEL:
            try:
                _MODEL["id"] = _discover_model(base, key)
                print(f"  draft: model unavailable, switched to {_MODEL['id']!r}")
                return draft(topic, post_text, st)
            except Exception as de:                          # noqa: BLE001
                print(f"  draft: model discovery failed ({de})")
        print(f"  draft: LLM HTTP {exc.code} {detail}")
        return ""
    except Exception as exc:                                  # noqa: BLE001
        print(f"  draft: {type(exc).__name__}: {exc}")
        return ""


MARKETING = re.compile(r"(boost|convert|funnel|roi|engagement rate|average order value|"
                       r"you (should|can|could) (offer|try|use)|upsell|lead magnet)", re.I)


def worth_replying(post_text: str, topic: str, venture: str = "") -> tuple[bool, str]:
    """Second opinion before drafting. A reply is only welcome where the poster is thinking out loud
    about the venture's subject and a stranger's concrete detail would add something - not on a
    personal post, a vent, an announcement, a sale, or anything where advice would be unsolicited."""
    base = os.environ.get("LLM_BASE", "https://api.groq.com/openai/v1").rstrip("/")
    key = os.environ.get("LLM_KEY", "").strip()
    if not key:
        return False, "no drafting key"
    model = _MODEL.get("id") or os.environ.get("LLM_MODEL", "llama-3.3-70b-versatile").strip()
    sys_p = (f"You are deciding whether {venture or 'this account'} should reply to a Bluesky post at "
             f"all. Answer with the single word YES or NO. This account is about: {topic}. "
             "YES only if BOTH hold: the post is squarely inside that subject, and the poster is "
             "thinking out loud in a way where a short, concrete, non-promotional addition from a "
             "stranger would be welcome. If the post is off-subject - even if it is a good "
             "conversation, even if it uses one of our words in another sense - answer NO. "
             "NO for: personal feelings, harassment, politics, news, announcements, giveaways, "
             "self-promotion, venting, jokes, anything where advice would be unsolicited, and anything "
             "where you would have to guess what they meant.")
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": 400, "reasoning_effort": "low",
                       "messages": [{"role": "system", "content": sys_p},
                                    {"role": "user", "content": f"Topic: {topic}\nPost: {post_text[:600]}"}]}).encode()
    req = urllib.request.Request(f"{base}/chat/completions", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json", "User-Agent": UA})
    try:
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:200].decode(errors="replace")
            if exc.code in (400, 404) and "model" in detail.lower():
                _MODEL["id"] = _discover_model(base, key)
                print(f"  classifier: model unavailable, switched to {_MODEL['id']!r}")
                return worth_replying(post_text, topic)
            raise urllib.error.HTTPError(exc.url, exc.code, detail, exc.headers, None)
        verdict = ((out.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    except urllib.error.HTTPError as exc:
        return False, f"classifier HTTP {exc.code} {exc.read()[:160].decode(errors='replace')}"
    except Exception as exc:                                  # noqa: BLE001
        return False, f"classifier {type(exc).__name__}: {exc}"
    ok = verdict.strip().upper().startswith(("YES", "Y\n", "Y "))
    return ok, verdict.strip()[:40]


def guards(text: str, brand: str, st: dict, post_text: str = "") -> list[str]:
    probs = []
    if not text or text.strip().upper() == "SKIP":
        return ["model declined"]
    if not (120 <= len(text) <= 260):
        probs.append(f"length {len(text)} outside 120-260")
    if re.search(r"https?://|www\.|\b\w+\.(com|dev|io|co|zw)\b", text):
        probs.append("contains a link")
    if re.search(r"#" + r"\w+", text):
        probs.append("hashtag")
    if brand and brand.lower() in text.lower():
        probs.append("names the product")
    if AI_TELL.search(text):
        probs.append("AI tell")
    if BANNED.search(text):
        probs.append("spam-shaped")
    if MARKETING.search(text):
        probs.append("sounds like marketing advice")
    if post_text:                    # the reply must be grounded in the post it answers
        have = set(re.findall(r"[a-z]{5,}", post_text.lower()))
        said = set(re.findall(r"[a-z]{5,}", text.lower()))
        if not (have & said):
            probs.append("shares nothing with the post it answers")
    for prev in st.get("texts", []):
        a, b = set(re.findall(r"[a-z]{4,}", prev.lower())), set(re.findall(r"[a-z]{4,}", text.lower()))
        if a and b and len(a & b) / max(1, len(a | b)) > 0.55:
            probs.append("too close to a reply already sent")
            break
    return probs


def post(parent: dict, text: str, token: str, did: str) -> dict:
    rec = {"$type": "app.bsky.feed.post", "text": text,
           "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
           "langs": ["en"],
           "reply": {"root": {"uri": parent["uri"], "cid": parent["cid"]},
                     "parent": {"uri": parent["uri"], "cid": parent["cid"]}}}
    return call("com.atproto.repo.createRecord",
                {"repo": did, "collection": "app.bsky.feed.post", "record": rec}, token)


def undo(hours: int, any_reply: bool = False) -> int:
    """Withdraw replies this rail made in the last N hours. Used when a reply reads wrong in the light
    of day - a public reply that is off-topic is worse than no reply at all.

    Scoped to the uris in press/reply-state.json on purpose: the seat may be shared with other lanes
    and with the owner's own typing, and it is not this script's job to delete those. --undo-any
    widens it to everything the seat posted in the window."""
    st = state()
    ours = set(x for x in st.get("made", []) if x)
    token, did = login()
    url = (f"{BSKY}/app.bsky.feed.getAuthorFeed?" +
           urllib.parse.urlencode({"actor": did, "limit": 50}))
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=45) as r:
        feed = json.loads(r.read() or b"{}").get("feed", [])
    cutoff = time.time() - hours * 3600
    gone = 0
    for item in feed:
        post_ = item.get("post") or {}
        rec = post_.get("record") or {}
        if not rec.get("reply"):
            continue
        try:
            created = datetime.fromisoformat(rec["createdAt"].replace("Z", "+00:00"))
        except Exception:                                     # noqa: BLE001
            continue
        if created.timestamp() < cutoff:
            continue
        if ours and not any_reply and post_.get("uri") not in ours:
            print(f"  left alone (not this rail's): {rec.get('text','')[:60]!r}")
            continue
        rkey = (post_.get("uri") or "").rsplit("/", 1)[-1]
        if not rkey:
            continue
        call("com.atproto.repo.deleteRecord",
             {"repo": did, "collection": "app.bsky.feed.post", "rkey": rkey}, token)
        gone += 1
        print(f"  withdrew {rkey}: {rec.get('text','')[:70]!r}")
    print(f"withdrew {gone} reply/ies from the last {hours}h")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--undo-hours", type=int, default=0,
                    help="withdraw this rail's own replies from the last N hours and exit")
    ap.add_argument("--undo-any", action="store_true",
                    help="with --undo-hours, widen it to every reply the seat posted in the window")
    a = ap.parse_args()
    if a.undo_hours:
        return undo(a.undo_hours, a.undo_any)
    c = cfg()
    venture = c.get("venture", "this venture")
    per_day = int(c.get("per_day", 2))
    run_max = a.max or int(c.get("per_run", 1))
    brand = c.get("brand_word", "")
    st = state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sent_today = int(st.get("day", {}).get(today, 0))
    room = max(0, per_day - sent_today)
    if room <= 0:
        print(f"{venture}: {sent_today}/{per_day} replies already sent today - done until tomorrow")
        return 0

    token, did = login()
    cands, seen = [], set()
    for q in c.get("queries", []):
        for p in search(q, token, hours=int(c.get("hours", 48))):
            uri = p.get("uri")
            if not uri or uri in seen or uri in st.get("replied", []):
                continue
            if (p.get("author") or {}).get("did") == did:
                continue
            text = ((p.get("record") or {}).get("text") or "").strip()
            if len(text) < 60 or BANNED.search(text):
                continue
            words = [w for w in re.findall(r"[a-z]{4,}", q.lower()) if w not in STOP]
            if words and sum(1 for w in words if w in text.lower()) < max(1, len(words) // 3):
                continue                    # searchPosts is loose; a reply needs the post to be about it
            seen.add(uri)
            cands.append((q, p, text))
    print(f"{venture}: {len(cands)} candidate posts · room for {min(room, run_max)} reply/ies today")

    purpose = c.get("purpose", "") or " ".join(c.get("queries", []))
    sent, refusals = 0, 0
    for q, p, text in cands:
        if sent >= min(room, run_max):
            break
        ok, why = worth_replying(text, purpose, venture)
        if not ok:
            print(f"  skip @{p['author'].get('handle','?')}: not a conversation to join ({why})")
            refusals = refusals + 1 if why.startswith(("classifier HTTP", "classifier ")) else 0
            if refusals >= 3:
                print("  the classifier is failing, not refusing - stopping before it costs the run")
                break
            continue
        body = draft(f"{purpose} (post matched on: {q})", text, st)
        probs = guards(body, brand, st, text)
        if probs:
            print(f"  skip @{p['author'].get('handle','?')}: {', '.join(probs)}")
            continue
        print(f"  {'POST' if a.live else 'dry '} @{p['author'].get('handle','?')}  <- {text[:70]!r}")
        print(f"        {body}")
        if not a.live:
            sent += 1
            continue
        try:
            made = post(p, body, token, did)
        except urllib.error.HTTPError as exc:
            print(f"        post failed: {exc.code} {exc.read()[:160].decode(errors='replace')}")
            continue
        st.setdefault("made", []).append(made.get("uri", ""))
        st.setdefault("replied", []).append(p["uri"])
        st.setdefault("texts", []).append(body)
        st.setdefault("day", {})[today] = sent_today + sent + 1
        save(st)
        sent += 1
        time.sleep(20)          # a human pace between two public replies
    print(f"{venture}: {sent} {'posted' if a.live else 'planned'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
