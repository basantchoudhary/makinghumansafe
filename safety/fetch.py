"""Fetchers, one per source. Each saves raw results under data/ with the date fetched.

Run: <venv>/bin/python -m safety.fetch goa
Sources used here (licences checked 13 Nov 2026, see the design page):
- Wikivoyage (CC BY-SA 4.0): known dangers and scams, quoted with credit, share-alike.
- NDMA SACHET RSS: official disaster and weather alerts for India.
- Overture Maps places (CDLA-Permissive-2.0): spot locations, hospitals, police stations.
- GDELT DOC API (free, commercial use allowed): recent news article links. Rate-limited, so slow.
"""
import datetime, html, json, pathlib, re, sys, time, tomllib, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
UA = {"User-Agent": "SafetyIntelligence/0.1 (open-data research prototype)"}
OVERTURE = "s3://overturemaps-us-west-2/release/2026-10-21.0/theme=places/type=place/*"


def get(url, timeout=60):
    """GET with polite retries: on 429 (rate limited) or 502/503/504 (server busy) wait 15s, 30s, 60s, then give up."""
    for wait in (15, 30, 60, None):
        try:
            req = urllib.request.Request(url, headers=UA)
            out = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
            if "wikivoyage.org" in url:
                time.sleep(2)  # Wikimedia asks bots to go slowly
            return out
        except urllib.error.HTTPError as ex:
            if ex.code not in (429, 502, 503, 504) or wait is None:
                raise
            time.sleep(wait)


