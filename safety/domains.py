"""Map topic tags and headline words to the 37 safety domains (plan page, section 4d), with an Other queue.

Every kept article gets domains = [primary, secondary...]. If nothing fits it gets ["D00"] and is written to
data/_other_queue.json. A theme with 20 or more queued items is reported for human review (it may become a domain).

  python3 -m safety.domains backfill   re-tag every stored article, rebuild the queue
  python3 -m safety.domains report     domain counts, queue size, themes ready for review
"""
import collections, glob, json, pathlib, re, sys

DATA = pathlib.Path(__file__).resolve().parent.parent / "data"
QUEUE = DATA / "_other_queue.json"
THEME_THRESHOLD = 20

DOMAINS = {
    "D00": "Other (review queue)", "D01": "Road transport", "D02": "Road infrastructure", "D03": "Rail, metro, air and sea",
    "D04": "Fire", "D05": "Electrical", "D06": "Water", "D07": "Food", "D08": "Drinking water and sanitation",
    "D09": "Medicines", "D10": "Medical procedures and devices", "D11": "Healthcare access", "D12": "Health emergencies",
    "D13": "Maternal and newborn", "D14": "Mental health", "D15": "Substances", "D16": "Gambling and betting",
    "D17": "Financial", "D18": "Cyber and digital", "D19": "Misinformation and AI", "D20": "Identity, property and legal",
    "D21": "State and institutional harm", "D22": "Personal and crime", "D23": "Sexual and gender-based",
    "D24": "Trafficking and exploitation", "D25": "Hate, discrimination and extremism", "D26": "Public security",
    "D27": "Crowd and event", "D28": "Natural hazards", "D29": "Environmental", "D30": "Building and structure",
    "D31": "Consumer products", "D32": "Animals and pests", "D33": "Adventure and sports", "D34": "Food security and nutrition",
    "D35": "Housing and shelter", "D36": "Disaster relief and recovery", "D37": "Falls, poisoning and everyday injury",
    "D38": "Occupational, industrial and agricultural safety", "D39": "Organisational cyber security",
}

# topic tag -> domain (tags that already mean one domain)
TAG_DOMAIN = {
    "scam": "D17", "financial": "D17", "digital_arrest": "D17", "cyber": "D18", "blackmail": "D18",
    "road": "D01", "vehicle": "D01", "road_rage": "D01", "drink_drive": "D01",
    "narcotics": "D15", "occupational": "D38", "fire": "D04", "electric": "D05", "water": "D06", "food": "D07", "medicine": "D09", "medical_error": "D10", "heart": "D12",
}
# words that refine the coarse tags ('people', 'mobile') or add a domain the tags cannot express. First match wins per rule.
WORD_DOMAIN = [
    ("D28", ["landslide", "flood", "cyclone", "earthquake", "heatwave", "heat wave", "cold wave", "lightning", "cloudburst"]),
    ("D27", ["stampede", "crowd crush", "crowd surge"]),
    ("D23", ["molest", "rape", "sexual", "harass", "eve-teas", "stalk", "dowry", "domestic violence", "acid attack"]),
    ("D15", ["spiked drink", "illicit liquor", "hooch", "alcohol", "liquor"]),
    ("D22", ["theft", "stolen", "robs", "robbed", "robber", "snatch", "assault", "attack", "murder", "shot dead", "stabbed", "kidnap", "mob ", "killing", "beaten to death", "hacked to death"]),
    ("D24", ["trafficking", "bonded labour", "child labour", "begging ring"]),
    ("D25", ["communal", "caste", "lynch", "hate speech", "radicalis"]),
    ("D26", ["terror", "riot", "curfew", "militant", "blast", "bomb"]),
    ("D30", ["building collapse", "wall collapse", "roof collapse", "bridge collapse", "lift ", "elevator", "balcony", "under construction"]),
    ("D31", ["phone blast", "battery blast", "power bank", "charger", "toys", "appliance", "counterfeit"]),
    ("D32", ["dog bite", "snake", "rabies", "monkey", "mosquito", "dengue", "malaria", "leopard", "elephant attack"]),
    ("D33", ["trek", "rafting", "paraglid", "ropeway", "zipline", "gym ", "amusement", "water park"]),
    ("D03", ["train ", "trains", "railway", "railway platform", "level crossing", "metro", "flight", "airport", "ferry", "ships", "boat capsiz"]),
    ("D14", ["suicide", "ended life", "bully", "ragging", "exam stress", "depress"]),
    ("D16", ["betting", "gambling", "lottery", "satta", "casino", "rummy"]),
    ("D21", ["custodial", "police brutality", "wrongful arrest", "illegal detention", "eviction", "demolition"]),
    ("D37", ["fell down", "slipped", "choked on", "poison", "scald", "burn injur", "fall from"]),
    ("D29", ["air pollution", "aqi", "toxic", "chemical leak", "gas leak", "noise pollution", "radiation"]),
    ("D39", ["ransomware", "data breach", "data leak", "server hacked", "servers hacked", "cyber attack on", "cyberattack on", "ddos",
             "critical infrastructure", "power grid hack", "systems hacked", "systems down after", "hospital systems", "bank servers"]),
    ("D38", ["factory", "boiler", "mine ", "mining", "manhole", "sewer", "septic tank", "borewell", "scaffold", "labourer", "construction worker",
             "tractor", "thresher", "pesticide spray", "workplace"]),
    ("D08", ["contaminated water", "dirty water", "sewage", "cholera", "typhoid", "water-borne", "waterborne", "tanker water"]),
]


