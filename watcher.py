#!/usr/bin/env python3
"""Rental watcher: a self-hosted, free alternative to Stekkies.

Flow per run:  fetch source -> find NEW listings -> apply your filters -> push notification.
Stdlib only, so it runs anywhere (laptop cron, Raspberry Pi, GitHub Actions).

Usage:
  python3 watcher.py --baseline        # first run: remember what exists, notify nothing
  python3 watcher.py                   # normal run (use from cron / Actions)
  python3 watcher.py --dry-run         # print matches instead of sending notifications
  python3 watcher.py --selftest 40     # run the filters on ~40 currently listed Rotterdam
                                       # listings, to tune config.json without waiting
"""
import argparse, gzip, json, re, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).parent
CONFIG = HERE / "config.json"
STATE = HERE / "state.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def http_get(url, timeout=30, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 - network errors are expected, retry then give up
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET {url} failed: {last}")


# ---------------------------------------------------------------- source: Rentola
# Rentola/Huurportaal is an aggregator of broker + landlord listings. Its sitemap lists every
# listing URL, so "new listing" == "URL we haven't seen". Detail pages carry schema.org JSON-LD.
SITEMAP = "https://rentola.nl/server-sitemap-listings/0.xml"


def rentola_urls():
    xml = http_get(SITEMAP, timeout=60)
    root = ET.fromstring(xml)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    return [e.text.strip() for e in root.findall("s:url/s:loc", ns)]


def parse_listing(url):
    html = http_get(url)
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try:
            d = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if d.get("@type") != "RealEstateListing":
            continue
        o = d.get("offers") or {}
        it = o.get("itemOffered") or {}
        addr = it.get("address") or {}
        log_structure_once(d)
        return {
            "broker": guess_broker(url, d.get("description", "")),
            "url": url,
            "title": d.get("name", ""),
            "description": d.get("description", ""),
            "price": o.get("price"),
            "street": addr.get("streetAddress", ""),
            "city": addr.get("addressLocality", ""),
            "size": (it.get("floorSize") or {}).get("value"),
            "bedrooms": (it.get("numberOfBedrooms") or {}).get("value"),
            "listed": o.get("validFrom", ""),
        }
    return None


# ---------------------------------------------------------------- broker (best effort)
# Rentola charges tenants to contact landlords, so the alert names the broker: search the address
# on the broker's own site / Pararius / Funda and contact them there for free.
_BROKER_WORDS = re.compile(
    r"(b-v|bv|vastgoed|makelaar|makelaars|makelaardij|beheer|rent|verhuur|wonen|residential|"
    r"properties|real-estate|housing|management|vastgoedbeheer)", re.I)
_KNOWN_PREFIX = ("mvgm", "liv-residential", "vesteda", "woonstad", "rotsius")
_DESC_BROKER = re.compile(
    r"((?:[A-Z][\w&'\-\.]*\s){1,4}(?:B\.V\.|BV|Vastgoed|Makelaars|Makelaardij|Verhuurmakelaars?|"
    r"Vastgoedbeheer|Beheer|Real Estate|Residential))")


def guess_broker(url, description):
    """Return a broker/landlord name guessed from the URL slug or description, else None."""
    slug = url.rstrip("/").rsplit("/", 1)[-1].lower()
    for p in _KNOWN_PREFIX:
        if slug.startswith(p + "-"):
            return p.replace("-", " ").upper() if p == "mvgm" else p.replace("-", " ").title()
    m = re.search(r"-rotterdam-(.+?)-[pb][0-9a-f]{5,7}$", slug)
    if m:
        cand = m.group(1)
        if _BROKER_WORDS.search(cand) and not re.search(r"\d", cand):
            return " ".join(t.upper() if len(t) <= 2 else t.title() for t in cand.split("-")).replace(
                "B V", "B.V.").replace("D S", "D&S")
    m = _DESC_BROKER.search(description or "")
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()
    return None


_logged_keys = False