def save(place, name, payload):
    d = DATA / place
    d.mkdir(parents=True, exist_ok=True)
    out = {"fetched": datetime.datetime.now().isoformat(timespec="minutes"), "data": payload}
    (d / f"{name}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    return payload


# ---------- Wikivoyage ----------

def clean_html(s):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", s, flags=re.S)
    s = re.sub(r'<sup class="reference.*?</sup>', "", s, flags=re.S)
    s = re.sub(r'<span class="mw-editsection.*?</span></span>', "", s, flags=re.S)
    paras = re.findall(r"<(p|li)[^>]*>(.*?)</\1>", s, flags=re.S)
    out = []
    for _, p in paras:
        t = html.unescape(re.sub(r"<[^>]+>", "", p)).strip()
        t = re.sub(r"\s+", " ", t)
        if len(t) > 25:
            out.append(t)
    return out


def wikivoyage(place, cfg):
    page = cfg["wikivoyage_page"]
    meta = json.loads(get("https://en.wikivoyage.org/w/api.php?" + urllib.parse.urlencode(
        {"action": "parse", "page": page, "prop": "sections|revid", "format": "json"})))["parse"]
    want = {s.lower() for s in cfg["wikivoyage_sections"]}
    sections = {}
    for s in meta["sections"]:
        name = html.unescape(s["line"])
        if name.lower() in want and name not in sections:
            body = json.loads(get("https://en.wikivoyage.org/w/api.php?" + urllib.parse.urlencode(
                {"action": "parse", "page": page, "section": s["index"], "prop": "text", "format": "json"})))
            sections[name] = clean_html(body["parse"]["text"]["*"])
    return save(place, "wikivoyage", {"page": page, "revid": meta.get("revid"),
                                       "url": f"https://en.wikivoyage.org/wiki/{page}", "sections": sections})


# ---------- NDMA SACHET alerts ----------

def sachet_items():
    """All current NDMA SACHET alerts as {title, link, date}. The feed is RSS when it works and a plain HTML list
    (as since Dec 2026) otherwise; both are read, and an empty or unreadable feed raises so the failure is visible."""
    raw = get("https://sachet.ndma.gov.in/cap_public_website/rss/rss_india.xml")
    items = []
    if raw.lstrip().startswith("<?xml") or "<rss" in raw[:500]:
        for it in ET.fromstring(raw.lstrip()).iter("item"):
            items.append({"title": (it.findtext("title") or "").strip(), "description": (it.findtext("description") or "").strip(),
                          "link": it.findtext("link"), "date": it.findtext("pubDate")})
    else:   # HTML: <dd><a href=CAP file>headline</a></dd><dt><span class="comments">date</span></dt>
        for m in re.finditer(r'<dd>\s*<a href="([^"]+)">(.*?)</a>\s*</dd>\s*<dt>.*?<span class="comments">(.*?)</span>', raw, re.S):
            items.append({"title": html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip(), "description": "", "link": m.group(1), "date": m.group(3).strip()})
    if not items:
        raise RuntimeError("SACHET feed returned no alerts (format changed?)")
    return items


def sachet(place, cfg):
    items = []
    for it in sachet_items():
        text = f"{it['title']} {it['description']}".lower()
        if any(k in text for k in cfg["alert_keywords"]):
            items.append({"title": it["title"], "description": html.unescape(re.sub(r"<[^>]+>", "", it["description"]))[:400],
                          "link": it["link"], "date": it["date"]})
    return save(place, "alerts", items[:20])


# ---------- Overture: spots and help nearby ----------

# Overture has spam and mis-tagged listings (a Delhi "hospital" with a Pakistani phone, a gurdwara tagged as a
# hospital). A wrong "nearest hospital" is worse than none, so every listing must pass these plain rules.
DIAL = {"IN": "+91", "GB": "+44", "AU": "+61", "US": "+1"}
NAME_MUST = {"hospital": ("hospital", "medical", "medicare", "health", "aiims", "nursing", "emergency", "trauma",
                          "phc", "chc", "dispensary", "institute of medical", "medical college", "primary health"),
             "police": ("police", "thana", "chowki", "outpost", "station"),
             "pharmacy": ("pharma", "chemist", "medical", "drug", "medicine", "apollo", "medplus", "jan aushadhi", "dawa")}
NAME_NOT = ("gurdwara", "temple", "mandir", "masjid", "mosque", "church", "school", "hotel", "restaurant", "shop",
            "veterinary", "pet ", "dental", "dentist", "homoeo", "homeo", "ayur", "skin", "hair", "eye ", "physio", "lab ")
NAME_NOT_BY_LABEL = {"hospital": ("pharmacy", "chemist", "pharma ", "medical store", "medicals")}


def plausible(label, name, phone, country="IN"):
    n = (name or "").lower()
    if not n or any(ord(ch) > 0x2FF and not 0x900 <= ord(ch) <= 0xDFF for ch in n):  # Latin or Indian scripts only
        return False
    # Spam check: a foreign dialling code means a fake listing. Local formats (0 + area code, or 10 digits) are fine.
    ph = re.sub(r"[\s\-()]", "", phone or "").split(";")[0]
    if ph and DIAL.get(country) and not (ph.startswith(DIAL[country]) or (ph.startswith("0") and not ph.startswith("00"))
                                          or (ph.isdigit() and len(ph) == 10)):
        return False
    if any(w in n for w in NAME_NOT + NAME_NOT_BY_LABEL.get(label, ())):
        return False
    return any(w in n for w in NAME_MUST[label])

def help_nearby(place, cfg):
    import duckdb
    con = duckdb.connect()
    con.sql("LOAD httpfs; LOAD spatial; SET s3_region='us-west-2'; SET memory_limit='2GB'; SET threads=4;"
            "SET enable_progress_bar=false; SET geometry_always_xy=true")
    w, s, e, n = cfg["bbox"]
    # Help (hospitals, police, pharmacies) is searched in a wider box than the place itself: the nearest hospital
    # for a remote beach is often in the next town. 0.25 degrees is about 27 km.
    pad = cfg.get("help_pad_deg", 0.25)
    # spot_alias maps the label we show to the exact Overture name, picked by a human from the candidates list.
    lookup = {sp: cfg.get("spot_alias", {}).get(sp, sp) for sp in cfg["spots"]}
    con.execute(f"""CREATE TABLE p AS SELECT names.primary AS name, basic_category AS cat, taxonomy.primary AS tax,
                    confidence AS conf, ST_X(geometry) AS x, ST_Y(geometry) AS y,
                    phones[1] AS phone, websites[1] AS web
                    FROM read_parquet('{OVERTURE}')
                    WHERE bbox.xmin BETWEEN {w - pad} AND {e + pad} AND bbox.ymin BETWEEN {s - pad} AND {n + pad}
                      AND ((basic_category IN ('hospital','emergency_or_urgent_care_facility','police_station','pharmacy_and_drug_store','fire_station'))
                           OR (bbox.xmin BETWEEN {w} AND {e} AND bbox.ymin BETWEEN {s} AND {n}
                               AND regexp_matches(lower(names.primary), '{"|".join(re.escape(x.lower()).replace("'", "''") for x in lookup.values())}')))""")
    # Second source: OpenStreetMap (Overpass API, ODbL). Overture misses many small-town hospitals and police
    # stations (Gokarna's government hospital was missing). OSM rows join the same table, tagged by source.
    con.execute("ALTER TABLE p ADD COLUMN src VARCHAR DEFAULT 'Overture'")
    q = (f'[out:json][timeout:60];(nwr["amenity"~"^(hospital|police|pharmacy)$"]({s - pad},{w - pad},{n + pad},{e + pad}););out center tags;')
    try:
        osm = json.loads(get("https://overpass-api.de/api/interpreter?" + urllib.parse.urlencode({"data": q}), timeout=90))
        cat = {"hospital": "hospital", "police": "police_station", "pharmacy": "pharmacy_and_drug_store"}
        for el in osm.get("elements", []):
            tg = el.get("tags", {}); nm = tg.get("name:en") or tg.get("name")
            if not nm and tg.get("amenity") == "police":
                nm = "Police station (name not on map)"  # knowing one is 2 km away beats a named one 15 km away
            lat = el.get("lat") or el.get("center", {}).get("lat"); lon = el.get("lon") or el.get("center", {}).get("lon")
            if nm and lat and lon:
                con.execute("INSERT INTO p (name, cat, conf, x, y, phone, src) VALUES (?, ?, 0.9, ?, ?, ?, ?)",
                            [nm, cat[tg["amenity"]], lon, lat, tg.get("phone") or tg.get("contact:phone"), f"OpenStreetMap {el['type']}/{el['id']}"])
    except Exception as ex:  # OSM is a bonus source; Overture alone still works
        print("  OSM help lookup failed:", ex)
    spots = {}
    for name in cfg["spots"]:
        # Skip placeholder points with rounded coordinates (e.g. 15.4, 73.8): they are vague geocodes, not the place.
        r = con.execute("""SELECT x, y FROM p WHERE lower(name) = lower(?)
                           AND NOT (round(x, 2) = x AND round(y, 2) = y)
                           ORDER BY conf DESC LIMIT 1""", [lookup[name]]).fetchone()
        if r:
            spots[name] = {"x": r[0], "y": r[1]}
    # Spots whose Overture point disagreed with Wikidata (safety.spotcheck) use the Wikidata point instead.
    fix_p = DATA / place / "spot_check.json"
    for name, c in (json.loads(fix_p.read_text()) if fix_p.exists() else {}).items():
        if c.get("verdict") == "far" and "lat" in c and name in lookup:
            spots[name] = {"x": c["lon"], "y": c["lat"], "located_by": f"Wikidata {c['wikidata']}"}
    # Spots missing from Overture can be located from OpenStreetMap or Wikidata (places.toml spot_coords,
    # each with its source id, e.g. "OSM relation/5934584"), never typed in by guess.
    for name, (lat, lon, src) in cfg.get("spot_coords", {}).items():
        if name in lookup and name not in spots:
            spots[name] = {"x": lon, "y": lat, "located_by": src}
    # For spots with no exact match, list close names so a human can fix places.toml (never auto-picked).
    candidates = {name: con.execute("""SELECT DISTINCT name FROM p WHERE contains(lower(name), lower(?)) AND name IS NOT NULL
                                       ORDER BY length(name) LIMIT 6""", [lookup[name]]).fetchall()
                  for name in cfg["spots"] if name not in spots}
    near = {}
    for name, pt in spots.items():
        near[name] = {}
        for label, cats, minc in (("hospital", ("hospital", "emergency_or_urgent_care_facility"), 0.6),
                                  ("police", ("police_station",), 0.5),
                                  ("pharmacy", ("pharmacy_and_drug_store",), 0.6)):
            rows = con.execute(f"""SELECT name, phone, round(ST_Distance_Spheroid(ST_Point(x, y), ST_Point(?, ?)) / 1000, 1) km, src
                                   FROM p WHERE cat IN ({",".join("'" + c + "'" for c in cats)}) AND conf >= {minc}
                                   AND name IS NOT NULL
                                   AND NOT regexp_matches(lower(name), 'homoeo|homeo|ayur|dental|dent |skin|hair|eye care|physio|veterinary|pet |clinic$|nature ?care|naturo|siddha|unani|yoga|wellness|spa$|cosmetic|ivf|fertility')
                                   ORDER BY km LIMIT 15""", [pt["x"], pt["y"]]).fetchall()
            seen = set()  # the same hospital can come from both sources; keep the nearer record once
            rows = [r for r in rows if not (r[0].lower()[:18] in seen or seen.add(r[0].lower()[:18]))]
            # Overture business listings are sometimes placed in the wrong town (a Telangana hospital near Pawna Lake).
            # An Overture listing counts as confirmed only if OSM has a same-type place within 1 km; unconfirmed
            # listings rank as if 25 km further away and are marked on the page.
            osm_pts = con.execute(f"""SELECT x, y FROM p WHERE src LIKE 'OpenStreetMap%' AND cat IN ({",".join("'" + c + "'" for c in cats)})""").fetchall()
            def confirmed(r):
                if r[3].startswith("OpenStreetMap"):
                    return True
                xy = con.execute("SELECT x, y FROM p WHERE name = ? LIMIT 1", [r[0]]).fetchone()
                return any(abs(ox - xy[0]) < 0.01 and abs(oy - xy[1]) < 0.01 for ox, oy in osm_pts) if xy else False
            rows = sorted(((*r, confirmed(r)) for r in rows), key=lambda r: r[2] + (0 if r[4] else 25))
            near[name][label] = [{"name": r[0], "phone": r[1], "km": r[2], "src": r[3], "confirmed": r[4]} for r in rows
                                 if plausible(label, r[0], r[1], cfg.get("country", "IN"))][:2]
    counts = dict(con.execute("SELECT cat, count(*) FROM p WHERE conf >= 0.5 GROUP BY 1").fetchall())
    return save(place, "help", {"spots": spots, "near": near, "counts": counts,
                                "missing_spots": [s for s in cfg["spots"] if s not in spots],
                                "candidates": {k: [r[0] for r in v] for k, v in candidates.items()}})


# ---------- News: one growing file per place, fed by local RSS and GDELT ----------

def add_articles(place, new, log):
    """Merge articles into data/<place>/news.json by URL. Never drops old ones: feeds only show the latest items."""
    p = DATA / place / "news.json"
    old = json.loads(p.read_text())["data"] if p.exists() else {"articles": [], "log": []}
    arts = {a["url"]: a for a in old["articles"]}
    added = 0
    for a in new:
        if a["url"] not in arts:
            arts[a["url"]] = a
            added += 1
    log = (old.get("log", []) + [f"{datetime.date.today()} {x}" for x in log])[-60:]
    save(place, "news", {"articles": sorted(arts.values(), key=lambda a: a["date"], reverse=True), "log": log})
    return added


# Topics a local-news item can belong to. An item is kept if it matches any topic (a place can override with news_keywords).
TOPICS = {
    "scam": ["scam", "cheat", "fleec", "overcharg", "tout", "fraud", "con man", "conman", "fake", "duped", "swindl", "extort",
             "honey trap", "digital arrest", "cyber crime", "cybercrime", "phishing", "ponzi", "fare dispute", "meter"],
    "financial": ["financial crime", "money laundering", "hawala", "mule account", "ponzi", "pyramid scheme", "chit fund", "investment fraud",
                  "stock market fraud", "trading app", "crypto", "upi fraud", "upi scam", "otp", "sim swap", "kyc", "digital arrest",
                  "call centre", "call center", "tech support scam", "cyber fraud", "online fraud", "bank fraud", "loan fraud", "cheque",
                  "forgery", "embezzl", "insider trading", "ed raid", "enforcement directorate", "sebi", "cbi", "cheating case",
                  "cheated of rs", "duped of rs", "lakh fraud", "crore fraud", "scamster", "fraudster", "cyber criminal", "cybercriminal",
                  "sextortion", "task scam", "work-from-home scam", "fake job", "job racket", "visa fraud", "immigration fraud",
                  "matrimonial fraud", "romance scam", "lottery", "gift scam", "courier scam", "parcel scam", "customs scam"],
    "cyber": ["cyber crime", "cybercrime", "cyber attack", "cyber police", "cyber cell", "hacked", "hacking", "data breach", "data leak",
              "ransomware", "malware", "phishing", "identity theft", "account hacked", "social media hack", "fake profile", "deepfake",
              "morphed", "online harassment", "cyberstalk", "cyber stalk", "cyberbully", "spyware", "apk", "qr code scam", "1930"],
    "blackmail": ["blackmail", "extort", "sextortion", "honey trap", "honeytrap", "threatened to leak", "leak photos", "leaked video",
                  "obscene video", "video call", "nude", "morphed photo", "ransom", "threatening to"],
    "digital_arrest": ["digital arrest", "digitally arrested", "virtual arrest", "online arrest", "skype arrest", "fake cbi", "fake ed officer",
                       "fake police officer", "fake customs officer", "fake narcotics", "narcotics bureau", "parcel with drugs", "drugs found in parcel",
                       "money laundering case threat", "supreme court hearing fake", "fake court", "fake arrest warrant", "video call arrest"],
    "medicine": ["fake medicine", "spurious drug", "counterfeit drug", "substandard drug", "not of standard quality", "nsq", "drug recall",
                 "banned drug", "cough syrup", "adulterated", "expired medicine", "wrong medicine", "wrong dose", "overdose", "medication error",
                 "prescription", "pharmacy", "chemist", "pharmacist", "cdsco", "drug controller", "drugs controller", "antibiotic", "painkiller",
                 "side effect", "adverse reaction", "allergic reaction", "vaccine", "injection", "contaminated", "medical negligence",
                 "doctor negligence", "fake doctor", "quack", "unqualified doctor", "wrongly administered", "sleeping pill", "tramadol",
                 "ozempic", "weight-loss drug", "steroid", "supplement", "ayurvedic medicine", "herbal", "online pharmacy", "medicine scam",
                 "child died after", "died after taking", "poisoned after", "syrup", "tablet", "drip"],
    "medical_error": ["medical negligence", "medical error", "medical mistake", "surgical error", "botched surgery", "botched operation",
                      "wrong surgery", "wrong site", "wrong limb", "wrong organ", "wrong kidney", "wrong eye", "wrong leg", "wrong patient",
                      "wrong blood", "wrong injection", "wrong dose", "wrong medicine", "wrong diagnosis", "misdiagnos", "delayed diagnosis",
                      "surgical tool left", "scissors left", "gauze left", "cotton left", "instrument left", "left inside the body",
                      "died during surgery", "died on the operation table", "died during operation", "died during delivery",
                      "died after surgery", "died after operation", "died after delivery", "after cataract", "cataract surgery",
                      "eye operation", "sterilisation camp", "sterilization camp", "c-section", "caesarean", "caesarian", "anaesthesia",
                      "anesthesia", "oxygen supply", "oxygen shortage", "icu fire", "hospital fire", "ventilator", "blood transfusion",
                      "hiv infected blood", "infected blood", "dialysis", "hospital negligence", "doctor absent", "doctor negligence",
                      "nurse negligence", "unqualified doctor", "fake doctor", "bogus doctor", "quack", "medical board",
                      "consumer commission", "compensation for negligence", "baby swapped", "wrong baby",
                      "operation theatre", "operation theater"],
    "heart": ["heart attack", "cardiac arrest", "heart failure", "cardiac", "sudden death", "dies of heart", "died of heart", "collapsed and died",
              "collapsed while", "dies while dancing", "dies while playing", "dies in gym", "dies at gym",
              "died in gym", "chest pain", "stent", "angioplasty", "bypass surgery", "cpr", "defibrillator", "aed ",
              "stroke", "brain haemorrhage", "brain hemorrhage", "cardiologist", "young heart", "heart disease", "myocardial",
              "silent attack", "post-covid", "covid vaccine death", "sudden cardiac"],
    "mobile": ["phone exploded", "phone explodes", "phone blast", "mobile blast", "mobile exploded", "mobile phone blast", "battery blast",
               "battery exploded", "phone caught fire", "mobile caught fire", "power bank", "powerbank", "phone charger", "charger blast", "while charging", "on charge",
               "while using phone", "using mobile", "mobile phone while", "talking on phone", "talking on mobile", "mobile while driving",
               "phone while driving", "texting while", "selfie", "while making a reel", "making reels", "reel shoot", "while filming", "while shooting a video", "earphones", "headphones",
               "mobile tower", "phone addiction", "mobile addiction", "gaming addiction", "blue whale", "phone snatch", "mobile snatch"],
    "electric": ["electrocut", "electric shock", "shock", "live wire", "high-tension", "high tension", "power line", "overhead line",
                 "transformer", "electric pole", "electric current", "current leak", "short circuit", "short-circuit", "power cable",
                 "snapped wire", "fallen wire", "dangling wire", "substation", "discom", "bescom", "mseb", "kseb", "electricity department",
                 "electricity board", "lineman", "lightning", "ev battery", "e-bike battery", "e-scooter battery", "battery fire", "geyser",
                 "water heater", "inverter", "earthing", "meter box", "open manhole electric", "metro line electric", "third rail"],
    "food": ["food poisoning", "food poison", "fssai", "food safety", "food inspector", "adulterat", "spurious food", "fake paneer",
             "synthetic milk", "adulterated milk", "adulterated oil", "stale food", "expired food", "rotten", "unhygienic", "hygiene rating",
             "contaminated food", "contaminated water", "mid-day meal", "midday meal", "hostel mess", "mess food", 
             "street food", "prasad poison", "prasad food poison", "shawarma poison", "mayonnaise ban", "kitchen sealed", "licence suspended", "restaurant sealed", "sealed eatery", "fell ill after eating",
             "ill after eating", "fell sick after", "hospitalised after eating", "hospitalized after eating", "died after eating",
             
             "pesticide residue", "formalin", "carbide", "ripened", "calcium carbide", "fake honey", "fake spices", "fake salt", "plastic rice",
             "cooking oil reused", "tainted", "botulism", "salmonella", "e. coli", "cholera", "typhoid", "diarrhoea", "diarrhea", "hepatitis a",
             "water-borne", "waterborne", "dirty water", "sewage in water", "tanker water"],
    "drink_drive": ["drink and drive", "drink-and-drive", "drunk driving", "drunken driving", "drunk driver", "drink driving", "drink-driving",
                    "drunk and drive", "driving under influence", "under the influence", "dui", "breath analyser", "breathalyser", "breathalyzer",
                    "alcometer", "blood alcohol", "bac ", "drunk motorist", "drunk biker", "drunk car", "drunk autorickshaw", "drunk cab",
                    "drunk bus driver", "drunk truck", "tipsy", "inebriated", "liquor and driving", "mv act 185", "section 185", "licence suspended",
                    "license suspended", "driving licence cancelled", "new year drive", "drunk tourist", "drunk rider"],
    "narcotics": ["narcotic", "ndps", "ganja", "cannabis", "marijuana", "charas", "hashish", "heroin", "cocaine", "mdma", "ecstasy", "lsd",
                  "methamphetamine", "meth ", "mephedrone", "md drug", "mephedrone", "brown sugar", "opium", "poppy husk", "afeem", "smack",
                  "synthetic drug", "party drug", "designer drug", "drug peddler", "drug peddling", "drug trafficking", "drug smuggling",
                  "drug cartel", "drug racket", "drug haul", "drug seized", "drugs seized", "drug bust", "drug raid", "drugs worth", "drug gang",
                  "drug lab", "drug factory", "rave party", "drug party", "drugs in", "drug abuse", "drug addict", "drug addiction", "drug overdose",
                  "overdose", "de-addiction", "deaddiction", "rehab centre", "rehabilitation centre", "spiked drink", "drink spiked", "drugged drink",
                  "date rape drug", "drug-laced", "laced with", "tramadol", "codeine", "cough syrup abuse", "inhalant", "nitrazepam",
                  "anti-narcotics", "narcotics control bureau", "ncb ", "excise raid", "illicit liquor", "hooch", "spurious liquor", "country liquor",
                  "liquor tragedy", "hooch tragedy", "tobacco", "gutka", "vape", "e-cigarette", "hookah", "pan masala"],
    "occupational": ["factory accident", "factory blast", "factory fire", "boiler blast", "boiler explosion", "industrial accident", "workplace accident",
                     "workers died", "worker died", "worker killed", "labourer died", "labourer killed", "labourers died", "labourers killed",
                     "construction worker", "construction site", "mine accident", "mine collapse", "mining accident", "coal mine", "quarry accident",
                     "manhole", "sewer", "septic tank", "sewage tank", "sanitation worker", "borewell", "tube well", "chemical plant", "chemical leak",
                     "gas leak", "toxic gas", "asphyxia", "scaffold", "fell from height", "crane collapse", "tractor overturn", "thresher", "harvester",
                     "pesticide spraying", "farm accident", "farmer died", "agricultural accident", "silo", "firecracker factory", "cracker unit",
                     "pharma unit blast", "reactor blast", "ammonia leak", "dgfasli", "factories act", "labour department", "occupational"],
    "road_rage": ["road rage", "roadrage", "fight over parking", "brawl on road", "abused driver", "thrashed driver", "thrashed biker",
                  "heated argument", "heated exchange", "dispute over overtaking", "overtaking", "honking", "blocked the road", "assaulted motorist",
                  "motorist attacked", "driver attacked", "biker attacked", "mowed down after", "argument over", "slapped driver", "dragged driver",
                  "pulled out of car", "hit with rod", "road fight", "scuffle on road", "dashcam"],
    "road": ["accident", "crash", "collision", "hit-and-run", "hit and run", "pothole", "black spot", "blackspot", "helmet",
             "seatbelt", "seat belt", "overspeed", "over-speed", "drunk driving", "drink-driving", "drunken driving", "road safety",
             "road death", "highway", "expressway", "flyover", "pedestrian", "zebra crossing", "speeding", "rash driving", "challan",
             "traffic police", "run over", "ran over", "overturned", "skid", "killed on", "died on the spot"],
    "vehicle": ["car ", "cars ", "bike", "motorcycle", "two-wheeler", "scooter", "scooty", "biker", "rider", "truck", "lorry", "bus ",
                "tempo", "suv", "autorickshaw", "auto-rickshaw", "taxi", "cab ", "cab driver", "e-rickshaw", "tractor", "tanker"],
    "fire": ["fire", "blaze", "burnt", "burned", "charred", "gutted", "short circuit", "short-circuit", "cylinder blast", "explosion",
             "firecracker", "fire tender", "fire brigade", "fire service", "arson", "bus fire", "car fire"],
    "water": ["drown", "lifeguard", "beach", "waterfall", "ghat", "boat", "rafting", "paraglid", "trek", "coracle", "swept away",
              "capsiz", "rip current", "high wave", "ferry", "speedboat", "jet ski", "parasail", "banana boat", "sea swell", "kadalkshobham",
              "washed away", "river", "dam ", "canal", "lake", "pond", "well ", "reservoir", "quarry", "bathing", "swimming", "dip ", "pool"],
    "teen": ["teen", "student", "schoolboy", "schoolgirl", "minor", "juvenile", "adolescent", "college", "class 10", "class 12", "youngster",
             "sextortion", "online gaming", "free fire", "bgmi", "betting app", "loan app", "instagram", "snapchat", "deepfake", "morphed",
             "part-time job", "task scam", "gaming scam", "cyberbully", "grooming", "blackmail"],
    "people": ["tourist", "molest", "harass", "rape", "assault", "theft", "stolen", "robb", "snatch", "drug", "attack", "stampede",
               "landslide", "flood", "rescue", "injur", "died", "dead", "killed"],
}
# How the scam reaches the victim. A channel word alone is not a story, so a channel counts only with a scam word.
CHANNELS = {
    "email": ["gmail", "email scam", "e-mail", "phishing mail", "phishing email", "fake email", "spoofed email", "mail from"],
    "whatsapp": ["whatsapp", "telegram", "whatsapp group", "wa.me"],
    "sms": ["sms", "text message", "smishing", "fake link", "link sent", "clicked a link", "click on the link"],
    "otp": ["otp", "one-time password", "one time password", "pin shared", "cvv", "share the code", "verification code"],
    "bank": ["bank account", "bank fraud", "net banking", "internet banking", "debit card", "credit card", "card cloning", "atm",
             "upi", "phonepe", "paytm", "google pay", "gpay", "kyc update", "account blocked", "account frozen", "emi", "loan"],
    "call": ["phone call", "called", "caller", "calls ", "phone call", "bank officer", "posing as officer", "posing as", "pretending to be", "impersonat", "fake officer", "fake police", "fake cbi",
             "fake customs", "trai", "video call", "vishing", "call centre", "call center", "cold call", "customer care"],
}
SCAM_WORDS = TOPICS["scam"] + TOPICS["financial"] + ["lost rs", "loses rs", "lost ₹", "swindled", "siphon", "withdrawn", "debited"]
DEFAULT_KEYWORDS = sorted({k for ks in TOPICS.values() for k in ks} | {k for ks in CHANNELS.values() for k in ks if len(k) > 4})
# Road items must be about vehicles/roads; a bare "car " or "rider" alone is not a safety story.
VEHICLE_NEEDS_HARM = ["accident", "crash", "collid", "killed", "died", "dead", "injur", "fire", "burnt", "hit", "run over", "ran over",
                      "overturn", "scam", "cheat", "fraud", "overcharg", "fleec", "dies", "death", "burn", "gutted", "blaze"]


def topics_of(text, keywords=None):
    """Which topics an item belongs to. 'vehicle' counts only together with a harm word."""
    t = text.lower()
    out = []
    for name, ks in TOPICS.items():
        if keywords is not None:
            ks = [k for k in ks if k in keywords]
        if name == "teen":
            continue  # handled below: only counts together with a scam topic
        if any(k in t for k in ks):
            if name == "vehicle" and not any(h in t for h in VEHICLE_NEEDS_HARM):
                continue
            out.append(name)
    chans = ["channel_" + n for n, ks in CHANNELS.items() if any(k in t for k in ks)]
    if chans and (any(k in t for k in SCAM_WORDS) or "scam" in out or "cyber" in out):
        out += chans
        if "scam" not in out:
            out.append("scam")
    if "medical_error" in out and "medicine" not in out and any(k in t for k in ("wrong dose", "wrong medicine", "wrong injection", "overdose")):
        out.append("medicine")
    if "medicine" in out and "scam" not in out and any(k in t for k in ("fake", "spurious", "counterfeit", "online pharmacy", "medicine scam")):
        out.append("scam")
    if "narcotics" in out and "scam" in out and not any(k in t for k in ("fake", "fraud", "cheat")):
        out.remove("scam")
    if "drink_drive" in out and "road" not in out:
        out.append("road")
    if "road_rage" in out and "road" not in out:
        out.append("road")
    if "digital_arrest" in out:
        out += [x for x in ("scam", "financial", "channel_call") if x not in out]
    if "blackmail" in out and "scam" not in out:
        out.append("scam")
    if "financial" in out and "scam" not in out:
        out.append("scam")
    if "scam" in out or any(k in t for k in ("sextortion", "blackmail", "morphed", "deepfake", "grooming")):
        if any(k in t for k in TOPICS["teen"]):
            out.append("teen_scam")
            if "scam" not in out:
                out.append("scam")
    return out


def relevant(text, keywords, require=()):
    """Keep an item if it belongs to a topic, and (for wide-area feeds) also names the place."""
    t = text.lower()
    return bool(topics_of(text, keywords)) and (not require or any(r in t for r in require))


def rss_date(s):
    """RSS pubDate (RFC 822) or ISO date -> YYYYMMDD; '' if unreadable."""
    import email.utils
    s = (s or "").strip()
    if re.match(r"\d{4}-\d{2}-\d{2}", s):
        return s[:10].replace("-", "")
    try:
        return email.utils.parsedate_to_datetime(s).strftime("%Y%m%d")
    except Exception:
        return ""


def local_news(place, cfg):
    new, log = [], []
    for source, url in cfg.get("news_feeds", []):
        try:
            root = ET.fromstring(get(url).lstrip())
        except Exception as ex:
            log.append(f"{source}: FAILED ({ex})")
            continue
        n = 0
        for it in root.iter("item"):
            title = html.unescape((it.findtext("title") or "").strip())
            desc = html.unescape(re.sub(r"<[^>]+>", " ", it.findtext("description") or ""))
            link = (it.findtext("link") or "").strip()
            if link and relevant(f"{title} {desc}", cfg.get("news_keywords", DEFAULT_KEYWORDS), cfg.get("news_require", ())):
                new.append({"title": title, "url": link, "domain": source, "date": rss_date(it.findtext("pubDate")),
                            "query": "feed", "topics": (tp := topics_of(f"{title} {desc}", cfg.get("news_keywords"))),
                            "domains": __import__("safety.domains", fromlist=["domains_of"]).domains_of(f"{title} {desc}", tp)})
                n += 1
        log.append(f"{source}: {n} relevant")
    return {"added": add_articles(place, new, log), "log": log}


def news(place, cfg):
    """GDELT: 12 months of history. Heavily rate-limited, so run it in the background."""
    arts, log = {}, []
    for q in cfg["news_queries"]:
        url = "https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode(
            {"query": q + " sourcecountry:india", "mode": "artlist", "maxrecords": 75, "format": "json", "timespan": "12m"})
        got = None
        for attempt in range(4):
            try:
                raw = get(url)
                if raw.startswith("Please limit"):
                    raise RuntimeError("rate limited")
                got = json.loads(raw).get("articles", []) if raw.strip() else []
                break
            except Exception as ex:
                log.append(f"{q}: attempt {attempt + 1} failed ({ex})")
                time.sleep(90 * (attempt + 1))
        for a in got or []:
            arts[a["url"]] = {"title": a.get("title"), "url": a["url"], "domain": a.get("domain"),
                              "date": a.get("seendate", "")[:8], "query": q}
        log.append(f"gdelt {q}: {len(got) if got is not None else 'FAILED'}")
        time.sleep(30)
    return {"added": add_articles(place, list(arts.values()), log), "log": log}



