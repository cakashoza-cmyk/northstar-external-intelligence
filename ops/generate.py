#!/usr/bin/env python3
"""Northstar data refresh. Free public sources only, no API keys, no LLM.

Pulls live values (FRED/EIA, RBI homepage, ECB reference FX, OECD CPI, Macro Core/MoSPI dataset),
merges them with hand-verified indicators (ops/manual.json), fills the narrative templates in
ops/content.json with those values and writes data.js deterministically.

Rules: a failed fetch keeps the previous value, marked STALE with its date (never blank, never zero).
data.js is rewritten only if something material changed. Prints a change summary.

Usage: python3 ops/generate.py [--dry]
"""
import csv, hashlib, io, json, os, re, statistics, subprocess, sys, time, urllib.request
import datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OPS = ROOT / "ops"
STATE = ROOT / "state" / "indicators.json"
META = ROOT / "state" / "meta.json"
OUT = ROOT / "data.js"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime.now(IST).replace(microsecond=0)
TODAY = os.environ.get("NORTHSTAR_TODAY") or NOW.date().isoformat()
NOW_ISO = NOW.isoformat()
DRY = "--dry" in sys.argv
UA = {"User-Agent": "Mozilla/5.0 (Northstar data refresh; github.com/cakashoza-cmyk/northstar-external-intelligence)"}
MACRO_CORE = os.environ.get("MACRO_CORE_DIR", "/workspace/macro-core")
ERRORS = {}
WARN = []


