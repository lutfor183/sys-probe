#!/usr/bin/env python3
"""Daily HD e-papers -> linked PDFs, per-user paper preferences.

Papers (all via epapers.vercel.app, verified live 2026-12-16):
  newspro kind  Prothom Alo, Daily Star, Daily Star Business
                GetAllpages manifest + getingRectangleObject hotspots
  popup kind    The Business Standard, Bonik Barta
                /{slug}/api/get_pages/{YYYY-MM-DD} manifest +
                /{slug}/api/popup_list/{date}/{page_id} hotspots
                (coords normalized to width 1000; Bonik Barta upstream
                was behind a Cloudflare challenge on 2026-12-16, so its
                adapter fails soft and reports missing, never blocks
                the other papers)

Every selected page carries hotspot rectangles; each becomes a PDF /Link
to that article's full crop (or article URL when the publisher gives
one). Link coverage (linked/total rectangles) is logged and captioned;
missing slots are named in the caption instead of silently dropped.

06:00 delivery: probe maybe_daily() is the owner; epaper.yml schedule is
a serialized backup (same concurrency group). Existing subscribers keep
the legacy default set (Prothom Alo + Daily Star + Business) until they
change /papers. Broadcast builds one PDF per preference group.

Runtime secrets (env): TG_TOKEN, TG_CHAT, EPAPER_TOKEN, EPAPER_CHAT,
EPAPER_ADMIN (comma-separated admin chat ids; defaults to EPAPER_CHAT /
TG_CHAT), PROBE_KEY (subscriber store encryption, via epaper_bot).
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    import epaper_bot as EB
except Exception:
    EB = None

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "epaper_state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
EPAPER_TOKEN = os.environ.get("EPAPER_TOKEN", "")
EPAPER_CHAT = os.environ.get("EPAPER_CHAT", "")

BASE = "https://epapers.vercel.app"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
_PROXY_LOCKED = set()  # paper ids where BASE returned 401/login_required this run
_SKIP_PROXY = os.environ.get("EPAPER_SKIP_PROXY") == "1"

# Slot selection is TITLE-ONLY. Page numbers move when papers add/drop
# pages (verified: DS Opinion p9 on 16/12, p7 on 15/12; PA International
# p13/p11/p9 across three days), so there is deliberately NO page-number
# or positional guessing anywhere. No title match = slot reported
# missing in the caption, never a wrong page substituted.
# slot: (name, title candidates, optional)
# Optional slots (DS weekly reads) are included only on days they are
# published; absence is normal, not "missing".
PAPERS = [
    {
        "id": "prothomalo", "label": "Prothom Alo", "kind": "newspro",
        "edition": 1, "pages": "/prothomalo/api/GetAllpages",
        "api": "/prothomalo/api", "direct": "https://epaper.prothomalo.com",
        "slots": [
            ("front", ["প্রথম পাতা"], False),
            ("editorial", ["অভিমত", "সম্পাদকীয়"], False),
            ("opinion", ["মতামত"], False),
            ("international", ["আন্তর্জাতিক"], False),
            ("back", ["শেষ পাতা"], False),
        ],
    },
    {
        "id": "dailystar", "label": "Daily Star", "kind": "newspro",
        "edition": 1, "pages": "/dailystar/postapi/GetAllpagespost",
        "api": "/dailystar/api", "direct": "https://epaper.thedailystar.net",
        "epfs": "MAI", "epfs_pdf": "MAI-Dhaka-Edition",
        "slots": [
            ("front", ["FRONT", "FRONT PAGE", "FIRST PAGE"], False),
            ("editorial", ["EDITORIAL"], False),
            ("opinion", ["OPINION"], False),
            ("international", ["INTERNATIONAL"], False),
            ("back", ["BACK", "BACK PAGE", "LAST PAGE"], False),
            # Weekly reads: published on their weekdays only
            # (titles verified in the manifest, Dec 2026).
            ("weekly-weekend", ["WEEKEND"], True),
            ("weekly-literature", ["LITERATURE"], True),
            ("weekly-geopolitical", ["GEOPOLITICAL"], True),
            ("weekly-law", ["LAW"], True),
            ("weekly-nextstep", ["NEXTSTEP"], True),
            ("weekly-unheard", ["UNHEARD"], True),
        ],
    },
    {
        "id": "dailystar-business", "label": "Daily Star Business",
        "kind": "newspro", "edition": 7,
        "pages": "/dailystar/postapi/GetAllpagespost", "api": "/dailystar/api",
        "direct": "https://epaper.thedailystar.net",
        "epfs": "BUS", "epfs_pdf": "BUS-Business",
        "slots": [
            ("front", ["BIZFRONT"], False),
            ("back", ["BIZBACK"], False),
        ],
    },
    {
        "id": "tbs", "label": "The Business Standard", "kind": "popup",
        "slug": "tbsnews",
        "slots": [
            ("front", ["Front Page", "First Page"], False),
            ("opinion", ["Thoughts", "Opinion", "Editorial"], False),
            ("international", ["World"], False),
            ("back", ["Feature", "Back Page", "Last Page"], False),
        ],
    },
    {
        "id": "bonikbarta", "label": "Bonik Barta", "kind": "popup",
        "slug": "bonikbarta",
        "slots": [
            ("front", ["প্রথম পাতা", "Front Page"], False),
            ("editorial", ["সম্পাদকীয়", "অভিমত", "Editorial"], False),
            ("opinion", ["মতামত", "Opinion"], False),
            ("international", ["আন্তর্জাতিক", "International", "World"], False),
            ("back", ["শেষ পাতা", "Back Page", "Back"], False),
        ],
    },

    {   # East West Media epaper platform (same code as Kaler Kantho's).
        # Best effort: scans at asset.daily-tribune.com/public/paper/...
        # No hotspot API known yet - pages carry no article links until
        # the viewer endpoint is found. Any failure = soft miss, never
        # blocks the other papers or delays delivery.
        "id": "dailytribune", "label": "The Daily Tribune",
        "kind": "ewmg", "direct": "https://www.daily-tribune.com",
        "nolinks_ok": True,
        "slots": [
            ("front", ["Front Page", "Front", "First Page"], False),
            ("editorial", ["Editorial"], False),
            ("opinion", ["Opinion"], False),
            ("business", ["Business"], True),
            ("back", ["Back Page", "Last Page"], False),
        ],
    },
    {   # Direct fallback verified live 2026-12-20 (epaper.samakal.com).
        "id": "samakal", "label": "Samakal", "kind": "popup", "slug": "samakal",
        "direct": "https://epaper.samakal.com",
        "slots": [
            ("front", ["প্রথম পাতা", "প্রথম পৃষ্ঠা", "Front Page", "First Page"], False),
            ("editorial", ["সম্পাদকীয়", "সম্পাদকীয় ও মন্তব্য", "Editorial"], False),
            ("opinion", ["মতামত", "মুক্তমঞ্চ", "Opinion"], False),
            ("international", ["আন্তর্জাতিক", "বিশ্ব", "International", "World"], False),
            ("back", ["শেষের পাতা", "শেষ পাতা", "শেষ পৃষ্ঠা", "Back Page", "Last Page"], False),
        ],
    },
]
PAPER_BY_ID = {p["id"]: p for p in PAPERS}
# What existing subscribers already receive; unchanged until /papers.
DEFAULT_PREFS = ["prothomalo", "dailystar", "dailystar-business", "tbs"]
CORE_SLOTS = {"editorial", "opinion", "thoughts"}


def admin_ids():
    raw = os.environ.get("EPAPER_ADMIN", "")
    ids = {x.strip() for x in raw.split(",") if x.strip()}
    for fallback in (EPAPER_CHAT, TG_CHAT):
        if fallback:
            ids.add(str(fallback))
    return ids


def _http_err_msg(e):
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    try:
        d = json.loads(body)
        if isinstance(d, dict) and d.get("error"):
            return f"HTTP {e.code} {d['error']}: {d.get('message', '')}".strip(), body
    except Exception:
        pass
    snippet = " ".join(body.split())[:120]
    return f"HTTP Error {e.code}: {e.reason}" + (f" ({snippet})" if snippet else ""), body


def get(url, timeout=60, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 410):
                raise
            last = e
            if i + 1 < tries:
                time.sleep(2 + 2 * i)
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(2 + 2 * i)
    raise last


def get_json(url, timeout=45):
    last = None
    for i in range(4):
        try:
            data = json.loads(get(url, timeout, tries=2).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            msg, _ = _http_err_msg(e)
            if e.code in (401, 403):
                raise IOError(msg if "login_required" in msg else f"login_required ({msg})")
            if e.code in (400, 404, 410):
                raise IOError(msg)
            last = IOError(msg)
            if i + 1 < 4:
                time.sleep(3 + 4 * i)
            continue
        except Exception as e:
            last = e
            if i + 1 < 4:
                time.sleep(3 + 4 * i)
            continue
        # epapers.vercel.app error envelope, e.g.
        # {"error":"upstream_unavailable"} / {"error":"login_required"}:
        # transient upstream flaps, retry instead of treating as data.
        if isinstance(data, dict) and data.get("error"):
            last = IOError(f"upstream {data['error']}: {data.get('message','')}")
            if data["error"] in ("login_required", "unauthorized", "forbidden", "not_found"):
                raise last  # hard wall; direct fallback, no retry burn
            if i + 1 < 4:
                time.sleep(5 + 5 * i)
            continue
        return data
    raise last


def norm(s):
    s = unicodedata.normalize("NFC", s or "")
    s = s.upper().replace("–", "-").replace("—", "-")
    return " ".join(s.split())


def today_dhaka():
    g = time.gmtime(time.time() + 6 * 3600)
    return f"{g.tm_mday:02d}/{g.tm_mon:02d}/{g.tm_year}"


def iso_date(date_str):
    d, m, y = date_str.split("/")
    return f"{y}-{m}-{d}"


def _slots_from_env():
    """EPAPER_SLOTS='{"Prothom Alo": ["প্রথম পাতা", "শেষ পাতা"]}'"""
    raw = os.environ.get("EPAPER_SLOTS", "").strip()
    if not raw:
        return
    try:
        want = json.loads(raw)
    except Exception as e:
        print(f"EPAPER_SLOTS ignored: {e}")
        return
    for cfg in PAPERS:
        titles = want.get(cfg["label"]) or want.get(cfg["id"])
        if not titles:
            continue
        cfg["slots"] = [
            (re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-") or f"p{i}",
             [t], False)
            for i, t in enumerate(titles)
        ]
        print(f"{cfg['label']}: {len(titles)} slots from EPAPER_SLOTS")


_slots_from_env()


def hd_urls(cfg, page):
    """Best-first HD candidates for one normalized page record."""
    if page.get("_hd"):
        return page["_hd"]
    if cfg["id"] == "prothomalo":
        hr = page.get("XHighResolution") or ""
        out = []
        m = re.match(r"^(.*/)([0-9a-f]{8})[0-9a-f]{8}_(\d+)_hr\.jpg$", hr)
        if m:
            out.append(f"{m.group(1)}{m.group(2)}_{m.group(3)}.jpg")
        out += [hr, page.get("HighResolution") or ""]
        return [u for u in out if u]
    mr = page.get("MrImageUrl") or ""
    out = []
    if mr.endswith("_mr.jpg"):
        out.append(mr[: -len("_mr.jpg")] + ".jpg")
    out.append(mr)
    return [u for u in out if u]


def fetch_best(urls):
    err = None
    for u in urls:
        try:
            blob = get(u, timeout=120, tries=2)
            if len(blob) > 50000:
                return blob, u
        except Exception as e:
            err = e
    if err:
        raise err
    raise IOError("no candidate")


def as_int(v, d=0):
    try:
        return int(v)
    except Exception:
        return d


def page_no(p):
    return as_int(p.get("PageNo"), 0)


def pick(pages, candidates, edition, used=()):
    """Title match only. Exact > prefix > substring; ties settled by
    main edition, then candidate order, then page order. Returns the
    page or None — never guesses by page number or position."""
    best = None
    for p in pages:
        if p.get("PageId") in used:
            continue
        t = norm(p.get("NewsProPageTitle"))
        if not t:
            continue
        for i, c in enumerate(candidates):
            n = norm(c)
            if t == n:
                rank = 3
            elif t.startswith(n):
                rank = 2
            elif (re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(n), t, re.I)
                  if n.isascii() else n in t):
                rank = 1
            else:
                continue
            key = (rank,
                   1 if as_int(p.get("EditionID"), -1) == as_int(edition, -2) else 0,
                   -i, -page_no(p))
            if best is None or key > best[0]:
                best = (key, p)
            break
    return best[1] if best else None



def _extract_pdf_headers(pdf_bytes, label):
    """Extract first non-empty line per page via pypdf, else pdftotext."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        out = []
        for pg in reader.pages:
            lines = [ln.strip() for ln in (pg.extract_text() or "").splitlines() if ln.strip()]
            out.append(lines[0] if lines else "")
        if any(out):
            return out
    except Exception as e:
        print(f"  {label}: epfs pypdf titles failed: {e}")
    pt = shutil.which("pdftotext")
    if pt:
        try:
            r = subprocess.run([pt, "-", "-"], input=pdf_bytes,
                               capture_output=True, timeout=60)
            if r.returncode == 0:
                pages_txt = r.stdout.decode("utf-8", "replace").split("\f")
                out = []
                for txt in pages_txt:
                    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                    out.append(lines[0] if lines else "")
                if any(out):
                    print(f"  {label}: epfs pdftotext fallback extracted {len(out)} headers")
                    return out
        except Exception as e:
            print(f"  {label}: epfs pdftotext fallback failed: {e}")
    return []


