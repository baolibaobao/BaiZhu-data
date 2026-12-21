#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BaiZhu TFT public data fetcher.

Fetches ALL lineup sources used by BaiZhu:
  * DataTFT  : api.datatft.com /team/rank, /team/comps, /team/list (+ augment-tier/config)
  * OP.GG    : op.gg/zh-cn/tft/meta-trends/comps.md (+ augments.md)
  * Tencent  : game.gtimg.cn official lineup_detail_total.json (s19/channel 6)
  * MetaTFT  : api-hc.metatft.com/tft-comps-api/comp_options?queue=1100

Design rules (crawl speed matters more than interval):
  * strictly sequential requests, one connection at a time;
  * minimum 2.5s gap between requests, short timeouts, at most 2 retries;
  * 403/429 are never retried and never bypassed;
  * every payload is validated before it can replace normalized data;
  * a failed source keeps the previous good normalized file and is reported in meta.json.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "tft" / "set19"
RAW = DATA / "raw"
CATALOG = ROOT / "catalog"
SEASON = 19
UA = "BaiZhuDataBot/1.0 (+https://github.com/baolibaobao/BaiZhu-data)"
MIN_GAP = 2.5          # seconds between any two HTTP requests
TIMEOUT = 45           # seconds per request (MetaTFT payload ~6 MB)
MAX_RETRIES = 2        # extra attempts for transient errors only

_last_request = 0.0


def log(*a):
    print(*a, flush=True)


def http(method: str, url: str, body=None, headers=None, timeout=TIMEOUT):
    """Single polite HTTP request with retry/backoff. Returns (status, bytes, meta)."""
    global _last_request
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h["Content-Type"] = "application/json"
    last_err = ""
    for attempt in range(MAX_RETRIES + 1):
        wait = MIN_GAP - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        t0 = time.monotonic()
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                _last_request = time.monotonic()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return r.status, raw, {"elapsed_ms": int((time.monotonic() - t0) * 1000), "bytes": len(raw)}
        except urllib.error.HTTPError as e:
            _last_request = time.monotonic()
            last_err = f"HTTP {e.code}"
            if e.code in (403, 429) or e.code < 500:
                break
        except Exception as e:  # URLError, timeout, ssl, ...
            _last_request = time.monotonic()
            last_err = f"{type(e).__name__}: {e}"
        if attempt < MAX_RETRIES:
            time.sleep(10 * (3 ** attempt))
    return 0, b"", {"error": last_err}


# --------------------------------------------------------------------------- catalog
def load_catalog():
    champs = json.loads((CATALOG / "champions.json").read_text(encoding="utf-8"))["data"]
    items = json.loads((CATALOG / "items.json").read_text(encoding="utf-8"))["data"]
    by_key = {c["key"]: c for c in champs}
    by_name = {c["name_cn"]: c for c in champs}
    item_keys = {it["key"] for it in items}
    item_by_name = {it["name_cn"]: it["key"] for it in items}
    trait_map = {}
    for c in champs:
        for tr in c.get("traits", []) or []:
            kw = tr.get("keyword")
            if kw and tr.get("name_cn"):
                trait_map[kw] = tr["name_cn"]
    return by_key, by_name, item_keys, item_by_name, trait_map


BY_KEY, BY_NAME, ITEM_KEYS, ITEM_BY_NAME, TRAIT_MAP = load_catalog()


def hero(key, star=1, items=None, carry=False, location=""):
    c = BY_KEY[key]
    return {
        "key": c["key"],
        "id": str(c.get("id", c.get("chess_id", ""))),
        "name_cn": c["name_cn"],
        "cost": int(c.get("cost") or 0),
        "star": int(star or 1),
        "carry": bool(carry),
        "location": location or "",
        "items": [x for x in (items or []) if x in ITEM_KEYS],
    }


