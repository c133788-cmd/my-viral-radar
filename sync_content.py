#!/usr/bin/env python3
"""
Viral Content Sync — Supabase edition
--------------------------------------
Scrapes one tracker's competitors via Apify (profiles for follower counts,
then recent posts), keeps the standout posts, and UPSERTS into the Supabase
`posts` table.

A post is kept when it clears a small noise floor AND passes ANY of three
tests (OR, not AND -- the old AND rule starved small and large accounts
alike):
  1. engagement rate  >= MIN_ER
  2. comments         >= MIN_COMMENTS
  3. engagements      >= OUTLIER_X x that account's OWN median engagements
     (median taken over the posts scraped this run -- a real baseline, so a
     5k-follower account is judged against itself, not against a 300k one)
On top of that, every account always contributes its TOP_N_PER_COMP best
posts, so a quiet week still fills the dashboard instead of showing zero.

Widening the filter costs NOTHING extra on Apify: the scrape already pulls
every post, the filter only decides what gets stored.

Upsert notes: existing posts get their metrics/video URL refreshed (fresh
CDN links let previously skipped videos transcribe); status / transcript /
ai_breakdown are never in the payload, so worked rows are never clobbered.
engagement_rate and viral_score are generated columns — never written.

Env (required): TRACKER ("IG", "XHS" or "AI"), APIFY_TOKEN, SUPABASE_URL,
                SUPABASE_SERVICE_ROLE_KEY

TRACKER=XHS scrapes 小红书 (Xiaohongshu / RedNote) with the Apify actor
zen-studio/rednote-user-profile-scraper: ONE run returns each creator's
follower count and recent notes together. In the competitors table put the
小红书号 (RedNote ID) or the profile link, with tracker = 'XHS'.
小红书 has no separate "save" column here, so `likes` stores 赞+收藏 (likes +
collects): on 小红书 a save is as strong a signal as a like.
XHS-only knob: XHS_NOTES_LIMIT (20) notes per account per run (costs $ --
about US$0.006 per note plus US$0.03 per account).
Env (tuning, all optional -- set as GitHub Actions *Variables*):
     MIN_ER (0.02)  MIN_COMMENTS (15)  MIN_ENGAGE (20)  OUTLIER_X (1.5)
     TOP_N_PER_COMP (3)  MAX_PER_COMP (15)  DAYS_BACK (60)
     RESULTS_LIMIT (50)  MAX_ROWS (2500)
"""

import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

TRACKER = (os.environ.get("TRACKER") or "AI").strip().upper()
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")

POLL_INTERVAL = 30
POLL_TIMEOUT = 900
PROTECTED = ("拍摄中", "已处理")


def _envf(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


def _envi(name, default):
    try:
        return int(float(os.environ.get(name) or default))
    except ValueError:
        return int(default)


# --- tuning knobs (GitHub Actions Variables; defaults are the loose set) ---
MIN_ER         = _envf("MIN_ER", 0.02)        # 2% engagement rate
MIN_COMMENTS   = _envi("MIN_COMMENTS", 15)    # absolute comment count
MIN_ENGAGE     = _envi("MIN_ENGAGE", 20)      # noise floor: likes+comments
OUTLIER_X      = _envf("OUTLIER_X", 1.5)      # x the account's own median
TOP_N_PER_COMP = _envi("TOP_N_PER_COMP", 3)   # always keep each account's best N
MAX_PER_COMP   = _envi("MAX_PER_COMP", 15)    # cap per account, so one big
                                              # account cannot flood the board
DAYS_BACK      = _envi("DAYS_BACK", 60)       # lookback window (free volume)
RESULTS_LIMIT  = _envi("RESULTS_LIMIT", 50)   # posts scraped per account (costs $)
MAX_ROWS       = _envi("MAX_ROWS", 2500)      # dashboard payload cap
XHS_NOTES_LIMIT = _envi("XHS_NOTES_LIMIT", 20)  # 小红书 notes per account (costs $)
XHS_ACTOR      = "zen-studio~rednote-user-profile-scraper"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _request(url, method="GET", data=None, headers=None, timeout=60):
    hdrs = headers or {}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return raw
    except urllib.error.HTTPError as exc:
        print(f"  HTTP {exc.code} for {method} {url[:100]}")
        print(f"  Response: {exc.read().decode('utf-8', errors='replace')[:400]}")
        raise


def sb(path, method="GET", data=None, prefer=None):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key}  # new-style keys are not JWTs: apikey header only
    if prefer:
        headers["Prefer"] = prefer
    return _request(f"{SUPABASE_URL}/rest/v1/{path}", method, data, headers, 60)