def _epfs_manifest(cfg, date_str):
    """Daily Star direct: epfs.thedailystar.net directory listing.
    /TDS/Y/M/D/Bangladesh/{MAI|BUS}/ holds 5_NN page dirs (page image
    hash_NN.jpg, story crops hash_<PageId>_N.jpg/.xml) and the full
    edition PDF whose text layer carries each page's section header
    (EDITORIAL/OPINION/...) -- titles from the paper itself, no page
    guessing. Hotspot/story endpoints on epaper.thedailystar.net/Home
    answer without login."""
    d, m, y = date_str.split("/")
    base = (f"https://epfs.thedailystar.net/TDS/{y}/{m}/{d}"
            f"/Bangladesh/{cfg['epfs']}")
    listing = get(base + "/", timeout=45).decode("utf-8", "replace")
    page_dirs = sorted(set(re.findall(r'HREF="[^"]*/(5_\d+)/"', listing, re.I)),
                       key=lambda s: int(s.split("_")[1]))
    pdf_m = re.search(r'HREF="([^"]*' + re.escape(cfg["epfs_pdf"])
                      + r'[^"]*\.pdf)"', listing, re.I)
    headers = []
    if pdf_m:
        pdf_url = pdf_m.group(1)
        if pdf_url.startswith("/"):
            pdf_url = "https://epfs.thedailystar.net" + pdf_url
        try:
            headers = _extract_pdf_headers(get(pdf_url, timeout=90), cfg["label"])
        except Exception as e:
            print(f"  {cfg['label']}: epfs pdf download failed: {e}")
    rows = []
    for idx, pd in enumerate(page_dirs):
        num = int(pd.split("_")[1])
        files = get(f"{base}/{pd}/", timeout=45).decode("utf-8", "replace")
        names = re.findall(r'HREF="[^"]*/([^"/]+)"', files, re.I)
        img = next((n for n in names
                    if re.fullmatch(rf"[a-f0-9]+_{num:02d}\.jpg", n, re.I)), None)
        img_mr = next((n for n in names
                       if re.fullmatch(rf"[a-f0-9]+_{num:02d}_mr\.jpg", n, re.I)), None)
        img_hr = next((n for n in names
                       if re.fullmatch(rf"[a-f0-9]+_{num:02d}_hr\.jpg", n, re.I)), None)
        crop = next((n for n in names
                     if re.fullmatch(r"[a-f0-9]+_\d+_1\.xml", n, re.I)), None)
        if not (img or img_hr or img_mr) or not crop:
            continue
        page_id = int(re.search(r"_([0-9]+)_1\.xml", crop).group(1))
        title = headers[idx] if idx < len(headers) else ""
        if num == 1:
            title = ("FRONT BIZFRONT " + title).strip()
        if idx == len(page_dirs) - 1:
            title = ("BACK BIZBACK " + title).strip()
        hd_list = [f"{base}/{pd}/{n}" for n in (img, img_hr, img_mr) if n]
        rows.append({
            "PageId": page_id, "PageNo": num, "PageNumber": f"Page {num}",
            "EditionID": cfg["edition"],
            "NewsProPageTitle": title, "EditionName": "Dhaka Edition",
            "EditionDate": date_str,
            "MrImageUrl": f"{base}/{pd}/{img_mr}" if img_mr else hd_list[0],
            "HighResolution": hd_list[0],
            "_hd": hd_list,
            "PageWidth": 977, "PageHeight": 1500,
        })
    if not rows:
        raise IOError("epfs manifest empty")
    return rows