# ---------- INCOIS ocean alerts (high waves, swell surges, ocean currents) ----------
# Undocumented JSON behind INCOIS's own map. Only coast segments with an active alert are listed, so an empty
# result means "no alert", not missing data. Commercial reuse needs INCOIS's written permission (requested before launch).
INCOIS = [("https://sarat.incois.gov.in/incoismobileappdata/rest/incois/hwassalatestdata", ("HWAJson", "SSAJson")),
          ("https://samudra.incois.gov.in/incoismobileappdata/rest/incois/currentslatestdata", ("CurrentsJson",))]


def incois(place, cfg):
    want = {d.upper() for d in cfg.get("incois_districts", [])}
    if not want:
        return save(place, "incois", [])
    out = []
    for url, keys in INCOIS:
        import gzip
        raw = urllib.request.urlopen(urllib.request.Request(url, headers={**UA, "Accept-Encoding": "gzip"}), timeout=60).read()
        d = json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
        for k in keys:
            rows = d.get(k) or []
            rows = json.loads(rows) if isinstance(rows, str) else rows
            for r in rows:
                segs = {x.strip().upper() for x in str(r.get("District", "")).split(",")}
                if segs & want:
                    out.append({"title": f'{r.get("Alert", "").title()}: {r.get("District", "").title()}', "description": r.get("Message", ""),
                                "date": r.get("Issue Date", ""), "color": r.get("Color", ""), "alert": r.get("Alert", ""),
                                "source": "INCOIS", "source_url": "https://incois.gov.in/portal/osf/osf.jsp"})
    return save(place, "incois", out)