# ---------------------------------------------------------------------------
# Competitors (self-service list in Supabase)
# ---------------------------------------------------------------------------


def xhs_handle(n):
    """小红书 reference -> the handle we store as `competitor`.
    Profile links become the 24-char user id; 小红书号 stays as typed
    (lower-cased). generate_dashboard._handle mirrors this exactly."""
    n = (n or "").strip()
    if "xiaohongshu.com" in n:
        parts = [p for p in urllib.parse.urlparse(n).path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "user" and parts[1] == "profile":
            return parts[2].lower()
        return ""  # a note link, not a profile
    return n.lstrip("@").strip().lower()


def fetch_competitors():
    rows = sb(f"competitors?select=username&tracker=eq.{TRACKER}&active=is.true")
    names = []
    for r in rows:
        n = (r.get("username") or "").strip()
        if TRACKER == "XHS":
            h = xhs_handle(n)
            if not h:
                print(f"  WARNING: skipping non-profile link: {n[:60]}")
            elif h not in names:
                names.append(h)
            continue
        if "instagram.com" in n:
            parts = [p for p in urllib.parse.urlparse(n).path.split("/") if p]
            if not parts or parts[0] in ("p", "reel", "reels", "stories", "tv"):
                print(f"  WARNING: skipping non-profile link: {n[:60]}")
                continue
            n = parts[0]
        n = n.lstrip("@").strip()
        if n:
            names.append(n)
    return names


def suggest_competitors(profile_items):
    """Rolling shortlist: replace last week's un-adopted suggestions with
    this week's most frequent unseen related profiles."""
    existing = {(r.get("username") or "").lower().lstrip("@")
                for r in sb("competitors?select=username")}
    counts = {}
    for prof in profile_items:
        for rp in (prof.get("relatedProfiles") or []):
            u = (rp.get("username") or "").strip().lower()
            if u and u not in existing:
                counts[u] = counts.get(u, 0) + 1
    top = sorted(counts.items(), key=lambda x: -x[1])[:8]
    if not top:
        print("[Suggest] no new related profiles this run")
        return
    # clear old un-adopted suggestions for this tracker
    pat = urllib.parse.quote("系统推荐*")
    sb(f"competitors?tracker=eq.{TRACKER}&active=is.false&notes=like.{pat}",
       method="DELETE", prefer="return=minimal")
    today = datetime.now(timezone.utc).date().isoformat()
    sb("competitors", method="POST", prefer="return=minimal", data=[
        {"username": u, "tracker": TRACKER, "active": False,
         "notes": f"系统推荐 {today}(相关度 {n})— 觉得好就把 active 打勾"}
        for u, n in top
    ])
    print(f"[Suggest] refreshed shortlist: {', '.join(u for u, _ in top)}")


# ---------------------------------------------------------------------------
# Apify
# ---------------------------------------------------------------------------


def run_actor(token, actor_id, actor_input, label):
    print(f"[{label}] {actor_id}...")
    result = _request(f"https://api.apify.com/v2/acts/{actor_id}/runs?token={token}",
                      "POST", actor_input, timeout=120)
    run_id = result["data"]["id"]
    print(f"  run {run_id}")
    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        st = _request(f"https://api.apify.com/v2/actor-runs/{run_id}?token={token}",
                      timeout=30)["data"]
        print(f"  {st['status']}")
        if st["status"] == "SUCCEEDED":
            items = _request(
                f"https://api.apify.com/v2/datasets/{st['defaultDatasetId']}/items"
                f"?token={token}&clean=true", timeout=120)
            return items if isinstance(items, list) else []
        if st["status"] in ("FAILED", "ABORTED", "TIMED-OUT"):
            raise RuntimeError(f"Apify run ended: {st['status']}")
    # abort so a run nobody will fetch stops billing
    try:
        _request(f"https://api.apify.com/v2/actor-runs/{run_id}/abort?token={token}",
                 "POST", timeout=30)
        print(f"  aborted {run_id} to stop billing")
    except Exception as exc:
        print(f"  WARNING: could not abort {run_id}: {exc}")
    raise TimeoutError(f"run {run_id} exceeded {POLL_TIMEOUT}s — fewer competitors "
                       f"or a higher POLL_TIMEOUT needed")


# ---------------------------------------------------------------------------
# Transform
# ---------------------------------------------------------------------------


def parse_date(v):
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, tz=timezone.utc).date().isoformat()
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    return None