# --------------------------------------------------------------------------- normalizers
def norm_datatft_rank(rank):
    lst = rank["data"]["list"]
    out = []
    for i, e in enumerate(lst):
        hs = []
        for h in e.get("heros", []) or []:
            key = h.get("key")
            if key not in BY_KEY:
                continue
            carry = (str(h.get("id", "")) == str(e.get("heroId", ""))) or (key == e.get("heroId"))
            hs.append(hero(key, h.get("stars", 1), h.get("tftEquips"), carry))
        if not hs:
            continue
        out.append({
            "id": f"datatft:{e.get('id', i)}",
            "name": e.get("title") or f"DataTFT {e.get('id', i)}",
            "tier": e.get("tier") or "",
            "author": "DataTFT",
            "heroes": hs,
            "stage_heroes": {"l9": hs},
            "notes": {"early": "", "roll": "", "equipment": "", "location": "", "enemy": "", "hex": ""},
            "level": {"need": "", "early": "", "mid": ""},
            "rounds": {"early": "", "mid": ""},
            "augments": [],
        })
    return {"count": len(out), "data": out, "schema": "tft_compositions_v1", "season": SEASON}


def parse_opgg_comps(md: str):
    out = []
    for line in md.splitlines():
        if not line.startswith("|"):
            continue
        parts = [p.strip() for p in line.strip().strip("|").split("|")]
        if len(parts) < 10 or not parts[0].isdigit():
            continue
        rank = int(parts[0])
        name, tier = parts[1], parts[2]
        avg = float(parts[3])
        top4, win, pick, games = parts[4], parts[5], float(parts[6]), parts[7]
        units = [x.strip() for x in parts[8].split(",") if x.strip()]
        carry_map = {}
        for seg in re.split(r"[;；]", parts[9]):
            seg = seg.strip()
            if not seg:
                continue
            m = re.match(r"^(.+?)[:：](.+)$", seg)
            if not m:
                continue
            hname, eq = m.group(1).strip(), m.group(2)
            items = []
            for token in re.split(r"[、,，]|和", eq):
                token = token.strip()
                k = ITEM_BY_NAME.get(token)
                if k:
                    items.append(k)
            carry_map[hname] = items
        hs = []
        for un in units:
            c = BY_NAME.get(un)
            if not c:
                continue
            hs.append(hero(c["key"], 1, carry_map.get(un, []), un in carry_map))
        if not hs:
            continue
        # 星级：OP.GG 的 md 不带星级，用「装备最多且费用 <= 3」的单位当主 C → 3 星
        cands = [h for h in hs if h["cost"] <= 3 and (h["items"] or h["carry"])]
        if cands and not any(h["star"] >= 3 for h in hs):
            best = min(cands, key=lambda h: (-len(h["items"]), h["cost"]))
            best["star"] = 3
        out.append({"rank": rank, "name": name, "tier": tier, "avg": avg, "top4": top4,
                    "win": win, "pick": pick, "games": games, "heroes": hs})
    out.sort(key=lambda x: x["rank"])
    return out


def norm_official(raw):
    out = []
    for it in raw.get("lineup_list", []) or []:
        det = it.get("detail")
        if isinstance(det, str):
            try:
                det = json.loads(det, strict=False)
            except Exception:
                det = {}
        if not isinstance(det, dict):
            det = {}
        hs = []
        src = det.get("hero_location") or det.get("hero_location_l9") or []
        for h in src:
            if not isinstance(h, dict):
                continue
            key = h.get("hero_id")
            if key not in BY_KEY:
                continue
            eq = h.get("equipment_id") or ""
            if isinstance(eq, list):
                eqs = eq
            else:
                eqs = re.split(r"[,，;；]", str(eq))
            items = [x.strip() for x in eqs if x.strip() in ITEM_KEYS]
            hs.append(hero(key, int(h.get("numStar") or 1), items,
                           bool(h.get("is_carry_hero")), str(h.get("location") or "")))
        if not hs:
            continue
        author = (it.get("lineupauthor_data") or {}).get("name", "")
        out.append({
            "id": f"official:{it.get('id')}",
            "name": det.get("line_name") or str(it.get("id")),
            "tier": it.get("quality") or "",
            "author": author,
            "heroes": hs,
            "needLevel": int(det.get("needLevel") or 0),
            "line_tag": str(det.get("line_tag") or ""),
        })
    return out