# ---------- Official notices (government press releases: swimming bans, closures, advisories) ----------
NOTICE_WORDS = ("swim", "waterfall", "drown", "beach", "sea ", "water bodies", "lifeguard", "bathing", "river", "quarry", "dam ")
NOTICE_SAFETY = ("prohibit", "closure", "closed", "advisory", "drown", "ban", "warning", "lifeguard", "restrict")


def ban_window(text):
    """Find 'from <date> ... period of N days' in an order; return (start, end) ISO dates or (None, None)."""
    import datetime as dt
    m = re.search(r"(?:from|w\.?e\.?f\.?)\s+([A-Z][a-z]+ \d{1,2},? \d{4})", text)
    n = re.search(r"period of (\d+) days", text)
    if not m:
        return None, None
    try:
        start = dt.datetime.strptime(m.group(1).replace(",", ""), "%B %d %Y").date()
    except ValueError:
        return None, None
    end = start + dt.timedelta(days=int(n.group(1))) if n else None
    return start.isoformat(), end.isoformat() if end else None


def notices(place, cfg):
    """Search each notice feed (WordPress ?s=<term>&feed=rss2) and keep water-related notices with date and link."""
    found = {}
    for name, base in cfg.get("notice_feeds", []):
        for term in ("swimming", "waterfall", "drowning", "beach", "water bodies"):
            x = get(f"{base}?s={urllib.parse.quote(term)}&feed=rss2", timeout=40)
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                title = html.unescape(re.search(r"<title>(.*?)</title>", it, re.S).group(1)).strip()
                link = re.search(r"<link>(.*?)</link>", it, re.S).group(1).strip()
                date = rss_date(re.search(r"<pubDate>(.*?)</pubDate>", it).group(1))
                body = clean_html(html.unescape((re.search(r"<content:encoded>(.*?)</content:encoded>", it, re.S) or re.search(r"<description>(.*?)</description>", it, re.S)).group(1).replace("<![CDATA[", "").replace("]]>", "")))
                body = " ".join(body) if isinstance(body, list) else body
                tl = (title + " ").lower()
                if any(w in tl for w in NOTICE_WORDS) and any(w in tl for w in NOTICE_SAFETY) and link not in found:
                    start, end = ban_window(body)
                    found[link] = {"title": title.capitalize(), "date": f"{date[:4]}-{date[4:6]}-{date[6:8]}" if date else "",
                                   "text": body[:700], "link": link, "source": name, "in_force_from": start, "in_force_until": end}
    uniq = {(r["title"], r["date"]): r for r in found.values()}  # the same notice is often posted twice
    return save(place, "notices", sorted(uniq.values(), key=lambda r: r["date"], reverse=True))