def _norm_url(u):
    """Collapse /../ segments and normalize backslashes in publisher URLs."""
    u = (u or "").replace("\\/", "/").replace("\\", "/")
    while "/../" in u:
        u = re.sub(r"(https?://[^/]+)/\.\./", r"\1/", u)
        if "/../" in u:
            nu = re.sub(r"/[^/]+/\.\./", "/", u)
            if nu == u:
                break
            u = nu
    return u


def _samakal_manifest(cfg, date_str):
    """Direct fallback for epaper.samakal.com (public HTML + AJAX areas)."""
    iso = iso_date(date_str)
    base = cfg["direct"]
    home = f"{base}/nogor-edition/{iso}/1"
    html = get(home, timeout=45).decode("utf-8", "replace")
    pat = re.escape(f"{base}/nogor-edition/{iso}/") + r"(\d+)"
    seen = {}
    for m in re.finditer(r'href="(' + pat + r')"[^>]*>\s*([^<]+?)\s*</a>', html, re.I):
        url, num, title = m.group(1), int(m.group(2)), m.group(3).strip()
        if not title or title in ("নগর", "নগর সংস্করণ"):
            continue
        if num not in seen:
            seen[num] = (url, title)
    if not seen:
        raise IOError("samakal direct manifest empty")
    rows = []
    for num in sorted(seen):
        url, title = seen[num]
        rows.append({
            "PageId": num, "PageNo": num, "EditionID": 1,
            "NewsProPageTitle": title, "_page_url": url,
            "_hd": [], "_direct_samakal": True,
        })
    cfg["_direct_active"] = True
    print(f"  {cfg['label']}: direct manifest {len(rows)} pages")
    return rows


def _ewmg_manifest(cfg, date_str):
    """East West Media platform pages: {direct}/epaper/{YYYY-MM-DD}/{n}.
    Anchor text (when present) is the page/section title; scans live at
    asset.{host}/public/paper/{Y}/{M}/{D}/[{thumb}/]{hash}-{n}.jpg."""
    iso = iso_date(date_str)
    base = cfg["direct"]
    html = get(f"{base}/epaper/{iso}", timeout=30).decode("utf-8", "replace")
    pat = re.escape(f"{base}/epaper/{iso}/") + r"(\d+)"
    seen = {}
    for m in re.finditer(r'<a[^>]*href="(' + pat + r')"[^>]*>(.*?)</a>', html, re.I):
        url, n = m.group(1), int(m.group(2))
        title = re.sub(r"<[^>]+>", "", m.group(3) or "")
        title = " ".join(title.split())
        seen.setdefault(n, (url, title))
    for m in re.finditer(r'href="(' + pat + r')"', html, re.I):
        n = int(m.group(2))
        seen.setdefault(n, (m.group(1), ""))
    if not seen:
        raise IOError("ewmg manifest empty")
    rows = []
    for n in sorted(seen):
        url, title = seen[n]
        rows.append({
            "PageId": n, "PageNo": n, "EditionID": 1,
            "NewsProPageTitle": title or f"Page {n}",
            "_page_url": url, "_hd": [], "_ewmg": True,
        })
    cfg["_direct_active"] = True
    print(f"  {cfg['label']}: ewmg manifest {len(rows)} pages")
    return rows