def log_structure_once(d):
    """Passive diagnostic: log which data fields a listing page offers (no extra requests)."""
    global _logged_keys
    if _logged_keys:
        return
    _logged_keys = True
    off = d.get("offers") or {}
    extra = {k: str(v)[:60] for k, v in {**d, **off}.items()
             if re.search(r"(?i)landlord|agent|agency|owner|seller|provider|organization|publisher|offeredby", k)}
    print(f"[structure] listing keys={sorted(d)} offer keys={sorted(off)} broker-like={extra}", file=sys.stderr)


# ---------------------------------------------------------------- filtering
def match(l, cfg):
    """Return (ok, reason). Strict on purpose: aggregator data contains rooms, short-lets, etc."""
    f = cfg["filters"]
    if l["price"] is None or not (f["min_price"] <= l["price"] <= f["max_price"]):
        return False, f"price {l['price']}"
    cities = [c.lower() for c in f["cities"]]
    city = (l["city"] or "").strip().lower()
    if city:
        city_ok = city in cities
    else:  # no locality given: accept only "..., <City>" in the address, not e.g. "Rotterdamseweg"
        city_ok = any(re.search(r"(^|,|\b\d{4}\s?[a-z]{2})\s*" + re.escape(c) + r"\b", (l["street"] or "").lower()) for c in cities)
    if not city_ok:
        return False, f"city {l['city']}"
    b = l["bedrooms"]
    # Many listings omit the bedroom count. Don't lose a real candidate over missing data:
    # pass it through (size/keyword filters still apply) and flag it in the notification.
    if b is not None and not (f["min_bedrooms"] <= b <= f["max_bedrooms"]):
        return False, f"bedrooms {b}"
    if l["size"] is None or l["size"] < f["min_size_m2"]:
        return False, f"size {l['size']}"
    text = f"{l['title']} {l['description']}".lower()
    for w in f["exclude_words"]:
        if w.lower() in text:
            return False, f"excluded word '{w}'"
    # Phrases that really mean "students only" / "shared home" - plain words like "student" also
    # appear in harmless text ("also open to students", "ideal for students and young professionals").
    for pat in f.get("exclude_patterns", []):
        m = re.search(pat, text)
        if m:
            return False, f"excluded phrase '{m.group(0)[:30]}'"
    inc = cfg.get("household_gross_monthly_income")
    if inc and inc < l["price"] * f["income_multiple"]:
        return False, f"income {inc} < {f['income_multiple']}x rent"
    return True, "ok"


# ---------------------------------------------------------------- dedupe helpers
def canon(url):
    """The sitemap lists many listings twice (/listings/x and /en/listings/x)."""
    return url.replace("/en/listings/", "/listings/")


def dedupe_key(l):
    """Same flat posted by several brokers = same street+price. No street number -> use the URL."""
    street = (l["street"] or "").split(",")[0].strip().lower()
    if not re.search(r"\d", street):
        return canon(l["url"])
    return f"{street}|{int(l['price'])}"


# ---------------------------------------------------------------- notify
def fill_template(cfg, l):
    return cfg["reaction_template"].format(
        address=l["street"].split(",")[0] or l["title"], price=int(l["price"]), **cfg["applicants"])


def notify(cfg, l):
    n = cfg["notify"]
    if n["ntfy_topic"].startswith("CHANGE-ME"):
        raise SystemExit("ntfy_topic is still the placeholder: set the NTFY_TOPIC secret / config value")
    need = int(l["price"] * cfg["filters"]["income_multiple"])
    bdr = f"{l['bedrooms']} bdr" if l["bedrooms"] is not None else "bedrooms unknown - check!"
    broker = l.get("broker")
    contact = (f"Broker (guessed from listing): {broker}\n"
               f"Tip: search this address on {broker}'s own site, Pararius or Funda and contact them "
               f"directly - Rentola reportedly charges to contact landlords.\n") if broker else (
              "Broker: not stated. Search this address on Pararius/Funda to contact the landlord "
              "directly - Rentola reportedly charges to contact landlords.\n")
    body = (f"EUR {int(l['price'])}/m | {l['size']} m2 | {bdr}\n"
            f"{l['street']}\n"
            f"{contact}"
            f"Needs ~EUR {need}/m combined gross income ({cfg['filters']['income_multiple']}x rule)\n\n"
            f"Draft reaction:\n{fill_template(cfg, l)}")
    headers = {
        "Title": f"New: {l['street'].split(',')[0]} EUR {int(l['price'])}".encode("ascii", "ignore").decode(),
        "Click": l["url"],
        "Priority": "high",
        "Tags": "house",
    }
    if n.get("email"):
        headers["Email"] = n["email"]
    req = urllib.request.Request(f"https://ntfy.sh/{n['ntfy_topic']}", data=body.encode("utf-8"),
                                 headers=headers, method="POST")
    urllib.request.urlopen(req, timeout=20).read()


