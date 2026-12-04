#!/usr/bin/env python3
"""Regenerate feed/listings.json (PUBLIC, preview only) and the PRIVATE full-file export.

Schema v3 (2026-10-30): the public feed carries ONLY the free preview layer of every listing
(id, name, grade, layer, kind, tier, storyCategory, address, place, price, status, url, lat/lon,
logged/lastChecked, priority, summary, facts, loreTeaser, sample images and a few enum flags).
The locked full file (full story/hook, history, timeline, citation + sources, full lore, ownership
chain, the Strong Story long-text fields, every non-sample image, the dossier) is written only to
/workspace/twisted-deeds/_build/listings_full.json, outside this repo and never committed.
check_locked() fails the publish if any locked field or locked text reaches the public feed.

Inputs (since 2026-11-04 the Google Sheet is the only sheet source; the archived xlsx is never read or written)
  * baseline/fielddesk_listings.json  - Field Desk's built-in listings (never edited here)
  * the Google Sheet 'Twisted History Master Sheet', via the validated local cache
    /workspace/twisted-deeds/_build/sheet_cache/master.csv (refreshed by the agent; see _build/sheet_cache_check.py)
  * the private sidecar /workspace/twisted-deeds/_data/sidecar.json (priority, Story Tier, MLS numbers, internal notes)
  The sheet WINS for every public field it carries (name, address, place, price, url, status, lastChecked, grade,
  layer/kind/storyCategory, facts, loreTeaser, summary, lat/lon, geo); differences from the derived value are reported.
  Script write-backs (Listing Photos) go to _build/sheet_outbox.json, which the agent applies through the connector.

Steps: build -> validate schema -> enforce exclusions -> write only if the
listings changed -> git commit + push (unless --no-push).

Exclusions enforced (the script exits non-zero if any is violated):
  * US only (place must end in a US state code)
  * no Field Notes column content
  * no MLS numbers (from the MLS # column) or "MLS ####" text in anything we add
  * no internal scores (Triple D, Death/Diseased/Stigma, Confidence, Acquisition, Priority Score)
  * nothing from _build/properties_internal.json (used only as a deny-list, never as a source)
  * no listing URL or source link that contains an MLS number (case-insensitive)

Schema v2 (2026-10-30): every listing carries `tier` (1 = Triple-D, 2 = Strong Story) and
`storyCategory`. Tier 2 rows use grade "story" and the layers oddity/folklore/attraction/heritage
(or blight for long-vacant). Tier 1 always outranks Tier 2: Tier 2 priorities are rescaled into
0..(lowest Tier 1 priority - 1) and validation fails otherwise. Tier 1 priorities are never changed.

Heritage Homes (2026-11-01): a fully SEPARATE collection (100+ years continuous ownership by one family,
substantially original structure, documented chain). Sheet columns BI-BQ. Heritage-only rows (Heritage Cross-link
= "Heritage only") become tier 3 / grade "heritage" / storyCategory "heritage-home" / collection "heritage" and are
written to feed/heritage.json, NEVER to feed/listings.json, so no core count, list, map, pack or rank changes.
Core rows that also qualify keep their tier and gain the optional `heritage` object (cross-link only).
"""
import argparse, csv, glob, hashlib, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE = os.path.join(REPO, "baseline", "fielddesk_listings.json")
FEED = os.path.join(REPO, "feed", "listings.json")
DEFAULT_SHEET_CACHE = "/workspace/twisted-deeds/_build/sheet_cache/master.csv"   # Google Sheet cache (agent-refreshed)
TD_BUILD = "/workspace/twisted-deeds/_build"
ARCHIVED_XLSX_RE = re.compile(r"\.xls[xm]?$", re.I)
DEFAULT_INTERNAL = "/workspace/twisted-deeds/_build/properties_internal.json"
DEFAULT_MAP_LAYERS = "/workspace/twisted-deeds/map_layers.csv"
GEOCACHE = os.path.join(REPO, "baseline", "geocode_cache.json")
NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "twisted-deeds-feed/1.0 (+https://github.com/GrymmDupp/twisted-deeds-feed)"
GEO_ATTRIBUTION = "Geocoding: OpenStreetMap Nominatim, (c) OpenStreetMap contributors, ODbL"
US_BBOX = (17.0, 72.0, -180.0, -60.0)  # lat min/max, lon min/max (US incl. AK/HI/PR)
FEED_URL = "https://grymmdupp.github.io/twisted-deeds-feed/feed/listings.json"
HERITAGE_FEED = os.path.join(REPO, "feed", "heritage.json")      # separate Heritage Homes collection (only when non-empty)
HERITAGE_URL = "https://grymmdupp.github.io/twisted-deeds-feed/feed/heritage.json"
ARCHIVE_FEED = os.path.join(REPO, "feed", "archive.json")        # The Archive shelf (places NOT for sale; only when non-empty)
ARCHIVE_URL = "https://grymmdupp.github.io/twisted-deeds-feed/feed/archive.json"
FULL_OUT = "/workspace/twisted-deeds/_build/listings_full.json"   # PRIVATE; never inside the repo, never committed
ADDED_AT = os.path.join(REPO, "baseline", "added_at.json")     # first-seen date per listing id (stable, tracked)
STATUS_CHANGES = os.path.join(REPO, "baseline", "status_changes.json")  # {id: {status, since}} last status + when it changed (tracked)
STATUS_TRACKING = "/workspace/twisted-deeds/_build/status_tracking.json"  # PRIVATE; written by _build/status_rules.py
OVERRIDES = os.path.join(REPO, "baseline", "overrides.json")      # verified price/url corrections (any listing)
SCOUTING = os.path.join(REPO, "scouting_focus.json")              # optional current scouting focus (edit when it rotates)
DOSSIER_DIR = "/workspace/twisted-deeds/dossiers"                 # not exported yet (internal scores inside); see SCHEMA.md

US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
LAYER_MAP = {"mortuary/funerary": "mortuary", "paranormal/spectral": "spectral", "prohibition/vice": "vice",
             "murder/mayhem": "mayhem", "blight/abandonment": "blight",
             # schema v2 Tier 2 layers
             "architecture/oddity": "oddity", "folklore/legend": "folklore",
             "failed attraction/closed institution": "attraction", "historic/heritage": "heritage"}