def _resolve_ewmg_img(page, cfg):
    """Full-res scan: og:image first, then asset.{host}/public/paper/...
    (prefer non-thumb), backslash/dotdot normalized."""
    url = page.get("_page_url")
    if not url or page.get("_hd"):
        return page.get("_hd") or []
    html = get(url, timeout=30).decode("utf-8", "replace")
    host = re.sub(r"^https?://", "", cfg["direct"]).split("/")[0]
    m = (re.search(r'<meta[^>]*property="og:image"[^>]*content="([^"]+)"', html, re.I)
         or re.search(r'<meta[^>]*content="([^"]+)"[^>]*property="og:image"', html, re.I))
    cands = [m.group(1)] if m else []
    for um in re.finditer(
            r'(https?://asset\.[^"\'\s]+/public/paper/[^"\'\s]+\.(?:jpg|jpeg|png))',
            html, re.I):
        u = um.group(1)
        (cands.insert(0, u) if "/thumb/" not in u else cands.append(u))
    for u in dict.fromkeys(cands):
        u = _norm_url(u or "").split("?")[0]
        if u.startswith("http"):
            page["_hd"] = [u]
            return [u]
    return []


def _resolve_samakal_img(page):
    url = page.get("_page_url")
    if not url or page.get("_hd"):
        return page.get("_hd") or []
    html = get(url, timeout=45).decode("utf-8", "replace")
    m = (re.search(r'<img[^>]*class="[^"]*mainPage[^"]*"[^>]*src="([^"]+)"', html)
         or re.search(r'<img[^>]*src="([^"]+)"[^>]*class="[^"]*mainPage[^"]*"', html))
    if not m:
        m = re.search(r'(https?://epaper\.samakal\.com/[^"\']*uploads/epaper/[^"\']+/pages/[^"\']+\.(?:jpg|jpeg|png))', html, re.I)
    if m:
        img = _norm_url(m.group(1))
        page["_hd"] = [img]
        return [img]
    return []


def fetch_manifest(cfg, date_str):
    """Normalized page rows for either adapter kind."""
    if cfg["kind"] == "ewmg":
        try:
            return _ewmg_manifest(cfg, date_str)
        except Exception as e:
            # Hard wall like login_required: a WAF-blocked or absent
            # feed must never burn the 45-min completeness deadline.
            raise IOError(f"login_required (Daily Tribune: {str(e)[:80]})")
    skip_proxy = _SKIP_PROXY or (cfg["id"] in _PROXY_LOCKED)
    if cfg["kind"] == "newspro":
        if not skip_proxy:
            try:
                rows = get_json(
                    f"{BASE}{cfg['pages']}?editionid={cfg['edition']}"
                    f"&editiondate={date_str}")
                if isinstance(rows, list) and rows:
                    cfg["_direct_active"] = False
                    return rows
                raise IOError("empty manifest")
            except Exception as e:
                if "login_required" in str(e):
                    _PROXY_LOCKED.add(cfg["id"])
                if not cfg.get("direct"):
                    raise
        if not cfg.get("direct"):
            raise IOError("login_required (no direct fallback)")
        # Direct publisher fallback (vercel proxy login_required):
        # homepage embeds today's full manifest JSON; hotspot and
        # story endpoints live under {direct}/Home/...
        if cfg.get("epfs"):
            rows = _epfs_manifest(cfg, date_str)
            cfg["_direct_active"] = True
            print(f"  {cfg['label']}: epfs direct {len(rows)} pages")
            return rows
        if date_str != today_dhaka():
            raise IOError("login_required on proxy; direct homepage only serves today")
        html = get(cfg["direct"] + "/", timeout=45).decode(
            "utf-8", "replace")
        rows = []
        for m in re.finditer(
                r'\{"contentdetails":\[\].*?"lblHeader":null\}', html):
            try:
                row = json.loads(m.group(0))
            except Exception:
                continue
            if row.get("EditionDate") in (None, date_str):
                rows.append(row)
        if not rows:
            raise IOError("direct manifest empty")
        cfg["_direct_active"] = True
        print(f"  {cfg['label']}: direct manifest {len(rows)} pages")
        return rows
    # popup kind: {status, pages:[{number,name,id,link,thumb}]}
    if not skip_proxy:
        try:
            data = get_json(f"{BASE}/{cfg['slug']}/api/get_pages/{iso_date(date_str)}")
            rows = data.get("pages") if isinstance(data, dict) else None
            if not rows:
                raise IOError(f"empty manifest: {str(data)[:80]}")
            out = []
            for r in rows:
                link = (r.get("link") or "").replace("\\/", "/")
                # styles/page_mapper/public/... -> original full-res file
                hd = re.sub(r"/styles/[^/]+/public/", "/", link).split("?")[0]
                out.append({
                    "PageId": r.get("id"),
                    "PageNo": r.get("number"),
                    "NewsProPageTitle": r.get("name") or "",
                    "EditionID": 1,
                    "_hd": [u for u in (hd, link) if u.startswith("http")],
                })
            cfg["_direct_active"] = False
            return out
        except Exception as e:
            if "login_required" in str(e):
                _PROXY_LOCKED.add(cfg["id"])
            if cfg["id"] == "samakal" and cfg.get("direct"):
                return _samakal_manifest(cfg, date_str)
            raise
    if cfg["id"] == "samakal" and cfg.get("direct"):
        return _samakal_manifest(cfg, date_str)
    raise IOError("login_required (no direct fallback)")


def dump_pages(date_str, paper_ids):
    if os.environ.get("EPAPER_DISCOVER") != "1":
        return
    for pid in paper_ids:
        cfg = PAPER_BY_ID[pid]
        try:
            rows = fetch_manifest(cfg, date_str)
        except Exception as e:
            print(f"[{cfg['label']}] {e}")
            continue
        print(f"[{cfg['label']}] {len(rows)} pages")
        for p in rows:
            print(f"   ed{p.get('EditionID')} p{p.get('PageNo')} "
                  f"id{p.get('PageId')} {p.get('NewsProPageTitle')!r}")


def collect(date_str, paper_ids):
    """Select slot pages. One paper failing never blocks the others."""
    dump_pages(date_str, paper_ids)
    items, missing, errors = [], [], {}
    for pid in paper_ids:
        cfg = PAPER_BY_ID.get(pid)
        if not cfg:
            missing.append(f"unknown paper {pid}")
            continue
        try:
            rows = fetch_manifest(cfg, date_str)
        except Exception as e:
            print(f"  {cfg['label']}: manifest failed: {str(e)[:90]}")
            errors[cfg["label"]] = str(e)[:120]
            missing += [f"{cfg['label']}/{s}" for s, _, opt in cfg["slots"]
                        if not opt]
            continue
        used = set()
        for slot, cands, optional in cfg["slots"]:
            p = pick(rows, cands, cfg.get("edition", 1), used)
            if p and not p.get("_hd") and p.get("_page_url"):
                try:
                    if p.get("_ewmg"):
                        _resolve_ewmg_img(p, cfg)
                    elif p.get("_direct_samakal"):
                        _resolve_samakal_img(p)
                except Exception as e:
                    print(f"  {cfg['label']}/{slot}: image lookup failed: {str(e)[:70]}")
            if not p or not hd_urls(cfg, p):
                if not optional:
                    missing.append(f"{cfg['label']}/{slot}")
                continue
            used.add(p.get("PageId"))
            print(f"  {cfg['label']} {slot}: p{p.get('PageNo')} "
                  f"id{p.get('PageId')} {p.get('NewsProPageTitle')!r}")
            items.append({"cfg": cfg, "slot": slot, "page": p,
                          "title": p.get("NewsProPageTitle") or slot,
                          "date": date_str})
    return items, missing, errors