# ---------- Blue Flag beaches (certified: lifeguards, safety signs, first aid in season) ----------
# FEE's public map layer; the layer name changes with each update (look it up from web map 8c7e31ef77184d81bf19f425972525f3).
BLUEFLAG = "https://services-eu1.arcgis.com/im1MHnODAF3NSHfy/arcgis/rest/services/BF_Website_Map_Sites_24_09_2026/FeatureServer/0/query"


def blueflag(place, cfg):
    """Global file (data/_global/blueflag.json), refreshed when any place asks; place pages pick the nearest."""
    country = {"IN": "India"}.get(cfg.get("country", "IN"), cfg.get("country"))
    d = json.loads(get(BLUEFLAG + "?" + urllib.parse.urlencode({"where": f"Country='{country}'", "outFields": "*", "f": "json"})))
    rows = [{"name": a["Site_Name"], "manager": a["Management_Body"], "season": f'{a["Season_Start"]} to {a["Season_End"]}',
             "lat": a["Latitude"], "lon": a["Longitude"], "url": a["BF_Website_url"]} for a in (f["attributes"] for f in d["features"])]
    return save("_global", f"blueflag_{cfg.get('country', 'IN')}", rows)


FETCHERS = {"wikivoyage": wikivoyage, "alerts": sachet, "incois": incois, "notices": notices, "blueflag": blueflag, "help": help_nearby, "feeds": local_news, "news": news}

if __name__ == "__main__":
    place = sys.argv[1]
    only = sys.argv[2:] or list(FETCHERS)
    cfg = tomllib.loads((ROOT / "places.toml").read_text())[place]
    for name in only:
        t = time.time()
        try:
            out = FETCHERS[name](place, cfg)
            size = len(out) if isinstance(out, (list, dict)) else 1
            print(f"{name}: ok ({size} items, {time.time() - t:.0f}s)")
        except Exception as ex:
            print(f"{name}: FAILED {ex}")