def post_type(p):
    m = {"Image": "Image", "Video": "Video", "Sidecar": "Carousel", "Reel": "Reel"}
    return m.get((p.get("type") or "").strip(),
                 "Video" if p.get("isVideo") else "Image")


def _record(row):
    likes, comments, fol = row["likes"], row["comments"], row["followers"]
    return {
        "row": row,
        "eng": likes + comments,
        "er": (likes + comments) / fol,
        "comments": comments,
        # same weighting the dashboard sorts by, so "top N" means the same thing
        "score": (likes + comments * 3) / fol * 100,
    }


XHS_TAG_RE = re.compile(r"#([^#\[\]\s]+?)\[话题\]#")


def _find_video_url(node):
    """小红书 nests the mp4 deep inside video_info_v2; take the first
    master_url / backup url / *.mp4 link found anywhere in it."""
    if isinstance(node, dict):
        for k in ("master_url", "masterUrl"):
            v = node.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
        for v in node.values():
            u = _find_video_url(v)
            if u:
                return u
    elif isinstance(node, list):
        for v in node:
            u = _find_video_url(v)
            if u:
                return u
    elif isinstance(node, str) and node.startswith("http") and ".mp4" in node:
        return node
    return None


def xhs_records(items, today):
    """zen-studio output (one row per profile, notes nested) -> per-account
    records. Only notes from the last DAYS_BACK days count, so a pinned
    old note does not crowd out this month's posts."""
    by_comp, nofol, broken = {}, 0, 0
    cutoff = time.time() - DAYS_BACK * 86400
    for it in items:
        prof = it.get("profile") or {}
        handle = xhs_handle(str(it.get("_input") or "")) or \
            (prof.get("red_id") or "").lower()
        fol = int(prof.get("fans") or 0)
        if it.get("message") and not prof:
            print(f"  NOTICE {handle}: {str(it['message'])[:120]}")
        if it.get("free_preview_notice"):
            print(f"  NOTICE: {str(it['free_preview_notice'])[:160]}")
        for n in (it.get("notes") or []):
            nid = n.get("id")
            if not nid:
                broken += 1
                continue
            if not fol:
                nofol += 1
                continue
            ts = n.get("create_time") or 0
            if ts > 1e12:  # milliseconds
                ts = ts / 1000
            if ts and ts < cutoff:
                continue
            desc = n.get("desc") or ""
            tags = XHS_TAG_RE.findall(desc)
            clean = XHS_TAG_RE.sub(lambda m: "#" + m.group(1), desc).strip()
            title = (n.get("title") or "").strip()
            caption = f"{title}\n\n{clean}" if title and title not in clean else clean
            imgs = n.get("images_list") or []
            is_video = (n.get("type") or "") == "video"
            pt = "Video" if is_video else ("Carousel" if len(imgs) > 1 else "Image")
            url = f"https://www.xiaohongshu.com/explore/{nid}"
            if n.get("xsec_token"):
                url += "?xsec_token=" + urllib.parse.quote(n["xsec_token"]) + \
                       "&xsec_source=pc_user"
            likes = int(n.get("likes") or 0) + int(n.get("collected_count") or 0)
            row = {
                "post_id": nid,
                "tracker": TRACKER,
                "competitor": handle,
                "caption": caption[:5000],
                "post_type": pt,
                "likes": likes,  # 赞 + 收藏
                "comments": int(n.get("comments_count") or 0),
                "followers": fol,
                "post_date": parse_date(ts) if ts else None,
                "post_url": url,
                "thumbnail_url": (imgs[0].get("url") if imgs and isinstance(imgs[0], dict)
                                  else None),
                "video_url": _find_video_url(n.get("video_info_v2")) if is_video else None,
                "hashtags": ", ".join(tags),
                "is_video": is_video,
                "last_synced": today,
            }
            by_comp.setdefault(handle, []).append(_record(row))
    return by_comp, nofol, broken