def story_pic(api_prefix, sid, depth=3):
    seen = set()
    while sid and sid not in seen and depth > 0:
        seen.add(sid)
        depth -= 1
        try:
            d = get_json(f"{api_prefix}/getstorydetail?Storyid={sid}")
        except Exception:
            return None
        p = (d.get("filepathstorypic") or "").replace("\\", "/")
        if p.startswith("http"):
            return p
        sid = d.get("LinkedStoryId") or 0
    return None


def _dedupe_links(links):
    """Drop exact duplicates and rects fully covered by a same-URL rect.
    Smaller rects last so they sit on top in PDF annotation order."""
    seen, out = set(), []
    for lk in links:
        key = (round(lk[0]), round(lk[1]), round(lk[2]), round(lk[3]), lk[4])
        if key not in seen:
            seen.add(key)
            out.append(lk)
    out.sort(key=lambda l: -((l[2] - l[0]) * (l[3] - l[1])))
    kept = []
    for lk in out:
        covered = any(
            k[4] == lk[4] and k[0] <= lk[0] and k[1] <= lk[1]
            and k[2] >= lk[2] and k[3] >= lk[3] and k is not lk
            for k in kept)
        if not covered:
            kept.append(lk)
    return kept


def page_links(it, w, h, tries=3):
    """-> (links, total_rectangles). Retries empty AND partial pages,
    keeps the best attempt; a page is only done at links == total."""
    cfg, page = it["cfg"], it["page"]
    best, best_total = [], 0
    for attempt in range(tries):
        links, total = (_ewmg_links(it, w, h) if cfg["kind"] == "ewmg"
                        else (_popup_links(it, w, h) if cfg["kind"] == "popup"
                              else _newspro_links(it, w, h)))
        links = _dedupe_links(links)
        if len(links) > len(best):
            best, best_total = links, max(total, best_total)
        if total and len(links) >= total:
            break
        if attempt + 1 < tries:
            time.sleep(4 + 4 * attempt)
    print(f"    {cfg['label']}/{it['slot']}: "
          f"{len(best)}/{best_total} rectangles linked")
    return best, best_total


def _url_matches_date(url, date_str):
    """Reject recycled picture IDs whose path clearly belongs to another date."""
    m = re.search(r"[/\\](20\d{2})[/\\](\d{2})[/\\](\d{2})[/\\]", url or "")
    if not m:
        return True
    d, mo, y = date_str.split("/")
    return (m.group(1), m.group(2), m.group(3)) == (y, mo, d)


def _newspro_links(it, w, h):
    cfg, page = it["cfg"], it["page"]
    use_direct = cfg.get("_direct_active") or _SKIP_PROXY or (cfg["id"] in _PROXY_LOCKED)
    api = (cfg["direct"] + "/Home" if (use_direct and cfg.get("direct"))
           else BASE + cfg["api"])
    pw = float(page.get("PageWidth") or page.get("pageImageWidth") or w)
    ph = float(page.get("PageHeight") or page.get("pageImageHeight") or h)
    sx, sy = w / pw, h / ph
    try:
        hs = get_json(f"{api}/getingRectangleObject?pageid={page['PageId']}")
    except Exception as e:
        if (not use_direct) and cfg.get("direct") and "login_required" in str(e):
            _PROXY_LOCKED.add(cfg["id"])
            cfg["_direct_active"] = True
            api = cfg["direct"] + "/Home"
            try:
                hs = get_json(f"{api}/getingRectangleObject?pageid={page['PageId']}")
            except Exception as e2:
                print(f"    hotspots failed: {str(e2)[:60]}")
                return [], 0
        else:
            print(f"    hotspots failed: {str(e)[:60]}")
            return [], 0
    hs = hs if isinstance(hs, list) else []

    def resolve(x):
        for key in ("Url", "Link", "StoryUrl", "ArticleUrl",
                    "ImagePath", "filepathstorypic", "FilePath"):
            link = (x.get(key) or "").replace("\\", "/")
            if link.startswith("http") and _url_matches_date(link, it["date"]):
                return link  # valid URL counts even if HaveLink is false
        if x.get("ObjectId"):
            # ObjectType is unreliable upstream; try story, then picture.
            pic = story_pic(api, x["ObjectId"])
            if pic and _url_matches_date(pic, it["date"]):
                return pic
            try:
                d = get_json(f"{api}/getpicturedetail?Pic_id={x['ObjectId']}")
                p = (d.get("ImagePath") or "").replace("\\", "/")
                if p.startswith("http") and _url_matches_date(p, it["date"]):
                    return p
            except Exception:
                return None
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        urls = list(ex.map(resolve, hs))
    out = []
    for x, url in zip(hs, urls):
        if not url:
            continue
        try:
            x0 = float(x["Rect_Left"]) * sx
            x1 = float(x["Rect_Right"]) * sx
            y0 = float(x["Rect_Top"]) * sy
            y1 = float(x["Rect_Bottom"]) * sy
        except Exception:
            continue
        x0, x1 = max(0.0, min(x0, x1)), min(w, max(x0, x1))
        y0, y1 = max(0.0, min(y0, y1)), min(h, max(y0, y1))
        if x1 - x0 >= 10 and y1 - y0 >= 10:
            out.append((x0, y0, x1, y1, url))
    return out, len(hs)


def _ewmg_links(it, w, h):
    """East West Media viewer API not located yet; pages carry no links."""
    return [], 0


def _samakal_links(it, w, h):
    cfg, page = it["cfg"], it["page"]
    iso = iso_date(it["date"])
    url = f"{cfg['direct']}/ajax-get-page-areas/{iso}/nogor-edition/{page['PageNo']}/{int(w)}/{int(h)}"
    try:
        rows = get_json(url)
    except Exception as e:
        print(f"    samakal hotspots failed: {str(e)[:60]}")
        return [], 0
    if not isinstance(rows, list):
        return [], 0
    out = []
    for x in rows:
        if not isinstance(x, dict):
            continue
        # Prefer detailUrl when article continues on another page, else crop image.
        link = (_norm_url(x.get("detailUrl")) if x.get("relatedImage")
                else _norm_url(x.get("processedImage") or x.get("detailUrl")))
        if not link.startswith("http"):
            continue
        try:
            x0, y0, x1, y1 = [float(v) for v in (x.get("processedCoords") or "").split(",")[:4]]
        except Exception:
            continue
        x0, x1 = max(0.0, min(x0, x1)), min(w, max(x0, x1))
        y0, y1 = max(0.0, min(y0, y1)), min(h, max(y0, y1))
        if x1 - x0 >= 10 and y1 - y0 >= 10:
            out.append((x0, y0, x1, y1, link))
    return out, len(rows)