def norm_metatft(raw, limit=120, carry_by_cluster=None):
    opts = raw.get("results", {}).get("options", {})
    carry_by_cluster = carry_by_cluster or {}
    cands = []
    for cluster, levels in opts.items():
        if not isinstance(levels, dict):
            continue
        best = None
        for lv in ("7", "8", "9"):
            for e in levels.get(lv, []) or []:
                if not isinstance(e, dict):
                    continue
                sc = float(e.get("score") or 0)
                if best is None or sc > best[0]:
                    best = (sc, e)
        if best:
            cands.append(best[1])
    cands.sort(key=lambda e: float(e.get("score") or 0), reverse=True)
    out = []
    for e in cands:
        if len(out) >= limit:
            break
        keys = [k for k in str(e.get("units_list", "")).split("&") if k in BY_KEY]
        if not keys:
            continue
        traits = [t for t in str(e.get("traits_list", "")).split("&") if t]
        tname = ""
        if traits:
            base = re.sub(r"_\d+$", "", traits[0])
            tname = TRAIT_MAP.get(base, "")
        hs = [hero(k) for k in keys]
        # 星级：MetaTFT 的 comp_options 不带星级，用 comp_builds 里该 cluster「出装最多」的单位
        # 当主 C；主 C 费用 <= 3 的按 3 星（重抽阵容），否则保持 2 星。
        carry = carry_by_cluster.get(str(e.get("cluster") or ""))
        if carry:
            for h in hs:
                if h["key"] == carry and h["cost"] <= 3:
                    h["star"] = 3
                    break
        top_units = sorted(hs, key=lambda h: -h["cost"])[:2]
        name = ((tname + " ") if tname else "") + "/".join(h["name_cn"] for h in top_units)
        sc = float(e.get("score") or 0)
        tier = "S" if sc >= 150 else "A" if sc >= 120 else "B"
        out.append({
            "name": name,
            "tier": tier,
            "authors": "MetaTFT",
            "avg": float(e.get("avg") or 0),
            "count": int(e.get("count") or 0),
            "score": sc,
            "cluster": str(e.get("cluster") or ""),
            "heroes": hs,
            "stage_heroes": {"l9": hs},
        })
    return out


# --------------------------------------------------------------------------- DataTFT augment ratings
def parse_augment_group(t: str):
    """Decode one DataTFT rating group into a list of 2-char augment codes.

    Format (reverse engineered from the official site's augmentTier helper):
      code := [A-Za-z0-9]{2}
      optional top attachment: '1' codes '1'  or '(' codes ')'
      optional bottom attachment: '2' codes '2' or '[' codes ']'
    """
    out = []
    e = 0
    n = len(t)
    while e < n:
        s = t[e:e + 2]
        if not re.fullmatch(r"[A-Za-z0-9]{2}", s):
            return None
        e += 2
        if e < n and t[e] in ("1", "("):
            end = "1" if t[e] == "1" else ")"
            e += 1
            while e < n and t[e] != end:
                if not re.fullmatch(r"[A-Za-z0-9]{2}", t[e:e + 2]):
                    return None
                e += 2
            if e >= n or t[e] != end:
                return None
            e += 1
        if e < n and t[e] in ("2", "["):
            end = "2" if t[e] == "2" else "]"
            e += 1
            while e < n and t[e] != end:
                if not re.fullmatch(r"[A-Za-z0-9]{2}", t[e:e + 2]):
                    return None
                e += 2
            if e >= n or t[e] != end:
                return None
            e += 1
        out.append(s)
    return out