def to_rows(posts, followers_map, today):
    by_comp, nofol, broken = {}, 0, 0
    for p in posts:
        if p.get("error") or not p.get("shortCode"):
            broken += 1
            continue
        u = (p.get("ownerUsername") or (p.get("owner") or {}).get("username") or "")
        u = u.lower().strip()
        fol = followers_map.get(u, 0)
        if not fol:
            nofol += 1
            continue
        likes = int(p.get("likesCount") or p.get("likes") or 0)
        comments = int(p.get("commentsCount") or p.get("comments") or 0)
        pt = post_type(p)
        tags = p.get("hashtags") or []
        by_comp.setdefault(u, []).append(_record({
                "post_id": p["shortCode"],
                "tracker": TRACKER,
                "competitor": u,
                "caption": (p.get("caption") or "")[:5000],
                "post_type": pt,
                "likes": likes,
                "comments": comments,
                "followers": fol,
                "post_date": parse_date(p.get("timestamp")),
                "post_url": f"https://www.instagram.com/p/{p['shortCode']}/",
                "thumbnail_url": p.get("displayUrl") or p.get("imageUrl") or None,
                "video_url": p.get("videoUrl") or None,
                "hashtags": ", ".join(tags) if isinstance(tags, list) else str(tags),
                "is_video": bool(p.get("isVideo") or pt in ("Video", "Reel")),
                "last_synced": today,
        }))
    return select_rows(by_comp, nofol, broken)


def select_rows(by_comp, nofol, broken):
    """Judge each account against ITSELF, and guarantee every account
    contributes its best few posts."""
    rows, below_total, rescued_total = [], 0, 0
    print(f"  {'账号':<24}{'抓到':>5}{'入选':>5}{'补位':>5}  基准/中位互动")
    for u in sorted(by_comp):
        recs = by_comp[u]
        engs = [r["eng"] for r in recs]
        med = statistics.median(engs) if len(engs) >= 3 else 0
        keep_ids, kept = set(), []
        for r in recs:
            if r["eng"] < MIN_ENGAGE:
                continue
            if (r["er"] >= MIN_ER
                    or r["comments"] >= MIN_COMMENTS
                    or (med > 0 and r["eng"] >= OUTLIER_X * med)):
                keep_ids.add(r["row"]["post_id"])
                kept.append(r)
        passed = len(kept)
        # safety net: a quiet account still contributes its best posts
        rescued = 0
        if passed < TOP_N_PER_COMP:
            for r in sorted(recs, key=lambda r: -r["score"]):
                if r["row"]["post_id"] in keep_ids:
                    continue
                keep_ids.add(r["row"]["post_id"])
                kept.append(r)
                rescued += 1
                if len(kept) >= TOP_N_PER_COMP:
                    break
        # cap: keep the best MAX_PER_COMP so one large account cannot flood
        capped = 0
        if len(kept) > MAX_PER_COMP:
            kept.sort(key=lambda r: -r["score"])
            capped = len(kept) - MAX_PER_COMP
            kept = kept[:MAX_PER_COMP]
        below_total += len(recs) - passed
        rescued_total += rescued
        rows.extend(r["row"] for r in kept)
        note = f" · 超额截掉 {capped}" if capped else ""
        print(f"  @{u:<23}{len(recs):>5}{len(kept):>5}{rescued:>5}  "
              f"中位 {int(med)} 互动 · {recs[0]['row']['followers']:,} 粉{note}")

    print(f"  ── 合计 {len(rows)} 条入库 "
          f"({len(rows) - rescued_total} 达标 + {rescued_total} 补位) | "
          f"{below_total} 条未达标 | {nofol} 条缺粉丝数 | {broken} 条抓取失败")
    if len(rows) < 20:
        print("  提示: 内容偏少。到仓库 Settings → Variables 调松阈值，例如")
        print("        MIN_ER=0.01  MIN_COMMENTS=8  OUTLIER_X=1.2  TOP_N_PER_COMP=5")
        print("        想要每个账号更多条 → 调大 MAX_PER_COMP")
        print("        或在 Supabase 的 competitors 表多加几个竞对账号。")
    return rows