def _popup_links(it, w, h):
    cfg, page = it["cfg"], it["page"]
    if page.get("_direct_samakal"):
        return _samakal_links(it, w, h)
    url = (f"{BASE}/{cfg['slug']}/api/popup_list/"
           f"{iso_date(it['date'])}/{page['PageId']}")
    try:
        data = get_json(url)
    except Exception as e:
        print(f"    hotspots failed: {str(e)[:60]}")
        return [], 0
    rows = list(data.values()) if isinstance(data, dict) else (
        data if isinstance(data, list) else [])
    scale = w / 1000.0  # coords normalized to width 1000, same both axes
    out = []
    for x in rows:
        if not isinstance(x, dict):
            continue
        # Prefer the full article URL, then the article crop image.
        link = ""
        for key in ("news_link", "link", "link2"):
            v = (x.get(key) or "").replace("\\/", "/")
            if v.startswith("http"):
                link = v
                break
        if not link:
            continue
        try:
            x0 = float(x["x"]) * scale
            y0 = float(x["y"]) * scale
            x1 = x0 + float(x["width"]) * scale
            y1 = y0 + float(x["height"]) * scale
        except Exception:
            continue
        x0, x1 = max(0.0, x0), min(w, x1)
        y0, y1 = max(0.0, y0), min(h, y1)
        if x1 - x0 >= 10 and y1 - y0 >= 10:
            out.append((x0, y0, x1, y1, link))
    return out, len(rows)


LADDER = [
    (1600, 85), (1500, 84), (1400, 84), (1350, 83), (1300, 82),
    (1250, 82), (1200, 83), (1100, 85), (1000, 86), (950, 86), (900, 88),
    (800, 75), (700, 70),
]


def encode_page(it, width, quality):
    from PIL import Image, ImageFilter

    im = Image.open(io.BytesIO(it["blob"]))
    if im.mode != "RGB":
        im = im.convert("RGB")
    w0, h0 = im.size
    if width and w0 > width:
        im = im.resize((width, max(1, round(h0 * width / w0))), Image.LANCZOS)
        im = im.filter(ImageFilter.UnsharpMask(radius=1.2, percent=85, threshold=2))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True,
            subsampling=2, progressive=False)
    return buf.getvalue()


def build_pdf(items, path, target_w=595.0, title="E-papers"):
    from reportlab import rl_config

    rl_config.useA85 = 0
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(path)
    c.setTitle(title)
    c.setAuthor("sys-probe e-paper")

    def name(it):  # ASCII: the built-in PDF font has no Bangla
        return f"{it['cfg']['label']} - {it['slot'].replace('weekly-', '').title()}"

    # Clickable index first.
    W, H, FOOT = target_w, 842.0, 24.0
    c.setPageSize((W, H))
    c.bookmarkPage("index")
    c.addOutlineEntry("Index", "index", level=0)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(40, H - 50, title)
    step = min(28.0, (H - 120) / max(1, len(items)))
    c.setFont("Helvetica", min(14.0, step * 0.6))
    for k, it in enumerate(items):
        y = H - 90 - k * step
        c.drawString(40, y, f"{k + 1}.  {name(it)}")
        c.linkRect("", "p%d" % it["n"], (36, y - 5, W - 36, y + step - 7), thickness=0)
    c.showPage()
    for it in items:
        w, h = it["size"]
        s = target_w / float(w)
        # A strip under the scan holds the back link, so nothing overlaps.
        c.setPageSize((w * s, h * s + FOOT))
        blob = it.get("enc") or it["blob"]
        c.drawImage(ImageReader(io.BytesIO(blob)), 0, FOOT, w * s, h * s)
        for x0, y0, x1, y1, url in it["links"]:
            c.linkURL(url, (x0 * s, (h - y1) * s + FOOT, x1 * s, (h - y0) * s + FOOT),
                      relative=0, thickness=0)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(10, 8, "< Index")
        c.linkRect("", "index", (4, 2, 80, FOOT - 2), thickness=0)
        key = "p%d" % it["n"]
        c.bookmarkPage(key)
        c.addOutlineEntry(name(it), key, level=0)
        c.showPage()
    c.save()


def discover_chat(token):
    if not token:
        return ""
    try:
        d = get_json(
            f"https://api.telegram.org/bot{token}/getUpdates?offset=-1&limit=1", 20)
    except Exception:
        return ""
    for u in reversed(d.get("result") or []):
        for k in ("message", "edited_message", "channel_post"):
            c = (u.get(k) or {}).get("chat") or {}
            if c.get("id"):
                return str(c["id"])
    return ""


def send_document(chat, blob, filename, caption, mime="application/pdf",
                  token=None):
    token = token or TG_TOKEN
    if not (token and chat):
        print(f"[DRY-RUN] {filename} ({len(blob) // 1024} KB) {caption}")
        return True
    bnd = "----epaper" + os.urandom(8).hex()
    body = (
        f"--{bnd}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat}\r\n"
        f"--{bnd}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption[:900]}\r\n"
        f"--{bnd}\r\nContent-Disposition: form-data; name=\"document\"; "
        f"filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n"
    ).encode() + blob + f"\r\n--{bnd}--\r\n".encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={bnd}"},
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.status == 200


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except Exception as e:
        print("state save failed:", str(e)[:80])


def _build_once(paper_ids, date_str):
    """One collect+fetch+links pass. -> (built, missing, errors)"""
    from PIL import Image
    items, missing, errors = collect(date_str, paper_ids)
    if not items:
        return [], missing, errors

    def fetch(it):
        try:
            return it, fetch_best(hd_urls(it["cfg"], it["page"]))
        except Exception as e:
            return it, (None, f"{it['cfg']['label']}/{it['slot']} {str(e)[:50]}")

    built = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for it, (blob, used) in ex.map(fetch, items):
            if blob is None:
                missing.append(used)
                continue
            built.append({
                "n": len(built) + 1,
                "size": Image.open(io.BytesIO(blob)).size,
                "blob": blob, "used": used, "page": it["page"],
                "cfg": it["cfg"], "slot": it["slot"], "title": it["title"],
                "date": date_str,
                "label": f"{it['cfg']['label']} - {it['title']}",
            })
    if not built:
        return [], missing, errors

    def links(it):
        w, h = it["size"]
        return page_links(it, w, h)

    with ThreadPoolExecutor(max_workers=6) as ex:
        for it, (lk, total) in zip(built, ex.map(links, built)):
            it["links"], it["rects"] = lk, total
    return built, missing, errors