SCHEMA_VERSION = 3
# Enum values added in schema v2 (the baseline file is never edited, so they are declared here).
ENUM_EXT = {
    "grade": [{"id": "story", "label": "Strong Story (Tier 2)"},
              {"id": "heritage", "label": "Heritage Home (separate collection, 2026-11-01)"}],
    "layer": [{"id": "oddity", "label": "Architecture / Oddity", "color": "#008080"},
              {"id": "folklore", "label": "Folklore / Legend", "color": "#8A9A5B"},
              {"id": "attraction", "label": "Failed Attraction / Closed Institution", "color": "#CC5500"},
              {"id": "heritage", "label": "Historic / Heritage", "color": "#A67C00"}],
    # 2026-10-31: listing page unreachable/delisted 7+ days (see _build/status_rules.py)
    "status": ["Off market", "Archive"],
    "tier": [{"id": 1, "label": "Tier 1 - Twisted Deed"}, {"id": 2, "label": "Tier 2 - Strong Story"},
             {"id": 3, "label": "Heritage Homes - separate collection (never ranked with or counted in Tier 1/2)"}],
    "storyCategory": [{"id": "triple-d", "label": "Twisted Deed"},
                      {"id": "oddity", "label": "Architecture / Oddity"},
                      {"id": "long-vacant", "label": "Long-Vacant / Lore"},
                      {"id": "folklore", "label": "Folklore / Legend"},
                      {"id": "attraction", "label": "Failed Attraction / Closed Institution"},
                      {"id": "heritage", "label": "Historic / Heritage"},
                      {"id": "research", "label": "Research Depth"},
                      {"id": "heritage-home", "label": "Heritage Home (separate collection)"}],
    # 2026-11-01 Heritage Homes: separate collection + optional `heritage` object
    "collection": [{"id": "core", "label": "Core (default when absent)"}, {"id": "heritage", "label": "Heritage Homes only"},
                   {"id": "archive", "label": "The Archive (2026-11-16): verified places NOT for sale; feed/archive.json"}],
    "shelf": [{"id": "for-sale", "label": "For sale now (default when absent)"}, {"id": "archive", "label": "The Archive: not for sale"}],
    "heritageTier": [{"id": "century", "label": "Century (100+ years)", "min": 100},
                     {"id": "sesquicentennial", "label": "Sesquicentennial (150+ years)", "min": 150},
                     {"id": "bicentennial", "label": "Bicentennial (200+ years)", "min": 200}],
    "structureType": [{"id": "residence", "label": "Residence"}, {"id": "farm", "label": "Farm (reserved)"},
                      {"id": "commercial", "label": "Commercial (reserved)"}],
}
HERITAGE_KEYS = {"tier": str, "since": int, "years": int, "family": str, "structureType": str, "sourceCount": int}
HERITAGE_ERRS = []   # filled by map_row; any entry fails the publish
ARCHIVE_ERRS = []    # The Archive (2026-11-16): privacy / shape problems; any entry fails the publish
PRIVATE_HOME_IDS = set()   # Archive rows flagged private_home in the sidecar: must be town precision, never an exact pin
MEDIA_KEYS = {"show": str, "network": str, "season": int, "episode": int, "title": str, "year": int, "url": str}
PORTAL_HOST_RE = re.compile(r"zillow|redfin|realtor\.com|trulia|homes\.com|movoto|mls", re.I)
# a street address inside public text (house number + street word): never allowed on a town-precision Archive row
STREET_RE = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Z][\w.'-]*\s+){0,3}(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|Ct|Court|Way|Pl|Place|Hwy|Highway|Trl|Trail|Cir|Circle)\b\.?")


def heritage_tier(years):
    return "bicentennial" if years >= 200 else "sesquicentennial" if years >= 150 else "century" if years >= 100 else None


def heritage_from_row(row, mls_tokens):
    """Sheet BI-BQ -> (public heritage object, heritage_only flag, private extras). Only for Heritage Category = Yes."""
    name = row.get("name") or "?"
    xl = str(row.get("hXlink") or "").strip().lower()
    only = xl in ("", "heritage only") or str(row.get("storyTier") or "").strip().lower().startswith("heritage")
    if str(row.get("hCat") or "").strip().lower() != "yes":
        if xl == "heritage only" or str(row.get("storyTier") or "").strip().lower().startswith("heritage"):
            HERITAGE_ERRS.append(f"{name}: marked Heritage only but Heritage Category is not 'Yes' (unverified rows are not allowed)")
        return None, False, {}
    try:
        since = int(str(row.get("hSince") or "").strip()[:4])
    except ValueError:
        HERITAGE_ERRS.append(f"{name}: Heritage row needs Ownership Since (YYYY)"); return None, False, {}
    years = int(local_today()[:4]) - since
    tier = heritage_tier(years)
    if not tier:
        HERITAGE_ERRS.append(f"{name}: only {years} continuous years (100+ required)")
    try:
        sy = int(row.get("hYears")) if row.get("hYears") not in (None, "") else years
        if abs(sy - years) > 1:
            HERITAGE_ERRS.append(f"{name}: Continuous Years {sy} does not match Ownership Since {since} ({years})")
    except (TypeError, ValueError):
        HERITAGE_ERRS.append(f"{name}: Continuous Years is not a number")
    srcs = [x.strip() for x in str(row.get("hSources") or "").split("|") if x.strip()]
    if len(srcs) < 2:
        HERITAGE_ERRS.append(f"{name}: Heritage rows need 2+ ownership-chain sources (has {len(srcs)})")
    st = {"residence": "residence", "farm": "farm", "commercial": "commercial"}.get(str(row.get("hType") or "Residence").strip().lower())
    if not st:
        HERITAGE_ERRS.append(f"{name}: Structure Type must be Residence, Farm or Commercial")
    if not str(row.get("hNotes") or "").strip():
        HERITAGE_ERRS.append(f"{name}: Structure Originality Notes are required")
    h = {"tier": tier or "century", "since": since, "years": years, "structureType": st or "residence", "sourceCount": len(srcs)}
    fam = re.sub(r"\s+", " ", str(row.get("hFamily") or "")).strip()
    if fam:
        if re.search(r"\d|@", fam) or len(fam) > 60:
            HERITAGE_ERRS.append(f"{name}: Family Name must be a plain family surname")
        h["family"] = fam
    extra = {"heritageSources": [strip_mls(x, mls_tokens) for x in srcs],
             "structureOriginality": strip_mls(str(row.get("hNotes") or ""), mls_tokens)}
    return h, only, extra
STORY_CAT_MAP = {"triple-d": "triple-d", "architecture/oddity": "oddity", "long-vacant/lore": "long-vacant",
                 "folklore/legend": "folklore", "failed attraction/closed institution": "attraction",
                 "historic/heritage": "heritage", "research depth": "research"}
EXTRA_FIELDS = [("architectural_notes", "architecturalNotes"), ("vacancy_years", "vacancyYears"),
                ("folklore_type", "folkloreType"), ("failure_reason", "failureReason"),
                ("ownership_chain_summary", "ownershipChainSummary"), ("significance", "significanceNote")]
# story_depth_score is an internal score and is never read into the feed.
STATUS_MAP = {"verified active": "Active", "active": "Active", "pending": "Pending", "sold": "Sold",
              "stale": "Stale", "watch": "Watch", "off market": "Off market", "archive": "Archive"}


def status_of(v):
    v = (v or "").strip().lower()
    if v in STATUS_MAP:
        return STATUS_MAP[v]
    if v.startswith("verified active"):  # e.g. "Verified Active (2-step) 2026-10-30"
        return "Active"
    if v.startswith("archive"):          # e.g. "Archive 2026-12-01: written source + location confirmed"
        return "Archive"
    if v.startswith("off market"):       # e.g. "Off market 2026-11-07 (unreachable/delisted since 2026-10-31)"
        return "Off market"
    return STATUS_MAP.get(v.split(" ")[0], "Watch")
# Schema v3: the PUBLIC listing object. Anything not listed here is never published (allow-list).
REQUIRED = {"id": str, "name": str, "grade": str, "layer": str, "kind": str, "tier": int, "storyCategory": str,
            "address": str, "place": str, "price": str, "status": str, "url": str, "summary": str, "facts": str,
            "loreTeaser": str, "images": list, "priority": (int, float), "logged": str, "lastChecked": str,
            "dossier": bool, "lore": bool}
OPTIONAL = {"lat": (int, float), "lon": (int, float), "geo_precision": str, "geo_source": str, "significance": str,
            "lane": str, "quiet": bool, "soldOn": str, "bargain": bool, "ground": str, "figure": str,
            "community": bool, "grid": str, "addedAt": str, "statusChangedAt": str,
            "collection": str, "heritage": dict,
            "shelf": str, "media": list, "crew_featured": bool, "roadOnly": bool,
            # Archive area-only rows (2026-11-27): private homes at neighborhood precision and whole-township records.
            # lat/lon on these rows is a PRECOMPUTED public center (offset from the true point, chosen once on the box), never the site.
            "privateHome": bool, "area": str, "circle_mi": (int, float), "radiusM": (int, float), "area_outline": dict, "storyStatus": str}
AREA_PRECISIONS = ("neighborhood", "township")   # drawn as a circle (circle_mi wide) or an outline, never a pin
PUBLIC_KEYS = set(REQUIRED) | set(OPTIONAL)
PUBLIC_IMAGE_KEYS = {"id", "era", "caption", "source", "page", "rights"}
SAMPLE_RIGHTS = {"permission", "cleared"}          # broker/press "reference" images are never samples
# Listing photos (scripts/listing_photos.py, owner decision 2026-10-30): listing/alt-listing photos are HOTLINKED
# with a credit and a link back to the page they came from (never rehosted); public-domain / CC photos are
# downloaded into photos/ with licence + author. News photos are never used.
PHOTO_IMAGE_KEYS = {"id", "era", "caption", "url", "source", "credit", "image_type", "rights", "author", "license", "license_url"}
PHOTO_RIGHTS = {"hotlink", "public-domain", "cc", "illustration", "permission"}
IMAGE_TYPES = {"listing", "alt-listing", "public-domain", "cc", "illustration", "own"}   # "own" = Gussy & Grymm / Twisted History Tours photos, rights "permission" (t394u)
PHOTO_BASE_URL = "https://grymmdupp.github.io/twisted-deeds-feed/photos/"


def photo_errors(lid, im):
    """Validation for one photo entry in the public feed."""
    errs = []
    if set(im) - PHOTO_IMAGE_KEYS:
        errs.append(f"{lid}: photo {im.get('id')} has non-public keys {sorted(set(im) - PHOTO_IMAGE_KEYS)}")
    t = im.get("image_type")
    if t not in IMAGE_TYPES or im.get("rights") not in PHOTO_RIGHTS:
        errs.append(f"{lid}: photo {im.get('id')} bad image_type/rights {t}/{im.get('rights')}")
    if not str(im.get("url", "")).startswith("https://") and t != "illustration":
        errs.append(f"{lid}: photo {im.get('id')} url must be https")
    if not im.get("credit") or not str(im.get("source", "")).startswith("http"):
        errs.append(f"{lid}: photo {im.get('id')} needs credit + source link")
    if t in ("public-domain", "cc") and (not im.get("license") or not im.get("author") or not im["url"].startswith(PHOTO_BASE_URL)):
        errs.append(f"{lid}: free-licence photo {im.get('id')} needs license, author and a copy in photos/")
    if t in ("listing", "alt-listing") and str(im.get("url", "")).startswith(PHOTO_BASE_URL):
        errs.append(f"{lid}: listing photo {im.get('id')} must be hotlinked, not rehosted")
    from listing_photos import image_mls_hits      # MLS-style image / source / credit URLs fail the publish
    for h in image_mls_hits(im):
        errs.append(f"{lid}: photo {im.get('id')} has an MLS-style URL ({h})")
    if re.search(r"\bMLS\b\s*(?:#|No\.?|number)?\s*:?\s*[A-Z]*\d", str(im.get("credit", "")) + " " + str(im.get("caption", "")), re.I):
        errs.append(f"{lid}: photo {im.get('id')} credit/caption mentions an MLS number")
    return errs
# Locked (full-file) fields. check_locked() fails the publish if any of these keys appears anywhere in the feed.
LOCKED_KEYS = {"hook", "story", "history", "citation", "citations", "notes", "photo", "extra", "sources", "links",
               "timeline", "fullLore", "ownershipChain", "ownershipChainSummary", "ownership_chain",
               "architecturalNotes", "vacancyYears", "folkloreType", "failureReason", "significanceNote",
               "storyFields", "story_fields", "masterSheet", "dossierMd", "dossier_md", "fullFile", "full"}
SUMMARY_MAX, TEASER_MAX = 240, 160
FORBIDDEN_KEYS = {"fieldnotes", "field_notes", "mls", "mlsnumber", "scores", "score", "acqscore", "confidence",
                  "triplediscore", "tripled", "death", "diseased", "stigma", "prioritysscore", "priorityscore",
                  "ownershipnotes", "pricebrl", "fx", "sitevisit", "lat", "lon", "country",
                  "storydepth", "storydepthscore", "depth", "acquisitionscore"}
DEFAULT_PRIORITY = 50  # Field Desk's own default, used only when our Priority Score is blank


def norm_key(addr):
    a = addr.lower()
    m = re.match(r"\s*(\d+)[-\d]*\s+(?:[nsew]\.?\s+)?([a-z0-9]+)", a)
    z = re.search(r"(\d{5})(?:-\d{4})?\s*$", a)
    return (m.group(1), m.group(2), z.group(1) if z else "") if m else (a, "", "")


def same_place(a, b):
    ka, kb = norm_key(a), norm_key(b)
    if ka[:2] != kb[:2]:
        return False
    return not (ka[2] and kb[2] and ka[2] != kb[2])


def hyperlink_target(v):
    if not v:
        return ""
    m = re.search(r'HYPERLINK\(\s*"([^"]+)"', str(v))
    return m.group(1) if m else (str(v) if str(v).startswith("http") else "")


def grade_from_rating(b):
    b = b or ""
    if b.strip().lower() in ("sovereign", "death", "diseased", "split"):   # Google Sheet O holds the grade code
        return b.strip().lower()
    if "SOVEREIGN" in b.upper():
        return "sovereign"
    counts = {"death": b.count("\U0001F480"), "diseased": b.count("\u2623"), "split": b.count("\U0001F494")}
    best = max(counts.values())
    for g in ("death", "diseased", "split"):
        if counts[g] == best and best > 0:
            return g
    return "death"


def kind_from(name, price):
    t = f"{name} {price}".lower()
    if re.search(r"auction|acre|redevelopment|campus|training center|surplus", t) and "house" not in t:
        return "investment"
    if re.search(r"funeral home|restaurant|\binn\b|courthouse|jail|lodge|commercial|hospital|complex|business", t):
        return "commercial"
    return "house"


def strip_mls(text, mls_tokens):
    text = re.sub(r",?\s*\bMLS\b\s*#?\s*[A-Z]*\d[\w-]*", "", text)
    for tok in mls_tokens:
        text = text.replace(tok, "")
    return re.sub(r"\s{2,}", " ", re.sub(r"\s+,", ",", text)).strip()


def _sheet_source():
    if TD_BUILD not in sys.path:
        sys.path.insert(0, TD_BUILD)
    import sheet_source
    return sheet_source


def read_sheet(path):
    """Google Sheet cache + private sidecar -> (rows shaped like the old xlsx reader, notes deny-list, MLS tokens)."""
    if ARCHIVED_XLSX_RE.search(str(path)):
        sys.exit("refusing to read an .xlsx: the archived Master Sheet is retired; the Google Sheet cache is the source")
    ss = _sheet_source()
    ss.load_sites(path=path)
    return ss.legacy_rows(path=path), ss.notes_denylist(path=path), ss.mls_tokens()


def read_sheet_xlsx_RETIRED(path):
    raise SystemExit("the xlsx reader is retired (2026-11-04)")
    import openpyxl
    wb_f = openpyxl.load_workbook(path)              # formulas (for HYPERLINK targets)
    wb_v = openpyxl.load_workbook(path, data_only=True)  # values; never saved
    ws_f, ws_v = wb_f["Master Sheet"], wb_v["Master Sheet"]
    hdr = {str(c.value).strip(): c.column for c in ws_v[1] if c.value}
    col = lambda name: hdr.get(name)
    rows, notes_text, mls_tokens = [], [], set()
    for r in range(2, ws_v.max_row + 1):
        get = lambda name: ws_v.cell(r, col(name)).value if col(name) else None
        if not get("Property Name / Identifier"):
            continue
        country = (get("Country") or "USA").strip().upper()
        fn = get("Field Notes")
        if fn:
            notes_text.append(str(fn))
        mls = get("MLS #")
        if mls:
            mls_tokens.update(t for t in re.findall(r"[A-Z]*\d[\w-]{4,}", str(mls)))
        if country not in ("USA", "US", "UNITED STATES"):
            continue  # non-US rows are not published
        rows.append({
            "row": r, "rating": get("Triple D Status / Rating"), "name": get("Property Name / Identifier"),
            "url": hyperlink_target(ws_f.cell(r, col("Listing Link")).value),
            "address": get("Full Address") or "", "ccs": get("City / County / State") or "",
            "priceStatus": get("Asking Price / Status") or "", "hook": get("Primary Tragedy / Forensic Hook") or "",
            "citation": get("Archival Citation") or "", "doc": get("Episode / Research Doc Link"),
            "category": get("Map Category") or "", "verification": get("Verification Status") or "",
            "facts": get("Beds/Baths/SqFt") or "", "logged": get("Date Logged"), "sources": get("Sources") or "",
            "pid": get("Property ID"), "priority": get("Priority Score"),
            "storyTier": get("Story Tier") or "", "storyCategory": get("Story Category") or "",
            "pvSummary": get("Preview Summary") or "", "pvTeaser": get("Lore Teaser") or "",
            "pvSamples": get("Sample Photo Refs") or "",
            # Heritage Homes (BI-BQ, 2026-11-01)
            "hCat": get("Heritage Category"), "hTier": get("Heritage Tier"), "hFamily": get("Family Name"),
            "hSince": get("Ownership Since"), "hYears": get("Continuous Years"), "hSources": get("Ownership Chain Sources"),
            "hNotes": get("Structure Originality Notes"), "hType": get("Structure Type"), "hXlink": get("Heritage Cross-link"),
            **{k: get(k) for k, _ in EXTRA_FIELDS},
        })
    return rows, notes_text, mls_tokens


def iso_date(v):
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    return str(v or "")[:10]


def to_priority(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return DEFAULT_PRIORITY
    return int(n) if n == int(n) else n


def clean_media(raw, mls_tokens=()):
    """Sidecar `media` ([{show, network, season, episode, title, year, url}]) -> (public list, errors).
    Credit only: names the episode and links to where to watch it. No footage, stills or transcripts, ever."""
    out, errs = [], []
    for i, m in enumerate(raw or []):
        if not isinstance(m, dict):
            errs.append(f"media[{i}] is not an object"); continue
        extra = set(m) - set(MEDIA_KEYS)
        if extra:
            errs.append(f"media[{i}] has keys not allowed in public output: {sorted(extra)}")
        e = {}
        for k, t in MEDIA_KEYS.items():
            v = m.get(k)
            if v in (None, ""):
                continue
            if t is int:
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    errs.append(f"media[{i}].{k} must be a number"); continue
            else:
                v = str(v).strip()
            e[k] = v
        if not e.get("show") or not e.get("year"):
            errs.append(f"media[{i}] needs at least show and year")
        u = e.get("url", "")
        if u and (not u.startswith("https://") or PORTAL_HOST_RE.search(u) or any(t.lower() in u.lower() for t in mls_tokens if len(t) >= 5)
                  or any(rx.search(u) for rx in MLS_URL_RES)):
            errs.append(f"media[{i}].url must be an https link to where to watch (no listing-portal or MLS links)")
        if e:
            out.append({k: e[k] for k in MEDIA_KEYS if k in e})
    return out, errs


def map_row(row, mls_tokens):
    parts = [p.strip() for p in row["ccs"].split("/")]
    place = ", ".join(p for p in parts if p)
    ps = row["priceStatus"]
    price = ps.split(" - ")[0].strip() or "Ask"
    status = status_of(row["verification"])
    tier = 2 if str(row.get("storyTier", "")).startswith("Tier 2") else 1
    has_mls = lambda u: any(t.lower() in u.lower() for t in mls_tokens)
    sources = [s.strip() for s in str(row["sources"]).split("|") if s.strip().startswith("http")]
    sources = [s for s in sources if not has_mls(s)]
    # Listing Link is the only public url. A blank cell stays blank: never fill from Sources.
    url = public_listing_url(row["url"], mls_tokens)
    facts = " · ".join(p.strip() for p in str(row["facts"]).split("/") if p.strip())
    logged = iso_date(row["logged"])
    # lastChecked = newest date in the Verification Status (e.g. "Verified Active (rechecked) 2026-10-30"), else Date Logged
    checked = max([logged] + re.findall(r"\d{4}-\d{2}-\d{2}", str(row["verification"] or "")))
    sold = None
    if status == "Sold":
        m = re.search(r"closed ([A-Z][a-z]{2,8}\.? \d{1,2}, \d{4})", ps)
        if m:
            try:
                sold = datetime.strptime(m.group(1).replace(".", "")[:3] + " " + m.group(1).split(" ", 1)[1], "%b %d, %Y").strftime("%Y-%m-%d")
            except ValueError:
                sold = None
    item = {
        "id": row["pid"] or re.sub(r"[^a-z0-9]+", "-", row["name"].lower()).strip("-")[:40],
        "name": row["name"], "grade": "story" if tier == 2 else grade_from_rating(row["rating"]),
        "layer": LAYER_MAP.get(row["category"].strip().lower(), "record"),
        "kind": kind_from(row["name"], ps), "address": row["address"], "place": place,
        "price": price, "status": status, "url": url, "hook": row["hook"], "story": "", "history": "",
        "citation": strip_mls(str(row["citation"]), mls_tokens), "notes": "", "facts": facts, "images": [],
        "priority": to_priority(row.get("priority")), "logged": logged, "lastChecked": checked,
        "dossier": bool(row["doc"]), "lore": bool(row["hook"]),
        "extra": {"source": "master-sheet", "priceStatus": strip_mls(ps, mls_tokens),
                  "verification": row["verification"], "mapCategory": row["category"],
                  "sources": sources},
        "tier": tier,
        "storyCategory": STORY_CAT_MAP.get(str(row.get("storyCategory", "")).strip().lower(),
                                           "triple-d" if tier == 1 else "research"),
        # sheet preview columns (AV/AX/AY); used by split_access(), never published under this key
        "_sheet": {"summary": strip_mls(str(row["pvSummary"]), mls_tokens), "teaser": strip_mls(str(row["pvTeaser"]), mls_tokens),
                   "samples": [t.strip() for t in re.split(r"[|;,\n]", str(row["pvSamples"])) if re.fullmatch(r"[\w-]{3,64}", t.strip())]},
    }
    if sold:
        item["soldOn"] = sold
    if status == "Archive" or row.get("shelf") == "archive":   # The Archive shelf (2026-11-16): NOT for sale
        item.update(shelf="archive", collection="archive")
        if price in ("", "Ask") or not ps.strip():
            item["price"] = "Not for sale" if status == "Archive" else "Sold"
        media, merrs = clean_media(row.get("media"), mls_tokens)
        ARCHIVE_ERRS.extend(f"{item['id']}: {e}" for e in merrs)
        if media:
            item["media"] = media
        if row.get("crewFeatured") is True:
            item["crew_featured"] = True
        if row.get("roadOnly") is True:
            item["roadOnly"] = True
        if row.get("privateHome") is True:
            PRIVATE_HOME_IDS.add(item["id"])
        if row.get("area"):   # neighborhood / township rows: area label and circle width from the private sidecar (2026-11-27)
            item["area"] = str(row["area"])
        if isinstance(row.get("circleMi"), (int, float)):
            item["circle_mi"] = float(row["circleMi"])
        if str(row.get("storyStatus") or "").lower() == "unwritten":
            item["storyStatus"] = "unwritten"
        if status not in ("Archive", "Sold"):
            ARCHIVE_ERRS.append(f"{item['id']}: shelf 'archive' needs status Archive or Sold (got {status})")
    elif row.get("media") or row.get("crewFeatured") or row.get("shelf") not in (None, "", "for-sale"):
        media, merrs = clean_media(row.get("media"), mls_tokens)    # media / crew credits are allowed on for-sale rows too
        ARCHIVE_ERRS.extend(f"{item['id']}: {e}" for e in merrs)
        if media:
            item["media"] = media
        if row.get("crewFeatured") is True:
            item["crew_featured"] = True
        if row.get("shelf") not in (None, "", "for-sale"):
            ARCHIVE_ERRS.append(f"{item['id']}: unknown shelf {row.get('shelf')!r}")
    h, h_only, h_extra = heritage_from_row(row, mls_tokens)
    if h:
        item["heritage"] = h
        item["extra"].update(h_extra)
        if h_only:   # separate collection: never ranked with, counted in or listed among core listings
            item.update(tier=3, grade="heritage", storyCategory="heritage-home", layer="heritage", collection="heritage")
            return item
    if tier == 2:
        for k, ek in EXTRA_FIELDS:
            v = row.get(k)
            if v not in (None, ""):
                item["extra"][ek] = strip_mls(str(v), mls_tokens)
        sig = str(row.get("significance") or "")
        if re.search(r"National Register of Historic Places #|is on the National Register|\bNRHP #", sig):
            item["significance"] = "register"
        elif re.search(r"contributing to .*Historic District", sig):
            item["significance"] = "district"
        elif re.search(r"landmark", sig, re.I):
            item["significance"] = "local"
        if item["storyCategory"] == "attraction":
            item["lane"] = "institution" if re.search(r"library|school|hospital|asylum|church", row["name"], re.I) else "attraction"
    return item


def merge_dup(base, ours, mls_tokens=()):
    """Keep Field Desk id/text. Take our price/status/lastChecked only when our check is newer."""
    out = json.loads(json.dumps(base))
    if not isinstance(out.get("priority"), (int, float)):
        out["priority"] = ours["priority"]  # only fill a missing Field Desk priority
    clean = lambda u: u if u and not any(t.lower() in u.lower() for t in mls_tokens) else ""
    sheet = {"name": ours["name"], "price": ours["price"], "status": ours["status"], "url": clean(ours["url"]),
             "lastChecked": ours["lastChecked"], **ours["extra"]}
    if ours["lastChecked"] > base.get("lastChecked", ""):
        out["price"], out["status"], out["lastChecked"] = ours["price"], ours["status"], ours["lastChecked"]
        if ours.get("soldOn"):
            out["soldOn"] = ours["soldOn"]
        sheet["applied"] = True
    else:
        sheet["applied"] = False
    links = [clean(u) for u in [ours["url"]] + ours["extra"]["sources"]]
    links = [u for u in links if u and u != base.get("url")]
    out["extra"] = {**base.get("extra", {}), "masterSheet": sheet, "links": list(dict.fromkeys(links))}
    out["_sheet"] = ours["_sheet"]
    for k in ("shelf", "collection", "media", "crew_featured", "roadOnly"):   # moves to / is credited on the Archive shelf
        if k in ours and (ours.get("collection") == "archive" or k in ("media", "crew_featured")):
            out[k] = ours[k]
    if ours.get("collection") == "archive":
        out["status"] = ours["status"]
    if ours.get("heritage"):   # a built-in (core) listing that also qualifies: cross-link only, stays core
        out["heritage"] = ours["heritage"]
        out["extra"].update({k: ours["extra"][k] for k in ("heritageSources", "structureOriginality") if k in ours["extra"]})
    return out


def build(sheet_path):
    base = json.load(open(BASELINE))
    rows, notes_text, mls_tokens = read_sheet(sheet_path)
    listings = [json.loads(json.dumps(l)) for l in base["listings"]]
    by_id = {l["id"]: i for i, l in enumerate(listings)}
    added, merged = [], []
    for row in rows:
        ours = map_row(row, mls_tokens)
        # Site ID is the join key (replaces same_place() address matching)
        hit = by_id.get(row.get("site_id")) if row.get("site_id") else next(
            (i for i, l in enumerate(listings) if same_place(l["address"], ours["address"])), None)
        if hit is not None and hit < len(base["listings"]):
            merged.append((listings[hit]["id"], ours["id"]))
            listings[hit] = merge_dup(listings[hit], ours, mls_tokens)
            listings[hit].setdefault("_sheetRows", []).append(row["row"])
            continue
        if ours["id"] in by_id:
            ours["id"] = "td-" + ours["id"]
        by_id[ours["id"]] = len(listings)
        ours["_sheetRows"] = [row["row"]]
        listings.append(ours)
        added.append(ours["id"])
    for l in listings:  # schema v2: baseline / merged / Tier 1 listings default to Tier 1 Triple-D
        l.setdefault("tier", 1)
        l.setdefault("storyCategory", "triple-d")
    t1 = [l["priority"] for l in listings if l["tier"] == 1]
    ceiling = (min(t1) - 1) if t1 else 99
    for l in listings:
        if l["tier"] == 2:  # sheet priority 0..79 -> 0..ceiling, so Tier 1 always outranks Tier 2
            l["priority"] = round(max(0.0, min(float(l["priority"]), 79.0)) * ceiling / 79.0, 1)
    listings.sort(key=lambda l: l["tier"])  # stable: keeps baseline order inside each tier
    scrubbed, scrub_toks = scrub_mls_published(listings)
    stats_tiers = {"mls_scrubbed_listings": scrubbed, "tier1": len(t1), "tier2": sum(1 for l in listings if l["tier"] == 2), "heritage_only": sum(1 for l in listings if l["tier"] == 3), "tier2_priority_ceiling": ceiling}
    stats = {**stats_tiers, "baseline": len(base["listings"]), "sheet_us_rows": len(rows), "added": len(added),
             "merged": len(merged), "merged_pairs": merged, "added_ids": added}
    return base, listings, stats, notes_text, mls_tokens


# ---------------------------------------------------------------- MLS scrub (all published listings, baseline included)
MLS_TEXT_RE = re.compile(r"(?:\b(?:OneKey|CCAR|Alaska|under)\s+)?\b[A-Za-z]*MLS[A-Za-z]*(?:\s+Now)?\b\s*(?:#|No\.?|number)?\s*:?\s*([A-Z]{0,6}\d[\w-]{3,})", re.I)
MLS_SERVICE_RE = re.compile(r"(\b[Tt]he\s+|\b[Aa]n?\s+)?\b(?:(?:Northern Great Lakes|OneKey|Bright|Canopy|Stellar)\s+)?"
                            r"(?:[A-Z]{0,6}|[A-Z][a-z]+)MLS\b(?:\s+(?:copy|listing|record|data|sheet))?")
MLS_URL_RES = [re.compile(r"mls[-_/=](?:[a-z]+/)?([A-Za-z]{0,4}\d{5,})", re.I), re.compile(r"/([A-Z]{2}\d{6,})/")]
# Public Listing Link may never be a portal or MLS-ID URL. Sources are not a fallback.
LISTING_PORTAL_RE = re.compile(r"zillow|redfin|trulia|coldwellbankerhomes|realtor\.com", re.I)


def public_listing_url(url, mls_tokens=()):
    """Return url if it is safe to emit as the public Listing Link; otherwise ''."""
    u = (url or "").strip()
    if not u.startswith("https://"):
        return ""
    if LISTING_PORTAL_RE.search(u):
        return ""
    if any(rx.search(u) for rx in MLS_URL_RES):
        return ""
    if any(len(t) >= 5 and t.lower() in u.lower() for t in mls_tokens):
        return ""
    return u



def _strings(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)
    elif isinstance(o, str):
        yield o


def scrub_mls_published(listings):
    """The baseline file is never edited, but nothing with an MLS number is ever PUBLISHED:
    'MLS 123' text is removed from every string, and URLs/images that carry an MLS number are dropped."""
    toks = set()
    for s in _strings(listings):
        toks.update(m.group(1) for m in MLS_TEXT_RE.finditer(s))
        if s.startswith("http"):
            for rx in MLS_URL_RES:
                toks.update(m.group(1) for m in rx.finditer(s))
    toks = {t for t in toks if len(t) >= 5}
    bad_url = lambda u: isinstance(u, str) and u.startswith("http") and (
        any(t.lower() in u.lower() for t in toks) or (re.search(r"mls", u, re.I) and re.search(r"\d{5,}", u)))

    def clean_text(s):
        orig = s
        s = MLS_TEXT_RE.sub("", s)
        # MLS service names ("PrimeMLS calls it", "Northern Great Lakes MLS copy") read neutrally: "the listing"
        s = MLS_SERVICE_RE.sub(lambda m: "the listing" if m.group(1) or m.start() else "The listing", s)
        s = re.sub(r"(^|[.!?]\s+)the listing", lambda m: m.group(1) + "The listing", s)
        for tk in toks:
            s = re.sub(r"\b" + re.escape(tk) + r"\b", "that listing", s)
        if s == orig:
            return s
        s = re.sub(r"\s*/\s*(?=[,.;]|$)", "", s)      # "Tarasa / MLS 1." -> "Tarasa."
        s = re.sub(r"\s+([,.;])", r"\1", s)
        s = re.sub(r",\s*(?=[.;,])", "", s)
        s = re.sub(r"(^|\.\s)\s*[,;]\s*", r"\1", s)
        s = re.sub(r"\(\s*\)", "", s)
        s = re.sub(r"(?<!\.)\.\.(?!\.)", ".", s)
        s = re.sub(r"^\s*[.,;]\s*", "", s)
        s = re.sub(r"\s*·\s*(?=·|$)", "", s).lstrip(" ·")
        return re.sub(r"\s{2,}", " ", s).strip()

    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if isinstance(o, str):
            return "" if bad_url(o) else (o if o.startswith("http") else clean_text(o))
        return o

    n = 0
    for i, l in enumerate(listings):
        before = json.dumps(l, ensure_ascii=False)
        if isinstance(l.get("images"), list):
            l["images"] = [im for im in l["images"] if not any(bad_url(v) for v in _strings(im))]
        c = clean(l)
        if not c.get("url"):
            alts = [im.get("page") for im in c.get("images", []) if im.get("page")]
            c["url"] = alts[0] if alts else ""
        listings[i] = c
        n += json.dumps(c, ensure_ascii=False) != before
    return n, toks


def validate(base, listings):
    e = base["enums"]
    enum = {"kind": {x["id"] for x in e["kind"]}, "layer": {x["id"] for x in e["layer"]},
            "grade": {x["id"] for x in e["grade"]}, "status": set(e["status"]) | set(ENUM_EXT["status"]),
            "significance": {x["id"] for x in e["significance"]}, "figure": {x["id"] for x in e["figure"]},
            "lane": {x["id"] for x in e["lane"]}, "ground": set(e["ground"]), "grid": set(e["grid"]),
            "shelf": {x["id"] for x in ENUM_EXT["shelf"]}}
    for k in ("grade", "layer"):
        enum[k] |= {x["id"] for x in ENUM_EXT[k]}
    enum["tier"] = {x["id"] for x in ENUM_EXT["tier"]}
    enum["storyCategory"] = {x["id"] for x in ENUM_EXT["storyCategory"]}
    errs, seen = [], set()
    for l in listings:
        lid = l.get("id", "?")
        if lid in seen:
            errs.append(f"duplicate id {lid}")
        seen.add(lid)
        for k, t in REQUIRED.items():
            if not isinstance(l.get(k), t) or (t is str and k in ("id", "name", "address", "price", "status") and not l[k]):
                errs.append(f"{lid}: field {k} missing or wrong type")
        for k, t in OPTIONAL.items():
            if k in l and not isinstance(l[k], t):
                errs.append(f"{lid}: optional {k} wrong type")
        for k, allowed in enum.items():
            if k in l and l[k] not in allowed:
                errs.append(f"{lid}: {k}={l[k]!r} not in {sorted(allowed)}")
        if l.get("tier") == 2 and l.get("grade") != "story":
            errs.append(f"{lid}: Tier 2 listing must use grade 'story'")
        if l.get("tier") == 1 and l.get("grade") == "story":
            errs.append(f"{lid}: grade 'story' is Tier 2 only")
        # Heritage Homes: tier 3 <=> grade heritage <=> collection heritage (separate collection)
        h_only = l.get("collection") == "heritage"
        if h_only != (l.get("tier") == 3) or h_only != (l.get("grade") == "heritage") or h_only != (l.get("storyCategory") == "heritage-home"):
            errs.append(f"{lid}: Heritage-only listings need tier 3 + grade 'heritage' + storyCategory 'heritage-home' + collection 'heritage' (and only they)")
        if "collection" in l and l["collection"] not in {x["id"] for x in ENUM_EXT["collection"]}:
            errs.append(f"{lid}: collection={l['collection']!r} unknown")
        if h_only and not isinstance(l.get("heritage"), dict):
            errs.append(f"{lid}: Heritage-only listing without a heritage object")
        if isinstance(l.get("heritage"), dict):
            h = l["heritage"]
            for k in h:
                if k not in HERITAGE_KEYS or not isinstance(h[k], HERITAGE_KEYS[k]):
                    errs.append(f"{lid}: heritage.{k} not allowed or wrong type")
            if not isinstance(h.get("years"), int) or h["years"] < 100 or h.get("tier") != heritage_tier(h["years"]):
                errs.append(f"{lid}: heritage years/tier invalid (100+ years required; tier must match years)")
            if h.get("structureType") not in {x["id"] for x in ENUM_EXT["structureType"]}:
                errs.append(f"{lid}: heritage.structureType invalid")
            if not isinstance(h.get("sourceCount"), int) or h["sourceCount"] < 2:
                errs.append(f"{lid}: heritage needs 2+ ownership-chain sources")
        if h_only and re.search(r"triple[\s-]?d", json.dumps(l, ensure_ascii=False), re.I):
            errs.append(f"{lid}: public Heritage text must never say 'Triple-D'")
        for d in ("logged", "lastChecked", "soldOn", "addedAt", "statusChangedAt"):
            if l.get(d) and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", l[d]):
                errs.append(f"{lid}: {d} not YYYY-MM-DD")
        if "lat" in l or "lon" in l:
            if not all(isinstance(l.get(k), (int, float)) for k in ("lat", "lon")) or not in_us(l["lat"], l["lon"]):
                errs.append(f"{lid}: bad lat/lon")
            if l.get("geo_precision") not in ("address", "listing", "town") + AREA_PRECISIONS or not isinstance(l.get("geo_source"), str):
                errs.append(f"{lid}: bad geo_precision/geo_source")
        for im in l.get("images", []):
            if "image_type" in im:
                errs += photo_errors(lid, im)
                if im.get("era") not in set(e["image_era"]):
                    errs.append(f"{lid}: bad image era {im.get('id')}")
            elif im.get("rights") not in set(e["image_rights"]) or im.get("era") not in set(e["image_era"]):
                errs.append(f"{lid}: bad image {im.get('id')}")
    errs += archive_errs(listings)
    t1 = [l["priority"] for l in listings if l.get("tier") == 1]
    t2 = [l for l in listings if l.get("tier") == 2]
    if t1 and t2 and max(l["priority"] for l in t2) >= min(t1):
        errs.append("tier rule broken: a Tier 2 priority is >= the lowest Tier 1 priority")
    return errs


def walk_keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from walk_keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk_keys(v)


def enforce_exclusions(base, listings, notes_text, mls_tokens, internal_path):
    errs = []
    base_ids = {l["id"] for l in base["listings"]}
    ours = [l for l in listings if l["id"] not in base_ids]
    ours_blob = json.dumps(ours, ensure_ascii=False)
    extras_blob = json.dumps([l.get("extra", {}) for l in listings], ensure_ascii=False)
    added_blob = ours_blob + extras_blob
    for l in listings:
        st = l["place"].rsplit(",", 1)[-1].strip()
        if st not in US_STATES:
            errs.append(f"{l['id']}: place does not end in a US state ({l['place']})")
    for k in walk_keys([l.get("extra", {}) for l in listings]):
        if re.sub(r"[^a-z]", "", k.lower()) in FORBIDDEN_KEYS:
            errs.append(f"forbidden key in extra: {k}")
    low_blob = added_blob.lower()
    for tok in mls_tokens:
        if tok.lower() in low_blob:
            errs.append(f"MLS number {tok} found in added data")
    if re.search(r"\bMLS\s*(?:#|No\.?|number)?\s*[A-Z]*\d", added_blob):
        errs.append("'MLS <number>' text found in added data")
    all_blob = json.dumps(listings, ensure_ascii=False)
    if MLS_TEXT_RE.search(all_blob):
        errs.append("'MLS <number>' text found in published data: " + MLS_TEXT_RE.search(all_blob).group(0))
    for rx in MLS_URL_RES:
        m = rx.search(all_blob)
        if m and len(m.group(1)) >= 5:
            errs.append("MLS number in a published URL: " + m.group(0))
    for note in notes_text:
        for frag in re.split(r"[.;\n]", note):
            frag = frag.strip()
            if len(frag) >= 25 and frag in added_blob:
                errs.append(f"Field Notes text leaked: {frag[:50]}")
    if internal_path and os.path.exists(internal_path):
        props = json.load(open(internal_path)).get("properties", [])
        for p in props:
            # "summary" is the public one-line blurb (same text the feed is meant to carry), so it is not
            # a leak signal; only the truly private fields are checked (2026-11-17).
            for key in ("fieldNotes", "ownershipNotes", "siteVisit"):
                v = p.get(key)
                if isinstance(v, str) and len(v) >= 25 and v in added_blob:
                    errs.append(f"internal {key} text from {p.get('id')} leaked")
    return errs



# ---------------------------------------------------------------- v3 access split: public preview vs private full file
# Same rules as the community site's js/feed.js (sentence split, 240/160-char cuts, lore keywords).
SENT_RE = re.compile(r'(?<=[.!?])\s+(?=[A-Z"\u201c(])')
LORE_RE = re.compile(r"ghost|haunt|legend|lore|spirit|apparition|said to|reported|rumou?r|curse|myth|tale|claim", re.I)
YEAR_RE = re.compile(r"\b(1[6-9]\d\d|20[0-2]\d)\b")


def sentences(t):
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    return SENT_RE.split(t) if t else []


def cut(t, n):
    t = str(t or "").strip()
    if len(t) <= n:
        return t
    return re.sub(r"[,;:\u2013-]+$", "", re.sub(r"\s+\S*$", "", t[:n])) + "\u2026"


def host_label(u):
    h = urllib.parse.urlparse(u).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def split_access(l):
    """-> (public preview listing, private full-file record shaped like the listing_full table)."""
    ex, sh = l.get("extra", {}) or {}, l.get("_sheet", {}) or {}
    hook_s, story_s = sentences(l.get("hook")), sentences(l.get("story"))
    summary = cut(sh.get("summary") or (hook_s[0] if hook_s else "") or (story_s[0] if story_s else ""), SUMMARY_MAX)
    if sh.get("teaser"):
        teaser = cut(sh["teaser"], TEASER_MAX)
    elif ex.get("folkloreType"):
        teaser = "Lore: " + cut(ex["folkloreType"], TEASER_MAX)
    else:
        teaser = cut(next((x for x in story_s if LORE_RE.search(x)), "")
                     or (hook_s[1] if l.get("tier") == 2 and len(hook_s) > 1 else "")
                     or next((x for x in story_s if not summary.startswith(x[:30])), ""), TEASER_MAX)
    images = l.get("images") or []
    sample_ids = set(sh.get("samples") or [])
    samples = [{k: v for k, v in im.items() if k in PUBLIC_IMAGE_KEYS} for im in images
               if im.get("id") in sample_ids and im.get("rights") in SAMPLE_RIGHTS]
    pub = {k: l[k] for k in PUBLIC_KEYS if k in l and k not in ("summary", "loreTeaser", "images")}
    photos = [{k: v for k, v in im.items() if k in PHOTO_IMAGE_KEYS} for im in (l.get("_photos") or [])]
    pub.update(summary=summary, loreTeaser=teaser, images=photos + samples)
    pub = {k: pub[k] for k in sorted(pub, key=lambda k: (list(REQUIRED) + list(OPTIONAL)).index(k))}

    src, seen = [], set()
    for u in list(ex.get("sources") or []) + list(ex.get("links") or []) + ([ex["masterSheet"]["url"]] if ex.get("masterSheet", {}).get("url") else []):
        if isinstance(u, str) and u.startswith("http") and u not in seen and u != l.get("url"):
            seen.add(u); src.append({"url": u, "label": host_label(u)})
    for u in ex.get("heritageSources") or []:   # Heritage Homes ownership-chain sources: full file only
        m = re.search(r"https?://\S+", u)
        if m and m.group(0) not in seen:
            seen.add(m.group(0)); src.append({"url": m.group(0), "label": "Ownership chain: " + (u.replace(m.group(0), "").strip(" -:|") or host_label(m.group(0)))})
    for im in images:
        u = im.get("page") or ""
        if im.get("rights") == "reference" and u.startswith("http") and u not in seen:
            seen.add(u); src.append({"url": u, "label": f"{im.get('source') or host_label(u)}: listing photos (reference only)"})
    lore = [ex["folkloreType"]] if ex.get("folkloreType") else []
    lore += [x for x in hook_s + story_s if LORE_RE.search(x) and x not in lore]
    own = ex.get("ownershipChainSummary") or ""
    tl, seen_s = [], set()
    for x in hook_s + story_s + sentences(l.get("history")) + sentences(own):
        if x in seen_s:
            continue
        seen_s.add(x)
        m = YEAR_RE.search(x)
        if m:
            tl.append({"year": int(m.group(1)), "text": x})
    tl = sorted(tl, key=lambda t: t["year"])[:14]
    full = {
        "listing_id": l["id"],
        "story": "\n\n".join(x for x in (l.get("hook"), l.get("story")) if x),
        "history": l.get("history") or "",
        "timeline": tl,
        "lore": "\n".join(lore),
        "citations": l.get("citation") or "",
        "sources": src,
        "ownership_chain": own,
        "story_fields": {k: v for k, v in {"architectural_notes": ex.get("architecturalNotes"), "vacancy_years": ex.get("vacancyYears"),
                                           "folklore_type": ex.get("folkloreType"), "failure_reason": ex.get("failureReason"),
                                           "significance": ex.get("significanceNote"),
                                           "structure_originality": ex.get("structureOriginality")}.items() if v},
        "dossier_md": "",   # dossiers/*.md still carry internal scores and listing numbers; not exported yet
        # not listing_full columns (the import script ignores them):
        "images": [im for im in images if im not in samples],
        "photo": l.get("photo") or "",
    }
    return pub, full


def check_locked(public, full_by_id, envelope_keys=()):
    """Fail the publish if any locked (full-file) field or locked text appears in the public feed."""
    errs = []
    for k in envelope_keys:
        if k in LOCKED_KEYS:
            errs.append(f"locked key {k!r} in the feed envelope")
    for l in public:
        lid = l.get("id", "?")
        for k in l:
            if k not in PUBLIC_KEYS:
                errs.append(f"{lid}: non-preview key {k!r} in the public feed")
        for k in walk_keys(l):
            if k in LOCKED_KEYS or k.startswith("_"):
                errs.append(f"{lid}: locked key {k!r} in the public feed")
        for im in l.get("images", []):
            if "image_type" in im:
                errs += photo_errors(lid, im)
            elif im.get("rights") not in SAMPLE_RIGHTS or set(im) - PUBLIC_IMAGE_KEYS:
                errs.append(f"{lid}: image {im.get('id')} is not an approved sample")
        if len(l.get("summary", "")) > SUMMARY_MAX + 1 or len(l.get("loreTeaser", "")) > TEASER_MAX + 8:
            errs.append(f"{lid}: summary/loreTeaser longer than the preview limit")
        f = full_by_id.get(lid)
        if not f:
            errs.append(f"{lid}: no private full-file record")
            continue
        # locked text: any full-file sentence (40+ chars) found outside summary/loreTeaser is a leak
        rest = json.dumps({k: v for k, v in l.items() if k not in ("summary", "loreTeaser")}, ensure_ascii=False)
        texts = [f["story"], f["history"], f["lore"], f["citations"], f["ownership_chain"], *map(str, f["story_fields"].values())]
        for t in texts:
            for x in sentences(t):
                if len(x) >= 40 and x in rest:
                    errs.append(f"{lid}: locked text in public feed: {x[:60]}")
        # a photo entry's own url/source (its credit link back) is allowed; any other locked link is a leak
        rest_np = json.dumps({k: (v if k != "images" else [i for i in v if "image_type" not in i])
                              for k, v in l.items() if k not in ("summary", "loreTeaser")}, ensure_ascii=False)
        media_urls = {m.get("url") for m in l.get("media") or [] if isinstance(m, dict)}   # "where to watch" links are public credits
        for x in f["sources"]:
            if x["url"] != l.get("url") and x["url"] not in media_urls and x["url"] in rest_np:
                errs.append(f"{lid}: locked source URL in public feed: {x['url'][:60]}")
        if f.get("photo") and f["photo"] in rest_np:
            errs.append(f"{lid}: locked photo URL in public feed")
    return errs


def check_full_private(full, notes_text, mls_tokens, internal_path):
    """The private file feeds the paid full file, so it gets the same MLS / Field Notes rules."""
    errs, blob = [], json.dumps(full, ensure_ascii=False)
    if MLS_TEXT_RE.search(blob):
        errs.append("full file: 'MLS <number>' text: " + MLS_TEXT_RE.search(blob).group(0))
    for tok in mls_tokens:
        if len(tok) >= 5 and tok.lower() in blob.lower():
            errs.append(f"full file: MLS number {tok}")
    for note in notes_text:
        for frag in re.split(r"[.;\n]", note):
            frag = frag.strip()
            if len(frag) >= 25 and frag in blob:
                errs.append(f"full file: Field Notes text leaked: {frag[:50]}")
    if internal_path and os.path.exists(internal_path):
        for p in json.load(open(internal_path)).get("properties", []):
            for key in ("fieldNotes", "ownershipNotes", "siteVisit"):
                v = p.get(key)
                if isinstance(v, str) and len(v) >= 25 and v in blob:
                    errs.append(f"full file: internal {key} text from {p.get('id')}")
    return errs


def write_full(path, full, sheet):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.commonpath([os.path.abspath(path), REPO]) == REPO:
        sys.exit(f"refusing to write the private full file inside the public repo: {path}")
    out = {"PRIVATE": "Locked full-file content. Never publish or commit. Load into Supabase listing_full with site/supabase/import_full_files.py.",
           "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
           "sheet": os.path.basename(sheet), "count": len(full), "files": full}
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    print(f"wrote private full file ({len(full)} records): {path}")


# ---------------------------------------------------------------- geocoding
def addr_key(a):
    return re.sub(r"\s+", " ", (a or "").strip().lower())


def in_us(lat, lon):
    return US_BBOX[0] <= lat <= US_BBOX[1] and US_BBOX[2] <= lon <= US_BBOX[3]


class Geocoder:
    """Nominatim with a persistent cache (baseline/geocode_cache.json). 1 request/second max."""

    def __init__(self, path=GEOCACHE, offline=False):
        self.path, self.offline, self.last, self.calls, self.failures = path, offline, 0.0, 0, []
        self.cache = json.load(open(path)) if os.path.exists(path) else {}
        self.dirty = False

    def save(self):
        if self.dirty:
            with open(self.path, "w") as f:
                json.dump(dict(sorted(self.cache.items())), f, ensure_ascii=False, indent=1)
                f.write("\n")

    def _query(self, q):
        ck = "q:" + addr_key(q)
        if ck in self.cache:
            return self.cache[ck]
        if self.offline:
            return None
        wait = 1.1 - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        url = NOMINATIM + "?" + urllib.parse.urlencode(
            {"q": q, "format": "jsonv2", "limit": 1, "countrycodes": "us", "addressdetails": 1})
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.load(r)
        except Exception as e:  # network trouble: do not cache, try again next publish
            self.last = time.time()
            self.failures.append(f"{q}: {e}")
            return None
        self.last, self.calls = time.time(), self.calls + 1
        hit = None
        if res:
            x = res[0]
            hit = {"lat": round(float(x["lat"]), 7), "lon": round(float(x["lon"]), 7),
                   "house": bool(x.get("address", {}).get("house_number")),
                   "type": f"{x.get('category', x.get('class', ''))}/{x.get('type', '')}",
                   "display": x.get("display_name", "")}
        self.cache[ck] = hit
        self.dirty = True
        return hit

    def locate(self, listing, seeds):
        a = listing.get("address", "")
        town_only = listing.get("collection") == "archive"   # Archive rows: never geocode a street address
        if not town_only and addr_key(a) in seeds:
            return seeds[addr_key(a)]
        if not town_only and re.match(r"\s*\d", a):
            hit = self._query(a)
            if hit and hit["house"] and in_us(hit["lat"], hit["lon"]):
                return {"lat": hit["lat"], "lon": hit["lon"], "geo_precision": "address",
                        "geo_source": "OpenStreetMap Nominatim (address match)"}
        parts = [p.strip() for p in listing.get("place", "").split(",") if p.strip()]
        for q in ([f"{parts[0]}, {parts[-1]}"] if len(parts) >= 2 else []) + ([listing["place"]] if parts else []):
            hit = self._query(q)
            if hit and in_us(hit["lat"], hit["lon"]):
                return {"lat": hit["lat"], "lon": hit["lon"], "geo_precision": "town",
                        "geo_source": "OpenStreetMap Nominatim (town centre)"}
        return None


def load_seeds(path, us_addresses):
    """Our own geocodes from map_layers.csv, only for US Master Sheet addresses."""
    seeds = {}
    if not path or not os.path.exists(path):
        return seeds
    want = {addr_key(a) for a in us_addresses}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        k = addr_key(r.get("address"))
        if k not in want:
            continue
        try:
            lat, lon = float(r["lat"]), float(r["lon"])
        except (TypeError, ValueError):
            continue
        if not in_us(lat, lon):
            continue
        prec = (r.get("geocode_precision") or "").lower()
        p = "listing" if prec.startswith("listing") else "address" if prec.startswith("address") else "town"
        seeds[k] = {"lat": round(lat, 7), "lon": round(lon, 7), "geo_precision": p,
                    "geo_source": f"Twisted Deeds map layer ({r.get('geocode_precision')})"}
    return seeds


def add_coordinates(listings, seeds, geocoder):
    for l in listings:
        for k in ("lat", "lon", "geo_precision", "geo_source"):
            l.pop(k, None)
        g = geocoder.locate(l, seeds)
        if g:
            l.update(g)
    geocoder.save()


def sheet_coordinates(listings, sites, geocoder, save=True):
    """lat/lon/geo_precision/geo_source come from sheet E/F/AI/AJ. Rows without coordinates fall back to the geocoder
    (cache only with --offline-geo) and the found pin is proposed for the sheet through the outbox."""
    proposals = []
    for l in listings:
        for k in ("lat", "lon", "geo_precision", "geo_source"):
            l.pop(k, None)
        d = sites.get(l["id"])
        if d and d["lat"] is not None:
            l.update(lat=d["lat"], lon=d["lon"], geo_precision=d["geo_precision"], geo_source=d["geo_source"])
            continue
        g = geocoder.locate(l, {})
        if g:
            l.update(g)
            proposals += [{"site_id": l["id"], "column": c, "new": str(g[k]), "reason": "geocoded (row had no pin)"}
                          for c, k in (("Latitude", "lat"), ("Longitude", "lon"), ("Geo Precision", "geo_precision"), ("Geo Source", "geo_source"))]
    if save:
        geocoder.save()
    return proposals


SHEET_WINS = [("name", "name"), ("address", "full_address"), ("place", "city_county_state"), ("price", "price"),
              ("url", "listing_link"), ("status", "status"), ("lastChecked", "updated_at"), ("grade", "triple_d_status_rating"),
              ("layer", "tags_layer"), ("kind", "tags_kind"), ("storyCategory", "tags_story"), ("facts", "facts"),
              ("loreTeaser", "lore_teaser"), ("summary", "preview_summary")]
SHEET_BLANK_KEEPS = {"url", "loreTeaser", "summary", "facts"}   # blank cell = not written yet: keep the derived value


def apply_sheet_wins(listings, sites):
    """The Google Sheet is the source of truth for the public fields it carries. Returns (drift, errors)."""
    drift, errs = [], []
    for l in listings:
        d = sites.get(l["id"])
        if not d:
            errs.append(f"{l['id']}: not in the Google Sheet (add the row first; Site ID is the key)")
            continue
        for fk, sk in SHEET_WINS:
            v = d[sk]
            if fk == "url":
                if v and any(rx.search(v) for rx in MLS_URL_RES):
                    errs.append(f"{l['id']}: sheet Listing Link carries an MLS number"); continue
                if v and not public_listing_url(v):
                    v = ""  # portal or non-https: never emit in the public listing link
            if v == "" and fk in SHEET_BLANK_KEEPS:
                continue
            if v == "" and fk in ("price", "address") and l.get("collection") == "archive":
                continue   # Archive rows: P / Q / street address may be blank; keep "Not for sale" / the town
            if l.get(fk) != v:
                drift.append({"id": l["id"], "field": fk, "derived": l.get(fk), "sheet": v})
                l[fk] = v
        if l.get("tier") != d["tier"] and l.get("collection") != "heritage":
            drift.append({"id": l["id"], "field": "tier", "derived": l.get("tier"), "sheet": d["tier"]})
            l["tier"] = d["tier"]
    ids = {l["id"] for l in listings}
    errs += [f"{sid}: sheet row has no listing (new rows need a baseline/Master Sheet origin in the sidecar)" for sid in sites if sid not in ids]
    return drift, errs


def archive_privacy(listings):
    """The Archive's hard privacy rule (scouting_notes.md): a TOWN-precision row never publishes an exact pin, a street
    address or photos of the house. Rows flagged private_home must be town or neighborhood precision.
    NEIGHBORHOOD / TOWNSHIP rows (2026-11-27) carry a precomputed public center (independent random offset chosen once on the
    box, never derived from the public id) plus circle_mi (circle width in miles: rural 0.5, in-town 0.25) and an area label;
    township rows may also carry area_outline (simplified OSM boundary). Their centers are NOT rounded (rounding a 0.25 mi
    circle to a ~1 km grid would move it off the home). Returns (sanitised count, errors)."""
    errs, n = [], 0
    for l in listings:
        if l.get("collection") != "archive":
            continue
        if l.get("geo_precision") in AREA_PRECISIONS:
            n += 1
            lid = l["id"]
            cm = l.get("circle_mi")
            if not isinstance(cm, (int, float)) or not (0.1 <= cm <= 15):
                errs.append(f"{lid}: {l['geo_precision']}-precision Archive row needs circle_mi (circle width in miles, 0.1-15)")
                cm = None
            if "lat" not in l:
                errs.append(f"{lid}: {l['geo_precision']}-precision Archive row needs its precomputed public center (lat/lon)")
            if not str(l.get("area") or "").strip():
                errs.append(f"{lid}: {l['geo_precision']}-precision Archive row needs an area label")
            if l["id"] in PRIVATE_HOME_IDS and l["geo_precision"] != "neighborhood":
                errs.append(f"{lid}: a private home is published at neighborhood (or town) precision, not {l['geo_precision']!r}")
            if l["id"] in PRIVATE_HOME_IDS:
                l["privateHome"] = True
            l["address"] = l["place"]
            l["images"] = []
            l["url"] = ""
            if cm:
                l["radiusM"] = round(cm * 1609.344 / 2, 1)
            if "lat" in l:
                l["lat"], l["lon"] = round(l["lat"], 6), round(l["lon"], 6)
                l["geo_source"] = ("Whole-township area (center is not the site; Archive privacy rule)" if l["geo_precision"] == "township"
                                   else "Neighborhood circle (offset center, not the house; Archive privacy rule)")
            continue
        l.pop("area_outline", None); l.pop("circle_mi", None)
        town = l.get("geo_precision") == "town"
        if l["id"] in PRIVATE_HOME_IDS and not town and "lat" in l:
            errs.append(f"{l['id']}: private home on the Archive must have Geo Precision 'town' or 'neighborhood' (has {l.get('geo_precision')!r})")
        if l["id"] in PRIVATE_HOME_IDS and not town:
            town = True   # no coordinates at all: still treated as a private home below (no address, no photos)
        if not town:
            continue
        n += 1
        l["address"] = l["place"]            # "Town, ST" only
        l["images"] = []                     # no photos of a private house
        l["url"] = ""
        if "lat" in l:                       # ~1 km grid: the app draws a town-area circle, never a pin
            l["lat"], l["lon"] = round(l["lat"], 2), round(l["lon"], 2)
            l["geo_source"] = "Town area (rounded; Archive privacy rule)"
    return n, errs


def archive_errs(listings):
    """Validation for Archive-collection rows (publish fails on any entry)."""
    errs = []
    for l in listings:
        lid = l.get("id", "?")
        arch = l.get("collection") == "archive"
        if arch != (l.get("shelf") == "archive"):
            errs.append(f"{lid}: shelf 'archive' and collection 'archive' go together")
        if l.get("status") == "Archive" and not arch:
            errs.append(f"{lid}: status Archive only belongs on the Archive collection")
        if arch and l.get("status") not in ("Archive", "Sold"):
            errs.append(f"{lid}: Archive rows must be status Archive or Sold (got {l.get('status')!r})")
        if arch and l.get("tier") == 3:
            errs.append(f"{lid}: Archive rows are never Heritage-only")
        for i, m in enumerate(l.get("media") or []):
            if not isinstance(m, dict) or set(m) - set(MEDIA_KEYS) or not m.get("show"):
                errs.append(f"{lid}: media[{i}] malformed")
            else:
                for k, t in MEDIA_KEYS.items():
                    if k in m and not isinstance(m[k], t):
                        errs.append(f"{lid}: media[{i}].{k} wrong type")
        if arch and l.get("geo_precision") in AREA_PRECISIONS:
            if l.get("address") != l.get("place") or re.match(r"\s*\d", l.get("address", "")):
                errs.append(f"{lid}: area-only Archive row must publish only the place as its address")
            if l.get("images") or l.get("url"):
                errs.append(f"{lid}: area-only Archive row must not carry photos or a link")
            if not isinstance(l.get("radiusM"), (int, float)) or l["radiusM"] <= 0:
                errs.append(f"{lid}: area-only Archive row needs radiusM (from circle_mi)")
            ao = l.get("area_outline")
            if ao is not None:
                ring = (ao.get("coordinates") or [[]])[0] if isinstance(ao, dict) else []
                if not (isinstance(ao, dict) and ao.get("type") == "Polygon" and len(ring) >= 4 and ring[0] == ring[-1]
                        and all(isinstance(p, list) and len(p) == 2 and in_us(p[1], p[0]) for p in ring) and len(ring) <= 400):
                    errs.append(f"{lid}: area_outline must be a closed GeoJSON Polygon (lon, lat) of at most 400 points")
                elif set(ao) - {"type", "coordinates", "source", "osm_relation", "name"}:
                    errs.append(f"{lid}: area_outline has unexpected keys {sorted(set(ao) - {'type', 'coordinates', 'source', 'osm_relation', 'name'})}")
            blob = json.dumps({k: v for k, v in l.items() if k in ("name", "address", "place", "area", "summary", "loreTeaser", "facts", "media")}, ensure_ascii=False)
            if STREET_RE.search(blob):
                errs.append(f"{lid}: area-only Archive row has a street address in its public text: {STREET_RE.search(blob).group(0)!r}")
        if arch and l.get("geo_precision") == "town":
            if re.match(r"\s*\d", l.get("address", "")) or l.get("address") != l.get("place"):
                errs.append(f"{lid}: town-precision Archive row must publish only the town as its address")
            for k in ("lat", "lon"):
                if k in l and round(l[k], 2) != l[k]:
                    errs.append(f"{lid}: town-precision Archive row has an exact {k}")
            if l.get("images"):
                errs.append(f"{lid}: town-precision Archive row must not carry photos")
            blob = json.dumps({k: v for k, v in l.items() if k in ("name", "address", "place", "summary", "loreTeaser", "facts", "media")}, ensure_ascii=False)
            if STREET_RE.search(blob):
                errs.append(f"{lid}: town-precision Archive row has a street address in its public text: {STREET_RE.search(blob).group(0)!r}")
    return errs


SHEET_PHOTO_HEADER = "Listing Photos"
BACKUP_DIR = "/workspace/twisted-deeds/_backups"


def outbox_sheet_photos(listings, sites):
    """Listing Photos (AN) write-back -> _build/sheet_outbox.json (never written to the sheet or any xlsx by a script)."""
    entries = []
    for l in listings:
        imgs = l.get("_photos") or []
        v = "\n".join(f"{i['image_type']} | {i['url']} | {i['credit']} | {i['source']}" for i in imgs)
        d = sites.get(l["id"])
        if d is not None and d["listing_photos"].strip() != v:
            entries.append({"site_id": l["id"], "column": SHEET_PHOTO_HEADER, "old": d["listing_photos"], "new": v,
                            "reason": "listing photo refresh (scripts/listing_photos.py)"})
    return entries


def write_sheet_photos_RETIRED(sheet, row_map):
    raise SystemExit("write_sheet_photos is retired (2026-11-04): photo write-backs go to the sheet outbox")
    """Store each US row's photo URLs in the Master Sheet's "Listing Photos" column (openpyxl keeps formatting).
    One line per photo: '<image_type> | <url> | <credit> | <source>'. Backs the sheet up first, only when it changes."""
    import shutil
    from copy import copy
    from openpyxl import load_workbook
    wb = load_workbook(sheet)
    ws = wb["Master Sheet"]
    hdr = {str(c.value).strip(): c.column for c in ws[1] if c.value}
    col = hdr.get(SHEET_PHOTO_HEADER)
    new_col = col is None
    if new_col:
        col = ws.max_column + 1
        src = ws.cell(1, col - 1)
        h = ws.cell(1, col, SHEET_PHOTO_HEADER)
        h.font, h.fill, h.alignment, h.border = copy(src.font), copy(src.fill), copy(src.alignment), copy(src.border)
        ws.column_dimensions[h.column_letter].width = 60
    changed = new_col
    for r, imgs in row_map.items():
        v = "\n".join(f"{i['image_type']} | {i['url']} | {i['credit']} | {i['source']}" for i in imgs) or None
        c = ws.cell(r, col)
        if (c.value or None) != v:
            c.value, changed = v, True
            ref = ws.cell(r, col - 1 if new_col else max(1, col - 1))
            c.font, c.border, c.fill = copy(ref.font), copy(ref.border), copy(ref.fill)
            c.alignment = copy(ref.alignment).__class__(wrap_text=True, vertical="top")
    if not changed:
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = os.path.splitext(os.path.basename(sheet))[0]
    shutil.copy2(sheet, os.path.join(BACKUP_DIR, f"{base}.{ts}.pre-photos.xlsx"))
    csvp = os.path.splitext(sheet)[0] + ".csv"
    if os.path.exists(csvp):
        shutil.copy2(csvp, os.path.join(BACKUP_DIR, f"{base}.{ts}.pre-photos.csv"))
    wb.save(sheet)
    exporter = "/workspace/twisted-deeds/_build/export_master_csv.py"
    if os.path.exists(exporter):
        subprocess.run([sys.executable, exporter], check=False)
    print(f"wrote {SHEET_PHOTO_HEADER} for {len(row_map)} sheet rows (backup in {BACKUP_DIR})")


def listings_hash(listings, scouting=None):
    obj = listings if scouting is None else {"listings": listings, "scouting": scouting}
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# ---------------------------------------------------------------- addedAt (first-seen date) + scouting focus
def local_today():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Detroit")).date().isoformat()
    except Exception:
        return datetime.now().date().isoformat()


def seed_added_at_from_history():
    """First feed version each id appeared in (git history of feed/listings.json), as the commit's local date."""
    first = {}
    try:
        revs = subprocess.run(["git", "-C", REPO, "log", "--reverse", "--format=%H %cI", "--", "feed/listings.json"],
                              check=True, capture_output=True, text=True).stdout.split("\n")
    except Exception:
        return first
    for line in filter(None, revs):
        h, t = line.split()
        try:
            d = json.loads(subprocess.run(["git", "-C", REPO, "show", f"{h}:feed/listings.json"],
                                          check=True, capture_output=True, text=True).stdout)
        except Exception:
            continue
        for l in d.get("listings", []):
            if l.get("id"):
                first.setdefault(l["id"], t[:10])
    return first


def apply_added_at(listings, today=None):
    """addedAt = the date a listing id first appeared in the published feed. Stable: once recorded in
    baseline/added_at.json it never changes (ids are never removed from the map, so a re-listed id keeps
    its date). New ids get today's date. Returns (map, newly_added_ids)."""
    today = today or local_today()
    try:
        amap = json.load(open(ADDED_AT))
    except (OSError, ValueError):
        amap = seed_added_at_from_history()
    new = []
    for l in listings:
        if l["id"] not in amap:
            amap[l["id"]] = today
            new.append(l["id"])
        l["addedAt"] = amap[l["id"]]
    return amap, new


def write_added_at(amap):
    with open(ADDED_AT, "w") as f:
        json.dump(dict(sorted(amap.items())), f, indent=1)
        f.write("\n")


def apply_status_tracking(listings, path=STATUS_TRACKING):
    """Results of _build/status_rules.py (unreachable/delisted streaks, Off market, page-shows-Sold/Pending).
    A tracked status wins only when its check is at least as recent as the listing's own lastChecked,
    so a newer sheet re-verification is never overridden. Returns the ids changed."""
    try:
        track = json.load(open(path))
    except (OSError, ValueError):
        return []
    changed = []
    for l in listings:
        rec = track.get(l["id"]) or {}
        st, chk = rec.get("status"), rec.get("lastCheck") or ""
        if not st or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", chk) or chk < (l.get("lastChecked") or ""):
            continue
        if st != l["status"]:
            changed.append(f'{l["id"]}: {l["status"]} -> {st}')
            l["status"] = st
        l["lastChecked"] = max(chk, l.get("lastChecked") or "")
        if rec.get("statusChangedAt"):
            l["_trackedSince"] = rec["statusChangedAt"]
    return changed


def apply_status_changes(listings, today=None):
    """statusChangedAt = date the published status last changed (baseline/status_changes.json).
    First run seeds every id with its current status and no date (unknown), except Sold with soldOn.
    Returns (map, changed ids)."""
    today = today or local_today()
    try:
        smap = json.load(open(STATUS_CHANGES))
    except (OSError, ValueError):
        smap = None
    seeding, smap = smap is None, smap or {}
    changed = []
    for l in listings:
        since = l.pop("_trackedSince", None)
        prev = smap.get(l["id"])
        if prev is None or seeding:
            smap[l["id"]] = {"status": l["status"], "since": since or (l.get("soldOn") if l["status"] == "Sold" else None)}
        elif prev.get("status") != l["status"]:
            smap[l["id"]] = {"status": l["status"], "since": since or today}
            changed.append(l["id"])
        if smap[l["id"]].get("since"):
            l["statusChangedAt"] = smap[l["id"]]["since"]
    return smap, changed


def write_status_changes(smap):
    with open(STATUS_CHANGES, "w") as f:
        json.dump(dict(sorted(smap.items())), f, indent=1)
        f.write("\n")


OVERRIDE_KEYS = ("price", "url")


def apply_overrides(listings, path=OVERRIDES):
    """Small, explicit corrections for any listing (baseline included), e.g. a verified price cut.
    baseline/overrides.json: {id: {"price": str, "url": str, "verified": "YYYY-MM-DD", "source": url}}.
    Only price and url are overridable; unknown ids or keys fail the publish."""
    if not os.path.exists(path):
        return [], []
    data = json.load(open(path))
    by_id = {l["id"]: l for l in listings}
    errs, applied = [], []
    for lid, o in data.items():
        if lid.startswith("_"):
            continue
        if lid not in by_id:
            errs.append(f"override for unknown id {lid}")
            continue
        bad = [k for k in o if k not in OVERRIDE_KEYS + ("verified", "source", "note")]
        if bad or not o.get("verified"):
            errs.append(f"override {lid}: bad keys {bad} or missing 'verified' date")
            continue
        for k in OVERRIDE_KEYS:
            v = o.get(k)
            if isinstance(v, str) and v.strip():
                if k == "url" and not v.startswith("https://"):
                    errs.append(f"override {lid}: url must be https")
                    continue
                by_id[lid][k] = v.strip()
        by_id[lid]["lastChecked"] = max(by_id[lid].get("lastChecked", ""), o["verified"])
        applied.append(lid)
    return applied, errs


def load_scouting(path=SCOUTING):
    """Optional {focus: ['MI','OH'], label: 'Michigan & Ohio', since: 'YYYY-MM-DD'} -> feed envelope 'scouting'.
    Missing file or empty focus -> no block. Only these three keys are ever published."""
    if not os.path.exists(path):
        return None, []
    try:
        raw = json.load(open(path))
    except ValueError as e:
        return None, [f"scouting_focus.json is not valid JSON: {e}"]
    focus = [str(x).strip().upper() for x in (raw.get("focus") or []) if str(x).strip()]
    if not focus:
        return None, []
    errs = [f"scouting focus {x!r} is not a US state code" for x in focus if x not in US_STATES]
    label = str(raw.get("label") or "").strip()
    since = str(raw.get("since") or "").strip()
    if not label:
        errs.append("scouting label missing")
    if re.search(r"triple[\s-]?d|mls", label, re.I):
        errs.append("scouting label contains forbidden text")
    if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        errs.append("scouting since not YYYY-MM-DD")
    out = {"focus": focus, "label": label}
    if since:
        out["since"] = since
    return out, errs


# --- Paid Research isolation guard (self-contained; mirrors _build/isolation_guard.py) ---------------
# The paid research service keeps its jobs in a private archive. Nothing from it may ever reach the feed.
PAID_RESEARCH_ARCHIVE = os.path.realpath("/workspace/paid-research-archive")
_PR_JOB_RE = re.compile(r"\bPR-\d{8}-[A-Z0-9]{4}\b")
_PR_MARK_RE = re.compile(r"paid[-_ ]?research", re.I)
_PR_ORIGIN_KEY = re.compile(r"source|origin|provenance|ref", re.I)


def _in_research_archive(path):
    if not path:
        return False
    rp = os.path.realpath(os.path.expanduser(str(path)))
    return rp == PAID_RESEARCH_ARCHIVE or rp.startswith(PAID_RESEARCH_ARCHIVE + os.sep)


def _pr_walk(obj, key=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _pr_walk(v, str(k))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _pr_walk(v, key)
    elif isinstance(obj, str):
        yield key, obj


def paid_research_errs(*groups):
    errs = []
    for rows in groups:
        for r in rows or []:
            for k, v in _pr_walk(r):
                if _PR_JOB_RE.search(v) or (_PR_ORIGIN_KEY.search(k or "") and _PR_MARK_RE.search(v)):
                    rid = r.get("listing_id") or r.get("id") if isinstance(r, dict) else "?"
                    errs.append(f"{rid}: paid-research data refused (field {k!r}); research jobs never enter the feed")
                    break
    return errs


def build_feed_doc(old, h, listings, scouting, heritage_only, keep_version, archive_rows=()):
    return {
        "version": (old.get("version", 0) if keep_version else old.get("version", 0) + 1) if old else 1,
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "count": len(listings),
        "source": ("Twisted Deeds listings feed, FREE PREVIEW LAYER ONLY (schema v3). Field Desk built-in listings (baseline) "
                   "merged with US rows of the Twisted Deeds Master Sheet. Full files are not in this feed. "
                   "Auto-generated by scripts/publish_feed.py; do not edit by hand."),
        "feed_url": FEED_URL,
        "geo_attribution": GEO_ATTRIBUTION,
        "content_hash": h,
        "enums_ext": ENUM_EXT,
        **({"scouting": scouting} if scouting else {}),
        **({"heritage": {"count": len(heritage_only), "url": HERITAGE_URL}} if heritage_only else {}),
        **({"archive": {"count": len(archive_rows), "url": ARCHIVE_URL}} if archive_rows else {}),
        "listings": listings,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sheet-cache", "--sheet", dest="sheet", default=DEFAULT_SHEET_CACHE,
                    help="validated Google Sheet cache CSV (default %(default)s); .xlsx files are refused")
    ap.add_argument("--max-cache-age-hours", type=float, default=24.0,
                    help="refuse a stale sheet cache (default 24 h; --check/--out runs skip the age check)")
    ap.add_argument("--out", help="SCRATCH output dir: write listings.json + listings_full.json there only "
                                  "(no repo/baseline writes, no git, no outbox); version kept when the content hash is unchanged")
    ap.add_argument("--internal", default=DEFAULT_INTERNAL, help="deny-list file (read only for checks)")
    ap.add_argument("--map-layers", default=DEFAULT_MAP_LAYERS, help="our geocodes (US rows only are used)")
    ap.add_argument("--offline-geo", action="store_true", help="use the geocode cache only")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--check", action="store_true", help="build + validate only; write nothing")
    ap.add_argument("--full-out", default=FULL_OUT, help="PRIVATE full-file export (outside the repo)")
    ap.add_argument("--full-only", action="store_true", help="write only the private full file; no feed, no git")
    ap.add_argument("--offline-photos", action="store_true", help="use the photo cache only (no page fetches)")
    ap.add_argument("--refresh-photos", action="store_true", help="re-pull photos for every listing")
    ap.add_argument("--no-sheet-photos", action="store_true", help="do not queue Listing Photos write-backs in the outbox")
    a = ap.parse_args()
    sheet = a.sheet
    if ARCHIVED_XLSX_RE.search(sheet):
        sys.exit("refusing an .xlsx sheet: the archived Master Sheet is retired; use the Google Sheet cache")
    if a.out and os.path.commonpath([os.path.abspath(a.out), REPO]) == REPO:
        sys.exit("--out must be a scratch directory outside the repo")
    _bad = [p for p in (sheet, a.internal, a.map_layers, a.full_out, a.out) if _in_research_archive(p)]
    if _bad:
        sys.exit("refusing input/output path(s) inside the Paid Research Archive: %s" % _bad)
    ss = _sheet_source()
    cache_errs = ss.scc.validate(sheet, None if (a.check or a.out) else a.max_cache_age_hours)
    if cache_errs:
        sys.exit("sheet cache invalid:\n  " + "\n  ".join(cache_errs[:30]))
    sites = ss.sites_by_id(path=sheet)
    sheet_meta = json.load(open(os.path.join(os.path.dirname(os.path.abspath(sheet)), "meta.json")))
    sheet_label = f"Google Sheet {sheet_meta['spreadsheet_id']} (cache {sheet_meta['fetched_at']})"
    base, listings, stats, notes_text, mls_tokens = build(sheet)
    stats["overrides_applied"], OVERRIDE_ERRS = apply_overrides(listings)
    geo = Geocoder(offline=a.offline_geo or bool(a.out))
    outbox = sheet_coordinates(listings, sites, geo, save=not a.out)
    from collections import Counter
    stats["geo"] = dict(Counter(l.get("geo_precision", "none") for l in listings))
    stats["geo_new_requests"] = geo.calls
    if geo.failures:
        stats["geo_failures"] = geo.failures
    from listing_photos import add_photos, image_mls_hits
    stats["photos"] = add_photos(listings, mls_tokens, offline=a.offline_photos, force=a.refresh_photos)
    def _mls_free(im):
        blob = " ".join(str(v) for v in im.values())
        return not any(rx.search(blob) for rx in MLS_URL_RES) and not any(len(t) >= 5 and t.lower() in blob.lower() for t in mls_tokens) \
            and not image_mls_hits(im)
    for l in listings:  # photos whose URL or page link carries an MLS number are dropped (same rule as listing URLs)
        l["_photos"] = [im for im in l.get("_photos", []) if _mls_free(im)]
    stats["photos"]["with_photos_after_mls_scrub"] = sum(1 for l in listings if l["_photos"])
    if not a.no_sheet_photos:
        outbox += outbox_sheet_photos(listings, sites)
    pairs = [split_access(l) for l in listings]
    listings, full = [p for p, _ in pairs], [f for _, f in pairs]
    full_by_id = {f["listing_id"]: f for f in full}
    sheet_drift, SHEET_ERRS = apply_sheet_wins(listings, sites)
    stats["sheet_wins_drift"] = sheet_drift
    n_town, ARCH_PRIV_ERRS = archive_privacy(listings)
    stats["archive_town_rows_sanitised"] = n_town
    stats["sheet_outbox_proposals"] = len(outbox)
    added_map, newly = apply_added_at(listings)
    stats["added_at_new_ids"] = newly
    stats["status_tracking_applied"] = apply_status_tracking(listings)
    status_map, status_changed = apply_status_changes(listings)
    stats["status_changed_ids"] = status_changed
    from collections import Counter as _C
    stats["status_counts"] = dict(_C(l["status"] for l in listings))
    scouting, scout_errs = load_scouting()
    stats["scouting"] = scouting
    stats["schema_version"] = SCHEMA_VERSION
    stats["private_full_records"] = len(full)
    errs = (validate(base, listings) + enforce_exclusions(base, listings, notes_text, mls_tokens, a.internal)
            + check_locked(listings, full_by_id) + check_full_private(full, notes_text, mls_tokens, a.internal) + scout_errs
            + HERITAGE_ERRS + ARCHIVE_ERRS + ARCH_PRIV_ERRS + OVERRIDE_ERRS + SHEET_ERRS + paid_research_errs(listings, full, [scouting] if scouting else []))
    # Heritage Homes: heritage-only listings go to feed/heritage.json, never into the core feed/listings.json
    heritage_only = [l for l in listings if l.get("collection") == "heritage"]
    listings = [l for l in listings if l.get("collection") != "heritage"]
    # The Archive (2026-11-16): places NOT for sale go to feed/archive.json, never into the core listings.json
    archive_rows = [l for l in listings if l.get("collection") == "archive"]
    listings = [l for l in listings if l.get("collection") != "archive"]
    if os.path.exists(ARCHIVE_FEED):   # rows shipped by scripts/publish_archive.py must not be silently dropped by a full publish
        gone = {x["id"] for x in json.load(open(ARCHIVE_FEED)).get("listings", [])} - {x["id"] for x in archive_rows}
        if gone:
            errs.append(f"feed/archive.json holds Archive rows that are not in the Master Sheet: {sorted(gone)}. Add them to the sheet (and sidecar) first, or the full publish would remove them")
        dup = {x["id"] for x in json.load(open(ARCHIVE_FEED)).get("listings", [])} & {x["id"] for x in listings}
        if dup:   # 2026-11-27: sold homes moved to the Archive (Grymm) must never come back as for-sale rows with their address
            errs.append(f"these ids are on the Archive shelf but would also publish as for-sale rows: {sorted(dup)}. Set them to Archive in the Master Sheet first")
    stats["archive"] = {"archive_rows": len(archive_rows), "town_precision": sum(1 for l in archive_rows if l.get("geo_precision") == "town"),
                        "with_media": sum(1 for l in archive_rows if l.get("media")), "crew_featured": sum(1 for l in archive_rows if l.get("crew_featured"))}
    stats["heritage"] = {"heritage_only": len(heritage_only), "core_cross_listed": sum(1 for l in listings if l.get("heritage"))}
    print(json.dumps({k: v for k, v in stats.items()}, indent=1))
    if HERITAGE_ERRS:
        print("heritage rows: " + str(len(HERITAGE_ERRS)) + " problem(s)")
    if errs:
        print("VALIDATION FAILED:\n  " + "\n  ".join(errs))
        sys.exit(1)
    print(f"valid: {len(listings)} preview-only listings from {sheet_label}; locked-field check passed")
    if a.check:
        return
    if a.out:   # scratch build (acceptance tests): nothing in the repo, baseline, sheet outbox or git is touched
        os.makedirs(a.out, exist_ok=True)
        write_full(os.path.join(a.out, "listings_full.json"), full, sheet_label)
        h = listings_hash(listings, scouting)
        if heritage_only:
            h = hashlib.sha256((h + listings_hash(heritage_only)).encode()).hexdigest()
        if archive_rows:
            h = hashlib.sha256((h + listings_hash(archive_rows)).encode()).hexdigest()
        old = json.load(open(FEED)) if os.path.exists(FEED) else None
        same = bool(old and old.get("content_hash") == h)
        feed = build_feed_doc(old, h, listings, scouting, heritage_only, same, archive_rows)
        with open(os.path.join(a.out, "listings.json"), "w") as f:
            json.dump(feed, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"scratch feed v{feed['version']} written to {a.out} (content hash {'UNCHANGED' if same else 'CHANGED'} vs {FEED})")
        return
    write_full(a.full_out, full, sheet_label)
    if a.full_only:
        return
    if outbox:
        print(f"sheet outbox: {ss.outbox_add(outbox, 'publish_feed.py')} new proposal(s) in {ss.OUTBOX} (agent applies them)")
    write_added_at(added_map)
    write_status_changes(status_map)
    h = listings_hash(listings, scouting)
    if heritage_only:   # empty collection -> core hash unchanged, so no republish just for the new schema
        h = hashlib.sha256((h + listings_hash(heritage_only)).encode()).hexdigest()
    if archive_rows:    # same rule: an empty Archive changes nothing
        h = hashlib.sha256((h + listings_hash(archive_rows)).encode()).hexdigest()
    old = json.load(open(FEED)) if os.path.exists(FEED) else None
    if old and old.get("content_hash") == h:
        print("feed unchanged; nothing to publish")
        return
    feed = build_feed_doc(old, h, listings, scouting, heritage_only, False, archive_rows)
    bad = check_locked(listings, full_by_id, feed.keys())
    if bad:
        sys.exit("VALIDATION FAILED (envelope):\n  " + "\n  ".join(bad))
    os.makedirs(os.path.dirname(FEED), exist_ok=True)
    with open(FEED, "w") as f:
        json.dump(feed, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"wrote feed v{feed['version']} ({len(listings)} listings)")
    if heritage_only or os.path.exists(HERITAGE_FEED):
        hfeed = {k: feed[k] for k in ("version", "schema_version", "generated_at", "geo_attribution", "enums_ext")}
        hfeed.update(count=len(heritage_only), collection="heritage", feed_url=HERITAGE_URL, core_feed_url=FEED_URL,
                     source=("Twisted Deeds HERITAGE HOMES collection, FREE PREVIEW LAYER ONLY. Separate from the core feed: "
                             "houses held by one family for 100+ continuous years. Auto-generated by scripts/publish_feed.py."),
                     content_hash=listings_hash(heritage_only), listings=heritage_only)
        bad = check_locked(heritage_only, full_by_id, hfeed.keys())
        if bad:
            sys.exit("VALIDATION FAILED (heritage envelope):\n  " + "\n  ".join(bad))
        with open(HERITAGE_FEED, "w") as f:
            json.dump(hfeed, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"wrote heritage collection ({len(heritage_only)} listings)")
    if archive_rows or os.path.exists(ARCHIVE_FEED):
        afeed = {k: feed[k] for k in ("version", "schema_version", "generated_at", "geo_attribution", "enums_ext")}
        afeed.update(count=len(archive_rows), collection="archive", feed_url=ARCHIVE_URL, core_feed_url=FEED_URL,
                     source=("Twisted Deeds ARCHIVE shelf, FREE PREVIEW LAYER ONLY. Verified dark-history places that are NOT for sale "
                             "(haunted TV leads and sold listings). Town-precision rows carry no street address or exact pin. "
                             "Auto-generated by scripts/publish_feed.py."),
                     content_hash=listings_hash(archive_rows), listings=archive_rows)
        bad = check_locked(archive_rows, full_by_id, afeed.keys())
        if bad:
            sys.exit("VALIDATION FAILED (archive envelope):\n  " + "\n  ".join(bad))
        with open(ARCHIVE_FEED, "w") as f:
            json.dump(afeed, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"wrote archive shelf ({len(archive_rows)} records)")
    git = lambda *c: subprocess.run(["git", "-C", REPO, *c], check=True, capture_output=True, text=True).stdout
    tracked = ["feed/listings.json", *(["feed/heritage.json"] if os.path.exists(HERITAGE_FEED) else []), *(["feed/archive.json"] if os.path.exists(ARCHIVE_FEED) else []), "baseline/geocode_cache.json", "baseline/photo_cache.json", "baseline/added_at.json",
               "baseline/status_changes.json", "photos",
               *(["baseline/overrides.json"] if os.path.exists(OVERRIDES) else [])]
    os.makedirs(os.path.join(REPO, "photos"), exist_ok=True)
    git("add", "-A", *tracked)
    if not git("status", "--porcelain", *tracked).strip():
        print("no git changes")
        return
    git("commit", "-m", f"Feed v{feed['version']}: {len(listings)} listings (Google Sheet, cache {sheet_meta['fetched_at']})")
    if not a.no_push:
        git("push", "origin", "HEAD:main")
        print("pushed to origin/main")


if __name__ == "__main__":
    main()