# ---------------------------------------------------------------------------
# Cleanup (dashboard weight, not Supabase limits — free tier holds 500MB)
# ---------------------------------------------------------------------------


def cleanup():
    rows = sb("posts?select=post_id,status,last_synced&order=last_synced.asc.nullsfirst")
    if len(rows) <= MAX_ROWS:
        print(f"[Cleanup] {len(rows)} rows <= {MAX_ROWS}, nothing removed")
        return
    overflow = len(rows) - MAX_ROWS
    victims = [r["post_id"] for r in rows if r.get("status") not in PROTECTED][:overflow]
    if not victims:
        print(f"[Cleanup] WARNING: {overflow} over cap but all rows carry work")
        return
    for i in range(0, len(victims), 100):
        chunk = ",".join(victims[i:i+100])  # IG shortcodes are URL-safe
        sb(f"posts?post_id=in.({chunk})",
           method="DELETE", prefer="return=minimal")
    print(f"[Cleanup] removed {len(victims)} oldest unworked rows")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if not token or not SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: APIFY_TOKEN / SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)

    names = fetch_competitors()
    if not names:
        print(f"No active {TRACKER} competitors in Supabase — nothing to do.")
        return
    print(f"[{TRACKER}] {len(names)} competitors: {', '.join(names[:8])}"
          + (" ..." if len(names) > 8 else ""))
    print(f"  filter: ER>={MIN_ER:.1%} OR comments>={MIN_COMMENTS} OR "
          f"engagements>={OUTLIER_X}x own median | floor {MIN_ENGAGE} | "
          f"keep {TOP_N_PER_COMP}-{MAX_PER_COMP} per account")

    today = datetime.now(timezone.utc).date().isoformat()
    if TRACKER == "XHS":
        # one run = follower counts + recent notes for every account
        items = run_actor(token, XHS_ACTOR,
                          {"profileUrls": names, "includeNotes": True,
                           "maxNotesPerProfile": XHS_NOTES_LIMIT},
                          "小红书 profiles + notes")
        got = sum(len(it.get("notes") or []) for it in items)
        print(f"  scraped {len(items)} profiles / {got} notes "
              f"(<= {XHS_NOTES_LIMIT}/account, keeping last {DAYS_BACK} days)")
        rows = select_rows(*xhs_records(items, today))
    else:
        profiles = run_actor(token, "apify~instagram-profile-scraper",
                             {"usernames": names}, "Step 1 profiles")
        followers = {}
        for pr in profiles:
            u = (pr.get("username") or "").lower().strip()
            c = pr.get("followersCount") or pr.get("followers") or 0
            if u and c:
                followers[u] = int(c)
        print(f"  followers for {len(followers)}/{len(names)}")

        try:
            suggest_competitors(profiles)
        except Exception as exc:
            print(f"[Suggest] skipped ({exc})")

        posts = run_actor(token, "apify~instagram-post-scraper",
                          {"username": names, "resultsLimit": RESULTS_LIMIT,
                           "onlyPostsNewerThan": f"{DAYS_BACK} days"}, "Step 2 posts")
        print(f"  scraped {len(posts)} posts (last {DAYS_BACK} days, "
              f"<= {RESULTS_LIMIT}/account)")
        rows = to_rows(posts, followers, today)
    if rows:
        for i in range(0, len(rows), 100):
            sb("posts?on_conflict=post_id", method="POST", data=rows[i:i+100],
               prefer="resolution=merge-duplicates,return=minimal")
        print(f"[Upsert] {len(rows)} rows written")

        # An IG 403 usually means the CDN signature expired, not that the video
        # is gone. This sync just refreshed those URLs — clear the fail marks so
        # transcription gets another shot with the fresh links.
        mark = urllib.parse.quote("(转录失败)")
        sb(f"posts?transcript=eq.{mark}&last_synced=eq.{today}",
           method="PATCH", data={"transcript": None}, prefer="return=minimal")
        print("[Upsert] reopened previously-failed transcripts with fresh URLs")
    else:
        print("[Upsert] nothing passed the filter — check the per-account table "
              "above, then loosen the Variables or add more competitors")

    try:
        cleanup()
    except Exception as exc:
        print(f"[Cleanup] skipped ({exc})")

    print("Done.")


if __name__ == "__main__":
    main()