def _score(built, missing):
    return (len(built) * 10000
            + sum(len(x["links"]) for x in built)
            - len(missing) * 100)


def build_for(paper_ids, date_str, retries=1, wait=180, deadline_min=None):
    """Build one PDF for a paper set. COMPLETENESS GATE: an attempt is
    only accepted when every non-optional slot is present AND every
    page has links == rectangles. Otherwise retry (upstream flaps:
    DS 502, hotspot timeouts) until EPAPER_DEADLINE_MIN, keeping the
    best attempt, then send that best once — never an incomplete file
    early plus a repeat later. A hard login_required upstream (TBS
    paywall) stops blocking after 2 attempts and is named in caption.
    deadline_min overrides the env for interactive builds (bot /epaper
    must feel immediate, not wait out the broadcast's 45 min).
    -> dict(blob, filename, caption, pages, missing, links, rects)"""
    paper_ids = [p for p in paper_ids if p in PAPER_BY_ID] or list(DEFAULT_PREFS)
    deadline_min = deadline_min if deadline_min is not None else float(
        os.environ.get("EPAPER_DEADLINE_MIN", "45"))
    deadline = time.time() + deadline_min * 60
    best, best_missing, best_errors = [], [], {}
    attempt = 0
    while True:
        attempt += 1
        built, missing, errors = _build_once(paper_ids, date_str)
        if _score(built, missing) > _score(best, best_missing):
            best, best_missing, best_errors = built, missing, errors
        nolink = [it for it in built
              if not it["links"] and not it["cfg"].get("nolinks_ok")]
        partial = [it for it in built
                   if it["links"] and len(it["links"]) < it["rects"]]
        # Hard walls (auth/WAF/geo blocks) must never burn the deadline;
        # bare codes count: the proxies and direct sites speak 401/403/429.
        _hard_markers = ("login_required", "unauthorized", "forbidden",
                         "not_found", "Too Many Requests", "403", "401", "429")
        hard = {k: v for k, v in errors.items()
                if any(m in v for m in _hard_markers)}
        hard_missing = [m for m in missing
                        if m.rsplit("/", 1)[0] in hard]
        soft_missing = [m for m in missing if m not in hard_missing]
        perfect = built and not missing and not nolink and not partial
        acceptable = (built and not soft_missing and not nolink
                      and not partial and attempt >= 2)
        print(f"attempt {attempt}: {len(built)} pages, "
              f"missing={missing}, nolink={len(nolink)}, "
              f"partial={len(partial)}, errors={errors}")
        if perfect or acceptable:
            break
        # Section simply not published today (manifest fine, links
        # complete, only slot titles absent): a few retries for late
        # publishing, then send named-missing instead of holding the
        # full deadline (e.g. DS Sunday has no International page).
        soft_errors = {k: v for k, v in errors.items() if k not in hard}
        if (built and soft_missing and not nolink and not partial
                and not soft_errors and attempt >= 3):
            print("only unpublished sections missing; sending best once")
            break
        if attempt >= max(1, retries) and time.time() + wait > deadline:
            print("deadline reached; sending best attempt once")
            break
        if time.time() >= deadline:
            break
        time.sleep(min(wait, max(5, deadline - time.time())))
    built, missing, errors = best, best_missing, best_errors
    if not built:
        print(f"no pages collected for {paper_ids} on {date_str}")
        return None
    for i, it in enumerate(built):
        it["n"] = i + 1
    nolink = [f"{it['cfg']['label']}/{it['slot']}"
              for it in built if not it["links"]]
    nlinks = sum(len(x["links"]) for x in built)
    nrects = sum(x["rects"] for x in built)

    budget = int(float(os.environ.get("EPAPER_MAX_MB", "15")) * 1024 * 1024)
    cache = {}

    def enc_at(i):
        if i not in cache:
            w, q = LADDER[i]
            cache[i] = [(it, encode_page(it, w, q)) for it in built]
        return cache[i]

    i = 4
    while True:
        width, q = LADDER[i]
        enc = enc_at(i)
        total = sum(len(b) for _, b in enc)
        print(f"  {width}px q{q}: {total // 1024} KB")
        if total > budget:
            if i + 1 >= len(LADDER):
                break
            i += 1
            continue
        if i > 0:
            up = enc_at(i - 1)
            if sum(len(b) for _, b in up) <= budget:
                i -= 1
                enc = up
                width, q = LADDER[i]
        break
    for it, b in enc:
        it["enc"] = b

    suffix = "" if set(paper_ids) == set(DEFAULT_PREFS) else (
        "-" + "-".join(paper_ids))
    filename = "epapers-" + date_str.replace("/", "-") + suffix + ".pdf"
    path = os.path.join(HERE, filename)
    build_pdf(built, path, title=f"E-papers {date_str}")
    blob = open(path, "rb").read()
    size = len(blob)
    os.unlink(path)

    counts = {}
    for it in built:
        counts[it["cfg"]["label"]] = counts.get(it["cfg"]["label"], 0) + 1
    cap = (f"E-papers {date_str} - {len(built)} pages at {width}px, "
           f"{size / 1048576:.1f} MB, {nlinks}/{nrects} article links.\n"
           + ", ".join(f"{k} x{v}" for k, v in counts.items()))
    if missing:
        cap += "\nMissing: " + ", ".join(missing)
    for label, err in errors.items():
        cap += f"\n{label} upstream: {err}"
    partial = [f"{it['cfg']['label']}/{it['slot']} {len(it['links'])}/{it['rects']}"
               for it in built if it["links"] and len(it["links"]) < it["rects"]]
    if partial:
        cap += "\nSome links unresolved: " + ", ".join(partial)
    if nolink:
        cap += "\nNo links on: " + ", ".join(nolink)
    return {"blob": blob, "filename": filename, "caption": cap,
            "pages": len(built), "missing": missing,
            "links": nlinks, "rects": nrects}

def _pending(db, date_str, cap):
    out = []
    if not (db and EB):
        return out
    for cid in EB.subscribers(db):
        u = (db.get("users") or {}).get(cid) or {}
        if u.get("last_sent") == date_str:
            continue
        if u.get("last_fail") == date_str and int(u.get("fails") or 0) >= 3:
            continue
        out.append(cid)
        if len(out) >= cap:
            break
    return out


def _ctx(db):
    return {
        "papers": [{"id": p["id"], "label": p["label"]} for p in PAPERS],
        "default_prefs": list(DEFAULT_PREFS),
        "admin_ids": admin_ids(),
        "status": status_text(),
        "epaper_now": lambda cid, pids, d: run(
            date_str=d or today_dhaka(), chat=cid, force=True,
            paper_ids=pids, token=EPAPER_TOKEN or TG_TOKEN),
    }