def apply_datatft_augments(cfg):
    """Decode DataTFT augment-tier/config and write normalized augments.json.

    Official front-end weighted algorithm (augmentTier helper):
      * every author with enabled && weight>0 contributes each rarity string;
      * string = 6 '*'-separated parts, parts[0..4] = S,A,B,C,D groups, parts[5] = 's<season>';
      * each code in group d earns (4-d)*weight, weight accumulates;
      * avg = score/weight; S>=3.25, A>=2.5, B>=1.75, C>=1, else D.
    """
    d = cfg["data"]
    version = str(d.get("version") or "")
    authors = [a for a in d.get("authors", []) if a.get("enabled") and float(a.get("weight") or 0) > 0]
    if not authors:
        raise ValueError("no enabled DataTFT rating authors")
    path = DATA / "augments.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    augs = doc["data"]
    by_code = {a["key"]: a for a in augs if a.get("key")}
    score = defaultdict(float)
    wsum = defaultdict(float)
    parsed_codes = 0
    unknown_codes = set()
    for au in authors:
        w = float(au["weight"])
        for rarity in ("silver", "gold", "prismatic"):
            parts = str(au.get(rarity) or "").split("*")
            if len(parts) != 6 or parts[5] != f"s{d['season']}":
                continue
            seen = set()
            for tier_idx, grp in enumerate(parts[:5]):
                codes = parse_augment_group(grp)
                if codes is None:
                    raise ValueError(f"bad rating group: author={au.get('nameZh')} rarity={rarity} tier={tier_idx}")
                for code in codes:
                    if code in seen:
                        continue
                    seen.add(code)
                    a = by_code.get(code)
                    if not a:
                        unknown_codes.add(code)
                        continue
                    parsed_codes += 1
                    score[a["id"]] += (4 - tier_idx) * w
                    wsum[a["id"]] += w
    tiers = Counter()
    matched = 0
    for a in augs:
        i = a["id"]
        if i in wsum and wsum[i] > 0:
            avg = score[i] / wsum[i]
            tier = "S" if avg >= 3.25 else "A" if avg >= 2.5 else "B" if avg >= 1.75 else "C" if avg >= 1 else "D"
            a["rating"] = tier
            a["ratingScore"] = round(avg, 2)
            a["ratingSource"] = "datatft"
            tiers[tier] += 1
            matched += 1
        else:
            a["rating"] = None
            a["ratingScore"] = None
            a["ratingSource"] = "datatft"
    doc["rating_version"] = version
    doc["rating_source"] = "DataTFT augment-tier/config"
    doc["rating_updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_json(path, doc)
    return {"version": version, "authors": [a.get("nameZh") for a in authors],
            "parsed_codes": parsed_codes, "unknown_codes": sorted(unknown_codes),
            "matched": matched, "total": len(augs), "tiers": dict(tiers)}


# --------------------------------------------------------------------------- validators
def v_datatft_comps(d):
    return isinstance(d, dict) and d.get("code") == 1 and len(d.get("data", {}).get("list", [])) >= 10


def v_datatft_rank(d):
    return isinstance(d, dict) and d.get("code") == 1 and len(d.get("data", {}).get("list", [])) >= 10


def v_datatft_list(d):
    return isinstance(d, dict) and d.get("code") == 1 and len(d.get("data", {}).get("list", [])) >= 10


def v_datatft_aug(d):
    return isinstance(d, dict) and d.get("code") == 1 and isinstance(d.get("data", {}).get("authors"), list)


def v_opgg_comps(md: str):
    return "## 阵容梯度表" in md and len(parse_opgg_comps(md)) >= 10


def v_opgg_aug(md: str):
    return "强化符文" in md or "augments" in md.lower()


def v_official(d):
    return isinstance(d, dict) and len(d.get("lineup_list", [])) >= 10


def v_metatft(d):
    opts = d.get("results", {}).get("options", {}) if isinstance(d, dict) else {}
    return isinstance(opts, dict) and len(opts) >= 10


# --------------------------------------------------------------------------- main
def write_json(path: Path, obj, indent=None):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    RAW.mkdir(parents=True, exist_ok=True)
    sources = {}
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def record(name, url, method, status, meta, ok, note=""):
        sources[name] = {"url": url, "method": method, "http_status": status,
                         "ok": bool(ok), "elapsed_ms": meta.get("elapsed_ms", 0),
                         "bytes": meta.get("bytes", 0), "note": note}
        if meta.get("error"):
            sources[name]["error"] = meta["error"]
        log(f"[{name}] ok={ok} status={status} bytes={meta.get('bytes', 0)} {meta.get('error', '')} {note}")

    # 1) DataTFT team rank (normalized into client's compositions.json)
    url = "https://api.datatft.com/team/rank"
    st, raw, meta = http("POST", url, {"season": str(SEASON)})
    ok = False
    if st == 200:
        try:
            d = json.loads(raw.decode("utf-8"))
            ok = v_datatft_rank(d)
            if ok:
                (RAW / "datatft_team_rank.json").write_bytes(raw)
                write_json(DATA / "compositions.json", norm_datatft_rank(d))
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("datatft_team_rank", url, "POST", st, meta, ok)

    # 2) DataTFT team comps (raw, tier list / titles)
    url = "https://api.datatft.com/team/comps"
    st, raw, meta = http("POST", url, {"season": str(SEASON)})
    ok = False
    if st == 200:
        try:
            d = json.loads(raw.decode("utf-8"))
            ok = v_datatft_comps(d)
            if ok:
                (RAW / "datatft_team_comps.json").write_bytes(raw)
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("datatft_team_comps", url, "POST", st, meta, ok)

    # 3) DataTFT team list (raw, detailed lineups)
    url = "https://api.datatft.com/team/list"
    st, raw, meta = http("POST", url, {"season": str(SEASON), "includeRosterGroups": True})
    ok = False
    if st == 200:
        try:
            d = json.loads(raw.decode("utf-8"))
            ok = v_datatft_list(d)
            if ok:
                (RAW / "datatft_team_list.json").write_bytes(raw)
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("datatft_team_list", url, "POST", st, meta, ok)

    # 4) DataTFT augment tier config (raw; encoded ratings)
    url = "https://api.datatft.com/augment-tier/config?platform=tft&season=19"
    st, raw, meta = http("GET", url)
    ok = False
    aug_note = ""
    aug_stats = None
    if st == 200:
        try:
            d = json.loads(raw.decode("utf-8"))
            ok = v_datatft_aug(d)
            if ok:
                (RAW / "datatft_augment_tier.json").write_bytes(raw)
                try:
                    aug_stats = apply_datatft_augments(d)
                    aug_note = f"decoded v{aug_stats['version']}: {aug_stats['matched']}/{aug_stats['total']} rated"
                except Exception as e:
                    ok = False
                    meta["error"] = f"decode: {e}"
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("datatft_augment_tier", url, "GET", st, meta, ok, aug_note)

    # 5) OP.GG lineups markdown
    url = "https://op.gg/zh-cn/tft/meta-trends/comps.md"
    st, raw, meta = http("GET", url)
    ok = False
    if st == 200:
        try:
            md = raw.decode("utf-8")
            ok = v_opgg_comps(md)
            if ok:
                (RAW / "opgg_comps.md").write_bytes(raw)
                write_json(DATA / "compositions_opgg.json", parse_opgg_comps(md))
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("opgg_comps", url, "GET", st, meta, ok)

    # 6) OP.GG augment tiers markdown (raw; may be empty for a fresh patch)
    url = "https://op.gg/zh-cn/tft/meta-trends/augments.md"
    st, raw, meta = http("GET", url)
    ok = False
    note = ""
    if st == 200:
        try:
            md = raw.decode("utf-8")
            ok = v_opgg_aug(md)
            if ok:
                (RAW / "opgg_augments.md").write_bytes(raw)
                zero = bool(re.search(r"OP\s+0,\s*S\s+0,\s*A\s+0", md))
                note = "raw fetched; ratings empty for current patch, normalized ratings come from DataTFT" if zero else "raw fetched (not used for normalized ratings; DataTFT is the rating source)"
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("opgg_augments", url, "GET", st, meta, ok, note)

    # 7) Tencent official lineups
    url = "https://game.gtimg.cn/images/lol/act/tftzlkauto/json/lineupJson/s19/6/lineup_detail_total.json"
    st, raw, meta = http("GET", url, headers={"Referer": "https://lol.qq.com/"})
    ok = False
    if st == 200:
        try:
            d = json.loads(raw.decode("utf-8"))
            ok = v_official(d)
            if ok:
                (RAW / "official_lineups.json").write_bytes(raw)
                write_json(DATA / "compositions_official.json", norm_official(d))
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("official_lineups", url, "GET", st, meta, ok)

    # 8) MetaTFT comp options (large raw; normalized top120)
    #    先取 comp_builds（每 cluster 各单位出装统计），用来推断主 C → 星级
    carry_by_cluster = {}
    try:
        url_b = "https://api-hc.metatft.com/tft-comps-api/comp_builds?queue=1100"
        st_b, raw_b, meta_b = http("GET", url_b)
        if st_b == 200:
            db = json.loads(raw_b.decode("utf-8"))
            (RAW / "metatft_builds.json").write_bytes(raw_b)
            for cluster, info in (db.get("results") or {}).items():
                builds = info.get("builds") or []
                if not builds:
                    continue
                best = max(builds, key=lambda b: int(b.get("count") or 0))
                if best.get("unit"):
                    carry_by_cluster[str(cluster)] = best["unit"]
        record("metatft_builds", url_b, "GET", st_b, meta_b, st_b == 200)
    except Exception as e:
        record("metatft_builds", "comp_builds", "GET", 0, {"error": f"parse: {e}"}, False)

    url = "https://api-hc.metatft.com/tft-comps-api/comp_options?queue=1100"
    st, raw, meta = http("GET", url)
    ok = False
    if st == 200:
        try:
            d = json.loads(raw.decode("utf-8"))
            ok = v_metatft(d)
            if ok:
                (RAW / "metatft_comps.json").write_bytes(raw)
                write_json(DATA / "compositions_metatft.json",
                           norm_metatft(d, carry_by_cluster=carry_by_cluster))
        except Exception as e:
            meta["error"] = f"parse: {e}"
    record("metatft_comps", url, "GET", st, meta, ok)

    # counts + bundle
    def load(name):
        p = DATA / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    datatft = load("compositions.json")
    opgg = load("compositions_opgg.json")
    official = load("compositions_official.json")
    metatft = load("compositions_metatft.json")
    aug = load("augments.json")

    counts = {
        "datatft": len((datatft or {}).get("data", [])),
        "opgg": len(opgg or []),
        "official": len(official or []),
        "metatft": len(metatft or []),
        "augments_total": len((aug or {}).get("data", [])),
        "augments_rated": sum(1 for a in (aug or {}).get("data", []) if a.get("rating")),
    }
    meta_doc = {
        "generated_at": generated_at,
        "season": SEASON,
        "schema": "baizhu_data_meta_v1",
        "github_run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "counts": counts,
        "sources": sources,
        "augment_note": "augments.json ratings are decoded from DataTFT augment-tier/config using the official weighted algorithm (S/A/B/C/D); OP.GG augments.md is kept as raw only.",
        "augment_stats": aug_stats,
    }
    write_json(DATA / "meta.json", meta_doc, indent=2)

    bundle = {
        "schema": "baizhu_tft_data_v1",
        "generated_at": generated_at,
        "season": SEASON,
        "counts": counts,
        "sources": {k: {"ok": v["ok"], "url": v["url"], "http_status": v["http_status"]} for k, v in sources.items()},
        "compositions": {
            "datatft": (datatft or {}).get("data", []),
            "opgg": opgg or [],
            "official": official or [],
            "metatft": metatft or [],
        },
        "augments": aug or {},
    }
    write_json(DATA / "latest.json", bundle)

    failed = [k for k, v in sources.items() if not v["ok"]]
    log("counts:", json.dumps(counts, ensure_ascii=False))
    if failed:
        log("FAILED SOURCES:", ", ".join(failed))
        return 1
    log("all sources fetched and validated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