# ---------------------------------------------------------------- main
def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {"seen": [], "alerted": []}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", type=int, default=0)
    ap.add_argument("--test-notify", action="store_true",
                    help="send one fake alert (uses your real topic + draft text), touch nothing else")
    a = ap.parse_args()
    cfg = json.loads(CONFIG.read_text())

    if a.test_notify:
        notify(cfg, {"url": "https://rentola.nl/", "title": "TEST", "description": "", "price": 950,
                     "street": "TEST - not a real listing, Teststraat 1, Rotterdam", "city": "Rotterdam",
                     "size": 55, "bedrooms": 1, "listed": "", "broker": "Test Broker B.V."})
        print("test notification sent", file=sys.stderr)
        return

    urls = rentola_urls()
    print(f"[sitemap] {len(urls)} listings nationwide", file=sys.stderr)

    if a.selftest:  # tune filters on what is online right now
        cand = [u for u in urls if "rotterdam" in u.lower()][: a.selftest]
        hits = 0
        for u in cand:
            l = parse_listing(u)
            if not l:
                continue
            ok, why = match(l, cfg)
            hits += ok
            print(("MATCH " if ok else "skip  ") + f"{why:28} {int(l['price'] or 0):>5} {l['size']}m2 "
                  f"{l['bedrooms']}bdr  {l['street'][:40]}  {l['url']}")
            time.sleep(0.5)
        print(f"{hits}/{len(cand)} matched", file=sys.stderr)
        return

    state = load_state()
    seen = set(state["seen"])
    if a.baseline or not seen:
        STATE.write_text(json.dumps({"seen": sorted(urls), "alerted": []}))
        print(f"baseline saved ({len(urls)} listings), no notifications sent", file=sys.stderr)
        return

    new = [u for u in urls if u not in seen]
    # Check Rotterdam-looking URLs first; anything beyond the per-run cap stays UNSEEN and is
    # picked up next run (never silently skipped).
    new.sort(key=lambda u: "rotterdam" not in u.lower())
    cap = cfg.get("max_new_per_run", 300)
    print(f"{len(new)} new listings (processing up to {cap})", file=sys.stderr)
    alerted = set(state.get("alerted", []))
    done = set()
    sent = unparsed = processed = 0
    for u in new:
        if processed >= cap:
            break  # the rest stays UNSEEN and is picked up next run
        c = canon(u)
        if c in done:  # same listing under its /en/ twin, already handled this run
            seen.add(u)
            continue
        try:
            l = parse_listing(u)
        except Exception as e:  # noqa: BLE001
            print(f"skip {u}: {e}", file=sys.stderr)
            continue  # not marked seen -> retried next run
        processed += 1
        seen.add(u)
        done.add(c)
        if not l:
            unparsed += 1
            continue
        ok, why = match(l, cfg)
        if ok:
            key = dedupe_key(l)
            if key not in alerted:
                alerted.add(key)
                sent += 1
                print(f"ALERT {l['url']} | EUR {int(l['price'])} | {l['street']} | "
                      f"broker: {l.get('broker') or 'not stated'}", file=sys.stderr)
                if not a.dry_run:
                    notify(cfg, l)
        time.sleep(0.5)  # be polite
    if not a.dry_run:
        STATE.write_text(json.dumps({"seen": sorted(seen & set(urls)), "alerted": sorted(alerted)}))
    print(f"{sent} matches, {processed} processed, {unparsed} pages without listing data", file=sys.stderr)


if __name__ == "__main__":
    main()