def run(date_str=None, chat=None, force=False, retries=1, wait=180,
        token=None, paper_ids=None):
    date_str = date_str or today_dhaka()
    st = load_state()
    dry = os.environ.get("EPAPER_DRY") == "1"
    explicit = chat is not None

    if not force and not explicit and not dry and st.get("last") == date_str:
        db = EB.load() if EB else None
        if not _pending(db, date_str, 1):
            print(f"already sent for {date_str}, skipping")
            return -1, 0, []

    if dry:
        pids = paper_ids or [p["id"] for p in PAPERS]
        built = build_for(pids, date_str, retries=retries, wait=wait)
        if not built:
            return 0, 0, ["no pages"]
        print(f"DRY RUN: {built['filename']} "
              f"{len(built['blob']) // 1024} KB\n{built['caption']}")
        return 1, built["pages"], built["missing"]

    if explicit:
        token = token or EPAPER_TOKEN or TG_TOKEN
        built = build_for(paper_ids or DEFAULT_PREFS, date_str,
                          retries=retries, wait=wait,
                          deadline_min=float(
                              os.environ.get("EPAPER_EXPLICIT_DEADLINE_MIN",
                                             "12")))
        if not built:
            return 0, 0, ["no pages"]
        try:
            ok = send_document(chat, built["blob"], built["filename"],
                               built["caption"], token=token)
        except Exception as e:
            print("send failed:", str(e)[:140])
            ok = False
        return (1 if ok else 0), built["pages"], built["missing"]

    # Broadcast: one PDF per preference group, 06:00 set unchanged by
    # default. A group that fails to build does not block other groups.
    token = token or EPAPER_TOKEN or TG_TOKEN
    db = EB.load() if EB else None
    if db is not None and db.get("_load_failed"):
        print("subscriber store not decrypted; broadcast aborted "
              "(check PROBE_KEY). Store left untouched.")
        return 0, 0, ["store locked"]
    if EB:
        EB.publish_commands(token)
    ctx = _ctx(db)
    if db is None or not EB.subscribers(db):
        chat = EPAPER_CHAT or discover_chat(token)
        if not chat:
            print("e-paper: no subscribers yet, send /start to the e-paper bot")
            return 0, 0, ["chat"]
        if db is not None:
            u = db["users"].setdefault(str(chat), {
                "sub": True,
                "joined": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            u["sub"] = True

    # The study group always gets the daily PDF.
    if db is not None and EPAPER_CHAT:
        g = db["users"].setdefault(str(EPAPER_CHAT), {"sub": True})
        g.setdefault("id", str(EPAPER_CHAT))

    batch = int(os.environ.get("EPAPER_MAX_SEND", "15") or 15)
    gap = float(os.environ.get("EPAPER_SEND_GAP", "2.5"))
    targets = list(dict.fromkeys(
        _pending(db, date_str, batch) if db else [str(chat)]))
    groups = {}
    for cid in targets:
        u = (db.get("users") or {}).get(cid) or {} if db else {}
        prefs = tuple(EB.user_prefs(u, ctx)) if EB else tuple(DEFAULT_PREFS)
        groups.setdefault(prefs, []).append(cid)
    print(f"broadcast: {len(targets)} recipient(s) in {len(groups)} "
          f"preference group(s)")

    sent_ok, failed, pages, missing_all = 0, 0, 0, []
    for prefs, cids in groups.items():
        built = build_for(list(prefs), date_str, retries=retries, wait=wait)
        if not built:
            missing_all.append("build failed: " + ",".join(prefs))
            failed += len(cids)
            continue
        pages = max(pages, built["pages"])
        missing_all += built["missing"]
        for cid in cids:
            u = db["users"].setdefault(cid, {}) if db else {}
            try:
                ok = send_document(cid, built["blob"], built["filename"],
                                   built["caption"], token=token)
            except Exception as e:
                ok = False
                print(f"  {cid}: {str(e)[:90]}")
            if ok:
                u["last_sent"] = date_str
                u["fails"] = 0
                sent_ok += 1
                if EB and db is not None:
                    EB.bump(db, "pdf_sent")
            else:
                u["last_fail"] = date_str
                u["fails"] = int(u.get("fails") or 0) + 1
                failed += 1
            if EB and db is not None:
                EB.save(db)
            time.sleep(gap)
    if db is not None:
        db.setdefault("totals", {})["last_broadcast"] = {
            "date": date_str, "sent": sent_ok, "failed": failed}
        EB.save(db)
    print(f"broadcast done: sent={sent_ok} failed={failed}")

    if sent_ok and not _pending(db, date_str, 1):
        st["last"] = date_str
        st["sent_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        st["pages"] = pages
        save_state(st)
    return (1 if sent_ok else 0), pages, missing_all


def status_text():
    st = load_state()
    try:
        db = EB.load() if EB else {}
    except Exception:
        db = {}
    subs = len(EB.subscribers(db)) if (EB and db) else 0
    papers = ", ".join(p["label"] for p in PAPERS)
    return (f"last send: {st.get('last') or 'never'}"
            + (f" at {st.get('sent_at')}" if st.get("sent_at") else "")
            + f"\npages {st.get('pages') or '?'}, subscribers {subs}"
            + f"\npapers available: {papers}"
            + "\n/papers to choose yours, /get to pull one now")


def tick():
    """Answer bot commands; safe to call on every probe run."""
    if not EB:
        return
    token = EPAPER_TOKEN or TG_TOKEN
    if not token:
        return
    db = EB.load()
    if db.get("_load_failed"):
        print("epaper bot tick skipped: store not decrypted (PROBE_KEY?)")
        return
    try:
        EB.poll(token, db, _ctx(db))
    finally:
        EB.save(db)


def maybe_daily():
    """Called from the probe: first run after 06:00 Dhaka wins."""
    try:
        tick()
    except Exception as e:
        print("epaper bot tick failed:", str(e)[:120])

    g = time.gmtime(time.time() + 6 * 3600)
    if g.tm_hour < 6 or g.tm_hour >= 13:
        return
    date_str = today_dhaka()
    if load_state().get("last") == date_str:
        if not (EB and _pending(EB.load(), date_str, 1)):
            return
        if g.tm_min % 10 > 1:
            return
    print("daily epaper trigger")
    run(date_str=date_str, retries=8, wait=90)


def main():
    date_str = sys.argv[1] if len(sys.argv) > 1 else None
    retries = int(os.environ.get("EPAPER_RETRIES", "1"))
    force = os.environ.get("EPAPER_FORCE") == "1"
    papers_env = os.environ.get("EPAPER_PAPERS", "").strip()
    paper_ids = [p.strip() for p in papers_env.split(",") if p.strip()] or None
    sent, total, missing = run(date_str=date_str, retries=retries,
                               force=force, paper_ids=paper_ids)
    if missing:
        print("missing:", "; ".join(missing))
    if sent == -1:
        return 0
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