def get(url, timeout=60, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(2 * (i + 1))
    raise last


MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def fmt_date(s):
    if not s:
        return "Unknown"
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return "%d %s %s" % (int(m.group(3)), MONTHS[int(m.group(2)) - 1], m.group(1))
    m = re.fullmatch(r"(\d{4})-(\d{2})", s)
    if m:
        return "%s %s" % (MONTHS[int(m.group(2)) - 1], m.group(1))
    return s


def load_sources():
    reg = {}
    with open(OPS / "sources.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            reg[r["id"]] = {"id": r["id"], "name": r["source"], "use": r["data"], "period": r["period"],
                            "published": r["published"], "url": r["url"], "type": r["type"]}
    reg.update({
        "A1": {"id": "A1", "name": "US EIA via FRED (Brent spot; 10-year Treasury; VIX; broad dollar index)", "use": "Automated daily series", "period": "daily", "published": "", "url": "https://fred.stlouisfed.org/", "type": "primary (public data service)"},
        "A2": {"id": "A2", "name": "RBI website homepage (policy rates, T-bill cut-offs, call range, G-sec yields)", "use": "Automated cross-check of current rates", "period": "daily", "published": "", "url": "https://www.rbi.org.in/", "type": "primary"},
        "A3": {"id": "A3", "name": "ECB reference rate via Frankfurter API (USD/INR)", "use": "Automated daily FX reference", "period": "daily", "published": "", "url": "https://api.frankfurter.dev/", "type": "primary-derived (ECB reference rates)"},
        "A4": {"id": "A4", "name": "OECD Prices dataset (India CPI y/y, from MoSPI)", "use": "Automated monthly CPI", "period": "monthly", "published": "", "url": "https://data-explorer.oecd.org/", "type": "primary-derived"},
        "A5": {"id": "A5", "name": "Macro Core dataset (MoSPI/OEA WPI and IIP, FRED freight PPI, World Bank Pink Sheet)", "use": "Input costs and activity, pulled from the origin/main branch of the maintainer's Macro Core repo", "period": "monthly", "published": "", "url": "https://esankhyiki.mospi.gov.in/", "type": "primary-derived"},
    })
    return reg


def rec(id, label, group, value, unit, display, obs, source, url, stype, note=None, obs_label=None):
    return {"id": id, "label": label, "group": group, "kind": "auto", "value": value, "unit": unit, "display": display,
            "obs": obs, "obs_label": obs_label, "source": source, "url": url, "source_type": stype, "note": note}


def fred_rows(sid, cosd):
    txt = get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=%s&cosd=%s" % (sid, cosd))
    rows = [r for r in csv.reader(io.StringIO(txt)) if len(r) > 1 and r[1] not in (".", "")][1:]
    out = [(r[0], float(r[1])) for r in rows]
    if not out:
        raise ValueError("empty FRED series " + sid)
    return out


def f_fred():
    out = {}
    rows = fred_rows("DCOILBRENTEU", "2026-09-01")
    d, v = rows[-1]
    url = "https://fred.stlouisfed.org/series/DCOILBRENTEU"
    src = "US EIA Brent spot via FRED (DCOILBRENTEU)"
    out["brent_eia"] = rec("brent_eia", "Brent spot (EIA via FRED), latest", "crude", v, "US$/bbl", "US$%.2f/bbl" % v, d, src, url, "primary")
    for mid, ym, lab in (("brent_oct_avg", "2026-10", "Oct 2026"), ("brent_nov_avg", "2026-11", "Nov 2026")):
        vals = [x for dd, x in rows if dd.startswith(ym)]
        if vals:
            mean = statistics.mean(vals)
            out[mid] = rec(mid, "Brent monthly average, " + lab + " (computed from EIA daily)", "crude", round(mean, 2), "US$/bbl",
                           "US$%.2f/bbl" % mean, ym, src, url, "primary (computed)", note="Mean of %d daily observations." % len(vals))
    for rid, sid, label, unit, fmt, grp in (
        ("us10y", "DGS10", "US 10-year Treasury yield", "%", "%.2f%%", "external"),
        ("vix", "VIXCLS", "CBOE VIX", "index", "%.2f", "external"),
        ("usd_broad", "DTWEXBGS", "Broad US dollar index (Fed)", "index", "%.2f", "external")):
        try:
            r2 = fred_rows(sid, "2026-11-01")
            d2, v2 = r2[-1]
            out[rid] = rec(rid, label, grp, v2, unit, fmt % v2, d2, "FRED " + sid, "https://fred.stlouisfed.org/series/" + sid, "primary")
        except Exception as e:
            ERRORS[rid] = "%s: %s" % (type(e).__name__, str(e)[:120])
    return out


def f_fx():
    j = json.loads(get("https://api.frankfurter.dev/v1/latest?base=USD&symbols=INR"))
    v = float(j["rates"]["INR"])
    return {"usdinr": rec("usdinr", "USD/INR (ECB reference rate)", "external", v, "INR per USD", "₹%.2f" % v, j["date"],
                          "ECB reference rate via Frankfurter API", "https://api.frankfurter.dev/", "primary-derived")}


def f_rbi_home():
    t = get("https://www.rbi.org.in/")
    t = re.sub(r"<script.*?<\/script>|<style.*?</style>", " ", t, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"(&nbsp;|\s)+", " ", t)

    def g(p):
        m = re.search(p, t)
        return m.group(1) if m else None

    def iso(s):
        try:
            return dt.datetime.strptime(s, "%B %d, %Y").date().isoformat()
        except Exception:
            return None
    mk = iso(g(r"cut-off at the last auction # as on ([A-Z][a-z]+ \d{1,2}, \d{4})"))
    call_asof = iso(g(r"Call Rates : [0-9.]+% - [0-9.]+% \* \* as on ([A-Z][a-z]+ \d{1,2}, \d{4})"))
    out = {}
    src, url = "RBI website homepage", "https://www.rbi.org.in/"

    def put(id, label, grp, pat, unit, obs, fmt="%.2f%%"):
        s = g(pat)
        if s is None:
            ERRORS[id] = "pattern not found on RBI homepage"
            return
        v = float(s)
        out[id] = rec(id, label, grp, v, unit, fmt % v, obs, src, url, "primary")
    put("repo_live", "Policy repo rate (RBI homepage)", "policy", r"Policy Repo Rate : ([0-9.]+)%", "%", TODAY)
    put("sdf_live", "SDF rate (RBI homepage)", "policy", r"Standing Deposit Facility Rate : ([0-9.]+)%", "%", TODAY)
    put("tb91", "91-day T-bill cut-off", "liquidity", r"91 day T-bills : ([0-9.]+)%", "%", mk)
    put("tb182", "182-day T-bill cut-off", "liquidity", r"182 day T-bills : ([0-9.]+)%", "%", mk)
    put("tb364", "364-day T-bill cut-off", "liquidity", r"364 day T-bills : ([0-9.]+)%", "%", mk)
    put("gsec_2036", "G-sec yield, 6.94% GS 2036 (approx. 10-year area)", "liquidity", r"6\.94% GS 2036 : ([0-9.]+)%", "%", mk)
    cr = g(r"Call Rates : ([0-9.]+% - [0-9.]+%)")
    if cr:
        out["call_range"] = rec("call_range", "Call money rate range", "liquidity", None, "%", cr, call_asof, src, url, "primary")
    else:
        ERRORS["call_range"] = "pattern not found on RBI homepage"
    return out


def f_oecd_cpi():
    u = ("https://sdmx.oecd.org/public/rest/data/OECD.SDD.TPS,DSD_PRICES@DF_PRICES_ALL,1.0/"
         "IND.M.N.CPI.PA._T.N.GY?startPeriod=2026-01&format=csv")
    rows = sorted([(r["TIME_PERIOD"], float(r["OBS_VALUE"])) for r in csv.DictReader(io.StringIO(get(u, timeout=150, tries=2))) if r.get("OBS_VALUE")])
    if len(rows) < 2:
        raise ValueError("OECD CPI returned <2 rows")
    (p0, v0), (p1, v1) = rows[-2], rows[-1]
    src, url = "OECD Prices, India CPI y/y (from MoSPI)", "https://data-explorer.oecd.org/"
    return {"cpi_oecd": rec("cpi_oecd", "India CPI inflation y/y (latest)", "inflation", v1, "%", "%.2f%%" % v1, p1, src, url, "primary-derived"),
            "cpi_oecd_prev": rec("cpi_oecd_prev", "India CPI inflation y/y (previous month)", "inflation", v0, "%", "%.2f%%" % v0, p0, src, url, "primary-derived")}


MC_MAP = {
    "wpi_polyester": ("polyester", "WPI polyester yarn, y/y", False),
    "wpi_polymers": ("polymers", "WPI polymers (polypropylene), y/y", False),
    "wpi_cotton": ("cotton", "WPI raw cotton, y/y", False),
    "wpi_steel": ("steel", "WPI HR coil, y/y", False),
    "wpi_coal": ("coal", "WPI coal, y/y", False),
    "freight_ppi": ("freight", "US deep-sea freight PPI, y/y", False),
    "nonferrous": ("nonferrous", "Base metals index (₹), y/y", False),
    "lng_asia": ("natgas", "LNG (Asia) cost in ₹, y/y", False),
    "iip": ("iip", "Index of Industrial Production growth, y/y", True),
}


def f_macrocore():
    try:
        subprocess.run(["git", "-C", MACRO_CORE, "fetch", "-q", "origin"], timeout=90, check=False, capture_output=True)
    except Exception:
        pass
    sha = subprocess.run(["git", "-C", MACRO_CORE, "rev-parse", "--short", "origin/main"], capture_output=True, text=True, timeout=30).stdout.strip()
    raw = subprocess.run(["git", "-C", MACRO_CORE, "show", "origin/main:data/credit.json"], capture_output=True, text=True, timeout=60)
    if raw.returncode != 0:
        raise RuntimeError("git show failed: " + raw.stderr[:100])
    vs = {v["id"]: v for v in json.loads(raw.stdout)["variables"]}
    out = {}
    for rid, (mid, label, level) in MC_MAP.items():
        v = vs.get(mid)
        if not v or v.get("as_of") is None:
            ERRORS[rid] = "variable %s missing/unknown in Macro Core" % mid
            continue
        val = v["level"] if level else v["chg12"]
        if val is None:
            ERRORS[rid] = "no value for " + mid
            continue
        disp = ("%.1f%%" % val) if level else ("%+.1f%%" % val)
        out[rid] = rec(rid, label, "cost" if not level else "growth", float(val), "%", disp.replace("-", "−"), v["as_of"],
                       "%s — via Macro Core dataset (origin/main %s)" % (v["source"], sha), v["url"], "primary-derived", note=v.get("note"))
    return out


AUTO_SPECS = {
    "brent_eia": ("Brent spot (EIA via FRED), latest", "crude"), "brent_oct_avg": ("Brent monthly average, Oct 2026", "crude"),
    "brent_nov_avg": ("Brent monthly average, Nov 2026", "crude"), "us10y": ("US 10-year Treasury yield", "external"),
    "vix": ("CBOE VIX", "external"), "usd_broad": ("Broad US dollar index", "external"), "usdinr": ("USD/INR", "external"),
    "repo_live": ("Policy repo rate (RBI homepage)", "policy"), "sdf_live": ("SDF rate (RBI homepage)", "policy"),
    "tb91": ("91-day T-bill cut-off", "liquidity"), "tb182": ("182-day T-bill cut-off", "liquidity"), "tb364": ("364-day T-bill cut-off", "liquidity"),
    "gsec_2036": ("G-sec yield, 6.94% GS 2036", "liquidity"), "call_range": ("Call money rate range", "liquidity"),
    "cpi_oecd": ("India CPI y/y (latest)", "inflation"), "cpi_oecd_prev": ("India CPI y/y (previous month)", "inflation"),
}
for _k, (_m, _l, _lv) in MC_MAP.items():
    AUTO_SPECS[_k] = (_l, "cost")


def run_fetchers():
    got = {}
    for name, fn in (("fred", f_fred), ("fx", f_fx), ("rbi_home", f_rbi_home), ("oecd_cpi", f_oecd_cpi), ("macrocore", f_macrocore)):
        try:
            got.update(fn())
            print("fetch ok   : %s" % name, flush=True)
        except Exception as e:
            ERRORS[name] = "%s: %s" % (type(e).__name__, str(e)[:140])
            print("fetch FAIL : %s -> %s" % (name, ERRORS[name]), flush=True)
    return got


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def build_records(prev, got, sources):
    recs = {}
    for id, (label, grp) in AUTO_SPECS.items():
        p = prev.get(id)
        if id in got:
            r = got[id]
            r["status"], r["stale_since"], r["error"] = "live", None, None
            r["fetched_at"] = NOW_ISO
        elif p and p.get("status") != "unknown":
            r = dict(p)
            r["status"] = "stale"
            r["stale_since"] = p.get("stale_since") or TODAY
            r["error"] = ERRORS.get(id) or "fetch failed; previous value kept"
        else:
            r = {"id": id, "label": label, "group": grp, "kind": "auto", "value": None, "unit": "", "display": "Unknown", "obs": None,
                 "obs_label": None, "source": "Not yet fetched", "url": "", "source_type": "unknown", "note": "No successful fetch yet.",
                 "status": "unknown", "stale_since": None, "error": ERRORS.get(id), "fetched_at": None}
        recs[id] = r
    man = json.loads((OPS / "manual.json").read_text(encoding="utf-8"))
    for m in man["indicators"]:
        s = sources[m["src"]]
        status = "manual"
        note = m.get("note")
        nxt = m.get("next")
        if nxt and TODAY > nxt:
            status = "review_due"
            note = ((note + " ") if note else "") + "Next release was expected %s — verify and update ops/manual.json." % fmt_date(nxt)
        recs[m["id"]] = {"id": m["id"], "label": m["label"], "group": m["group"], "kind": "manual", "value": m["value"], "unit": m["unit"],
                         "display": m["display"], "obs": m["obs"], "obs_label": m.get("obs_label"), "source": s["name"], "url": s["url"],
                         "source_type": s["type"], "note": note, "status": status, "stale_since": None, "error": None,
                         "fetched_at": man["verified"], "published": s["published"], "src": m["src"], "next": nxt}
    return recs


def obs_text(r):
    return r.get("obs_label") or fmt_date(r.get("obs"))


PH = re.compile(r"\{\{([a-z0-9_]+)(@?)\}\}")


def fill(text, recs, where=""):
    def sub(m):
        r = recs.get(m.group(1))
        if not r:
            WARN.append("unresolved placeholder %s in %s" % (m.group(0), where))
            return "Unknown"
        if m.group(2):
            return obs_text(r)
        return r["display"]
    return PH.sub(sub, text)


def conflicts(recs):
    out = []
    e, p = recs["brent_eia"], recs["brent_press"]
    if e["value"] is None:
        st, note = "Unresolved", "No EIA value available to compare."
    elif e["obs"] < p["obs"]:
        st = "Unresolved"
        note = ("EIA/FRED latest observation is %s (%s); the press report is for %s. The series has not yet reached the press date, so the two cannot be compared. "
                "This is re-checked on every refresh." % (obs_text(e), e["display"], obs_text(p)))
    elif e["value"] >= p["value"]:
        st, note = "Still conflicting", "EIA now covers %s at %s, above the press figure (%s)." % (obs_text(e), e["display"], p["display"])
    else:
        st, note = "Consistent", "EIA now covers %s at %s, consistent with the press report (%s)." % (obs_text(e), e["display"], p["display"])
    out.append({"id": "C1", "title": "Brent crude: EIA series vs press report", "status": st, "note": note,
                "items": ["EIA Brent spot (FRED): %s on %s [%s]" % (e["display"], obs_text(e), e["status"]),
                          "BusinessToday/BBC (secondary): Brent %s on %s" % (p["display"], obs_text(p)),
                          "RBI (primary): Nov average front-month Brent about 12% below Oct and about 6% below Sep"]})
    a, b = recs["repo_live"], recs["repo_mpc"]
    if a["value"] is not None:
        same = abs(a["value"] - b["value"]) < 1e-9
        out.append({"id": "C2", "title": "Policy repo rate: RBI homepage vs MPC resolution", "status": "Consistent" if same else "CONFLICT",
                    "note": "Homepage %s vs MPC resolution %s." % (a["display"], b["display"]) + ("" if same else " Check for a policy change (update ops/manual.json) or a stale homepage."), "items": []})
    c = recs["cpi_oecd"]
    if c["value"] is not None:
        if c["obs"] == "2026-10":
            ok = abs(c["value"] - 6.09) < 0.011
            out.append({"id": "C3", "title": "CPI Oct 2026: OECD (from MoSPI) vs secondary copy of the MoSPI release", "status": "Consistent" if ok else "CONFLICT",
                        "note": "OECD %s vs secondary copy 6.09%%." % c["display"], "items": []})
        else:
            out.append({"id": "C3", "title": "CPI: new month available", "status": "New data",
                        "note": "OECD now reports %s for %s; the October detail items (food, core) are from the earlier release and need a manual update." % (c["display"], obs_text(c)), "items": []})
    out += [
        {"id": "C4", "title": "Credit growth: two vintages", "status": "Different dates, not a conflict",
         "note": "RBI: credit %s / deposits %s to %s. Financial Express (secondary, citing RBI data): %s / %s to %s. RBI changed to month-end reporting from Dec 2025, so compare like with like."
                 % (recs["credit_yoy"]["display"], recs["deposit_yoy"]["display"], obs_text(recs["credit_yoy"]), recs["credit_yoy_nov30"]["display"], recs["deposit_yoy_nov30"]["display"], obs_text(recs["credit_yoy_nov30"])), "items": []},
        {"id": "C5", "title": "Regime label vs observed activity", "status": "Unresolved",
         "note": "Box regime engine: %s. Observed: GDP %s, PMI %s, RBI FY27 growth projection %s. A stagflation label is hard to reconcile with growth at this level; treat it as a model output only." % (recs["regime_engine"]["display"], recs["gdp_q2"]["display"], recs["pmi_mfg"]["display"], recs["rbi_gdp_fy27"]["display"]), "items": []},
        {"id": "C6", "title": "PMI input-cost reading vs WPI", "status": "Not a conflict",
         "note": "PMI input-cost inflation (11-month low) is a month-on-month survey measure; WPI input prices are y/y and still high. They measure different things.", "items": []},
        {"id": "C7", "title": "IIP growth and base effect", "status": "Caution",
         "note": "IIP growth of %s for %s is flattered by a year-ago base of %s." % (recs["iip"]["display"], obs_text(recs["iip"]), recs["iip_base"]["display"]), "items": []},
    ]
    return out


def ev_state(r):
    if r["status"] == "stale":
        return "stale"
    if r["status"] == "review_due":
        return "review due"
    if r["status"] == "unknown":
        return "unknown"
    return "live" if r["kind"] == "auto" else "verified"


def render(recs, sources, content):
    signals = []
    for s in content["signals"]:
        ev_out, srcs, flags = [], [], []
        for e in s["evidence"]:
            r = recs.get(e.get("ind")) if e.get("ind") else None
            sr = sources.get(e["src"]) if e.get("src") else None
            item = {"text": fill(e["text"], recs, s["id"])}
            if sr:
                item.update({"source": sr["name"], "url": sr["url"], "date": fmt_date(sr["published"]) if sr["published"] else None, "tier": sr["type"]})
            elif r:
                item.update({"source": r["source"], "url": r["url"], "date": obs_text(r), "tier": r["source_type"]})
            else:
                item.update({"source": None, "url": None, "date": None, "tier": None})
            if r:
                item["state"] = ev_state(r)
                if r["status"] in ("stale", "review_due", "unknown"):
                    flags.append("%s: %s" % (r["label"], ev_state(r).upper()))
                if r["status"] == "stale":
                    item["text"] += " [STALE: last good value kept, observed %s]" % obs_text(r)
            else:
                item["state"] = "note"
            ev_out.append(item)
            key = item.get("source")
            if key and key not in [x["name"] for x in srcs]:
                srcs.append({"name": key, "url": item.get("url"), "date": item.get("date")})
        sig = {k: (fill(v, recs, s["id"]) if isinstance(v, str) else v) for k, v in s.items() if k != "evidence"}
        sig["evidence"] = ev_out
        sig["sources"] = srcs
        sig["flags"] = flags
        signals.append(sig)
    inds = []
    for r in recs.values():
        inds.append({"id": r["id"], "label": r["label"], "group": r["group"], "value": r["value"], "display": r["display"], "unit": r["unit"],
                     "obs": obs_text(r), "obs_iso": r["obs"], "source": r["source"], "url": r["url"], "source_type": r["source_type"],
                     "kind": r["kind"], "status": r["status"], "stale_since": r["stale_since"], "fetched_at": r["fetched_at"],
                     "note": r.get("note"), "error": r.get("error")})
    inds.sort(key=lambda x: (x["group"], x["id"]))
    industries = [{k: (fill(v, recs, "industry") if isinstance(v, str) else v) for k, v in i.items()} for i in content["industries"]]

    def fill_list(lst):
        return [{k: fill(v, recs, "list") for k, v in d.items()} for d in lst]

    def kpi(label, id, note):
        r = recs[id]
        return {"label": label, "value": r["display"], "note": fill(note, recs, "kpi"), "asOf": obs_text(r), "source": r["source"], "url": r["url"], "state": ev_state(r)}
    kpis = [
        kpi("Policy repo rate", "repo_mpc", "{{hike_bp}} at the Dec 2026 MPC"),
        kpi("CPI inflation (y/y)", "cpi_oecd", "Above the 6% tolerance band · RBI Q3 projection {{rbi_cpi_q3}}"),
        kpi("Real GDP growth", "gdp_q2", "Q2 FY27 first estimate · RBI FY27 projection {{rbi_gdp_fy27}}"),
        kpi("Manufacturing PMI", "pmi_mfg", "Private survey · prior month {{pmi_prev}}"),
        kpi("Credit–deposit growth gap", "cd_gap_bp", "Credit {{credit_yoy}} vs deposits {{deposit_yoy}} · year-ago gap {{cd_gap_prev_bp}}"),
        kpi("System GNPA ratio", "gnpa", "Sep 2026 · year-ago {{gnpa_prev}} · sector SMA Unknown"),
        kpi("Brent (EIA, latest)", "brent_eia", "CONFLICT UNRESOLVED vs press report of {{brent_press}} on 11 Dec"),
        kpi("USD/INR", "usdinr", "ECB reference rate"),
    ]
    forecasts = []
    with open(OPS / "forecast_register.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            m = re.findall(r"\d+", r["horizon"])
            months = int(m[-1]) if m else 0
            d0 = dt.date.fromisoformat(r["prediction_date"])
            y, mo = divmod(d0.month - 1 + months, 12)
            end = dt.date(d0.year + y, mo + 1, min(d0.day, 28)).isoformat()
            status = "Scored" if r["actual_outcome"] else ("Window ended — due for scoring" if TODAY >= end else "Open")
            forecasts.append({"id": r["id"], "date": fmt_date(r["prediction_date"]), "hypothesis": r["hypothesis"], "stage": r["stage_at_prediction"],
                              "indicators": r["indicators"], "transition": r["expected_transition"], "horizon": r["horizon"], "window_end": fmt_date(end),
                              "expected": r["expected_outcome"], "actual": r["actual_outcome"] or "Not yet scored", "status": status,
                              "note": "No probability or confidence score is assigned: nothing back-tested supports one."})
    cal = []
    for c in content["calendar"]:
        cal.append({**c, "dateLabel": fmt_date(c["date"]), "status": "Due / check now" if TODAY >= c["date"] else "Upcoming"})
    counts = {}
    for r in recs.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    srcl = [{"id": s["id"], "name": s["name"], "use": s["use"], "url": s["url"], "published": fmt_date(s["published"]) if s["published"] else "Continuous", "type": s["type"]} for s in sources.values()]
    return {
        "meta": {"generatedAt": NOW_ISO, "indicatorCounts": counts, "count": len(recs),
                 "note": "Generated by ops/generate.py from public sources and hand-verified releases. No LLM produces any number. data.js changes only when a value, date or status changes."},
        "snapshotDate": fmt_date(TODAY),
        "kpis": kpis, "signals": signals, "indicators": inds, "conflicts": conflicts(recs), "forecasts": forecasts, "calendar": cal,
        "industries": industries, "transmission": fill_list(content["transmission"]), "questions": content["questions"],
        "invalidation": content["invalidation"], "industryMonitors": content["industryMonitors"],
        "bankingThemes": fill_list(content["bankingThemes"]), "unknowns": content["unknowns"], "sources": srcl}


def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if k not in ("generatedAt", "fetched_at", "snapshotDate")}
    if isinstance(o, list):
        return [strip(x) for x in o]
    return o


def main():
    sources = load_sources()
    content = json.loads((OPS / "content.json").read_text(encoding="utf-8"))
    prev_state = load_json(STATE, {})
    prev_meta = load_json(META, {})
    got = run_fetchers()
    recs = build_records(prev_state, got, sources)
    data = render(recs, sources, content)
    digest = hashlib.sha256(json.dumps(strip(data), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    lines = []
    for id, r in recs.items():
        p = prev_state.get(id)
        if p is None:
            continue
        if (p.get("display"), p.get("obs"), p.get("status")) != (r["display"], r["obs"], r["status"]):
            bits = []
            if p.get("display") != r["display"]:
                bits.append("%s → %s" % (p.get("display"), r["display"]))
            if p.get("obs") != r["obs"]:
                bits.append("obs %s → %s" % (fmt_date(p.get("obs")), fmt_date(r["obs"])))
            if p.get("status") != r["status"]:
                bits.append("status %s → %s" % (p.get("status"), r["status"]))
            lines.append("  %s: %s" % (r["label"], "; ".join(bits)))
    new_ids = [i for i in recs if i not in prev_state]
    changed = digest != prev_meta.get("digest")
    print("=== NORTHSTAR REFRESH %s ===" % NOW_ISO)
    if not prev_state:
        print("INITIAL BUILD: %d indicators" % len(recs))
    elif lines or new_ids:
        print("CHANGES (%d):" % (len(lines) + len(new_ids)))
        print("\n".join(lines))
        for i in new_ids:
            print("  NEW %s: %s" % (i, recs[i]["display"]))
    for id, r in recs.items():
        if r["status"] == "stale":
            print("STALE: %s kept at %s (observed %s) — %s" % (r["label"], r["display"], obs_text(r), r["error"]))
        if r["status"] == "review_due":
            print("REVIEW DUE: %s (expected release %s passed)" % (r["label"], fmt_date(r.get("next"))))
    for c in data["conflicts"]:
        if c["status"] in ("Unresolved", "CONFLICT", "Still conflicting"):
            print("CONFLICT %s [%s]: %s" % (c["id"], c["status"], c["title"]))
    for w in WARN:
        print("WARN:", w)
    if ERRORS:
        print("FETCH ERRORS:", json.dumps(ERRORS))
    if DRY:
        print("RESULT: DRY RUN (%s)" % ("would change" if changed else "no change"))
        return 0
    if changed or not OUT.exists():
        OUT.write_text("// GENERATED by ops/generate.py. Do not edit by hand.\n// Inputs: ops/manual.json (hand-verified releases), ops/content.json (narrative templates), live fetches.\nwindow.INTEL_DATA = "
                       + json.dumps(data, indent=1, ensure_ascii=False) + ";\n", encoding="utf-8")
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps(recs, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        META.write_text(json.dumps({"digest": digest, "updated": NOW_ISO}, indent=1) + "\n", encoding="utf-8")
        print("RESULT: CHANGED (data.js rewritten)")
    else:
        print("RESULT: NO CHANGE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