def domains_of(text, topics=()):
    """-> list of domain ids, primary first. ['D00'] when nothing maps."""
    t = text.lower()
    out = []
    for tag in topics:
        d = TAG_DOMAIN.get(tag)
        if d and d not in out:
            out.append(d)
    for d, words in WORD_DOMAIN:
        if d not in out and any(re.search(r'\b' + re.escape(w.strip() if w.endswith(' ') is False else w.rstrip()), t) for w in words):
            out.append(d)
    # a plain 'water' tag that is really a road or fire story keeps all of them; a 'water' tag from 'river/lake/pond' words alone is fine
    return out or ["D00"]


def _stems(title):
    words = re.findall(r"[a-z]{5,}", title.lower())
    stop = {"after", "while", "their", "which", "about", "police", "killed", "found", "dead", "injured", "says", "case", "three", "other", "being", "report"}
    return [w for w in words if w not in stop]


def backfill():
    sys.path.insert(0, str(DATA.parent))
    from safety.fetch import topics_of
    queue, counts = [], collections.Counter()
    for f in glob.glob(str(DATA / "*" / "news.json")):
        place = f.split("/")[-2]
        d = json.load(open(f))
        for a in d["data"]["articles"]:
            a["topics"] = topics_of(a["title"])
            a["domains"] = domains_of(a["title"], a["topics"])
            counts.update(a["domains"])
            if a["domains"] == ["D00"]:
                queue.append({"place": place, "title": a["title"], "url": a["url"], "date": a.get("date", ""), "topics": a["topics"]})
        json.dump(d, open(f, "w"), ensure_ascii=False, indent=1)
    QUEUE.write_text(json.dumps({"items": queue}, ensure_ascii=False, indent=1))
    return counts, queue


def themes(queue):
    c = collections.Counter(w for q in queue for w in set(_stems(q["title"])))
    return [(w, n) for w, n in c.most_common(15) if n >= THEME_THRESHOLD]


def report():
    counts, queue = backfill()
    print("domain counts:")
    for d, n in sorted(counts.items()):
        print(f"  {d} {DOMAINS[d]:38s} {n}")
    print(f"Other queue: {len(queue)} items -> {QUEUE}")
    ready = themes(queue)
    print("themes with %d+ queued items (review for a new domain):" % THEME_THRESHOLD, ready or "none")


if __name__ == "__main__":
    {"backfill": lambda: print({k: v for k, v in backfill()[0].items()}), "report": report}.get(sys.argv[1] if len(sys.argv) > 1 else "report", report)()
