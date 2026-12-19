"""Headline review tool: you confirm or correct the domain of a sample of headlines. Your labels become the test set
and, later, training data for the tagger (plan page, section 8c).

  python3 -m safety.review build [N]      write data/_review/review.html with a sample of N headlines (default 300)
  python3 -m safety.review import FILE    merge a labels file saved from the page into data/_labels/headlines.jsonl
  python3 -m safety.review score          how often the keyword tagger agrees with your labels, per domain

The sample is spread across domains (and includes the Other queue) so rare domains are not drowned by road and crime.
Open the page in a browser; labels save in the browser as you go; press Download labels when done.
"""
import collections, glob, json, pathlib, random, sys

from safety.domains import DOMAINS

DATA = pathlib.Path(__file__).resolve().parent.parent / "data"
OUT = DATA / "_review" / "review.html"
LABELS = DATA / "_labels" / "headlines.jsonl"


def sample(n, seed=7):
    rows = []
    for f in glob.glob(str(DATA / "*" / "news.json")):
        place = f.split("/")[-2]
        for a in json.load(open(f))["data"]["articles"]:
            rows.append({"url": a["url"], "title": a["title"], "place": place, "date": a.get("date", ""), "domains": a.get("domains", ["D00"])})
    done = {json.loads(l)["url"] for l in LABELS.read_text().splitlines()} if LABELS.exists() else set()
    rows = [r for r in rows if r["url"] not in done]
    random.Random(seed).shuffle(rows)
    by = collections.defaultdict(list)
    for r in rows:
        by[r["domains"][0]].append(r)
    out, per = [], max(3, n // max(1, len(by)))
    for d in sorted(by):                       # fair share per domain first
        out += by[d][:per]
    rest = [r for d in by for r in by[d][per:]]
    random.Random(seed + 1).shuffle(rest)
    out += rest[: max(0, n - len(out))]
    random.Random(seed + 2).shuffle(out)
    return out[:n]


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Headline review</title>
<style>body{font:16px/1.5 -apple-system,Segoe UI,Arial,sans-serif;background:#fff;color:#111;max-width:860px;margin:0 auto;padding:20px}
.card{border:2px solid #111;padding:14px;margin:14px 0}h1{font-size:22px}.t{font-size:19px;font-weight:600}.m{color:#555;font-size:13px}
select,button{font:15px inherit;padding:6px 8px;margin:4px 4px 4px 0}button{border:2px solid #111;background:#fff;cursor:pointer}button.on{background:#111;color:#fff}
.bar{position:sticky;top:0;background:#fff;border-bottom:2px solid #111;padding:8px 0;z-index:2}a{color:#111}</style></head><body>
<div class="bar"><b id="prog"></b> &nbsp; <button onclick="dl()">Download labels</button> <button onclick="nextTodo()">Next unlabelled</button></div>
<h1>Headline review</h1>
<p>For each headline: (1) is it a <b>real safety incident or case</b> (not opinion, politics, court procedure, or unrelated)? (2) pick the <b>domain</b> that fits best. The grey text is what the keyword tagger guessed. Use Other if nothing fits and add a note.</p>
<div id="list"></div>
<script>
const ROWS=__ROWS__, DOM=__DOM__, KEY="mhs-review-v1";
let L=JSON.parse(localStorage.getItem(KEY)||"{}");
function save(){localStorage.setItem(KEY,JSON.stringify(L));prog()}
function prog(){document.getElementById("prog").textContent=Object.values(L).filter(x=>x.real!==undefined&&(x.real===false||x.domain)).length+" of "+ROWS.length+" done"}
function set(i,k,v){L[i]=L[i]||{};L[i][k]=v;if(k=="real"&&v===false)L[i].domain="";save();draw(i)}
function card(r,i){const x=L[i]||{};const opts=Object.entries(DOM).map(([k,v])=>`<option value="${k}" ${x.domain==k?"selected":""}>${k} ${v}</option>`).join("");
return `<div class="card" id="c${i}"><div class="t"><a href="${r.url}" target="_blank" rel="noopener">${r.title.replace(/</g,"&lt;")}</a></div>
<div class="m">${r.place} &middot; ${r.date} &middot; tagger guessed: ${r.domains.map(d=>d+" "+DOM[d]).join(", ")}</div>
<button class="${x.real===true?"on":""}" onclick="set(${i},'real',true)">Real incident</button>
<button class="${x.real===false?"on":""}" onclick="set(${i},'real',false)">Not an incident</button>
<select onchange="set(${i},'domain',this.value)" ${x.real===false?"disabled":""}><option value="">Domain...</option>${opts}</select>
<input placeholder="note (optional)" value="${(x.note||"").replace(/"/g,"&quot;")}" onchange="set(${i},'note',this.value)" size="30"></div>`}
function draw(i){document.getElementById("c"+i).outerHTML=card(ROWS[i],i)}
document.getElementById("list").innerHTML=ROWS.map(card).join("");prog();
function nextTodo(){for(let i=0;i<ROWS.length;i++){const x=L[i]||{};if(x.real===undefined||(x.real&&!x.domain)){document.getElementById("c"+i).scrollIntoView({block:"center"});return}}alert("All done")}
function dl(){const out=ROWS.map((r,i)=>({...r,...(L[i]||{})})).filter(r=>r.real!==undefined);
const b=new Blob([JSON.stringify(out,null,1)],{type:"application/json"});const a=document.createElement("a");a.href=URL.createObjectURL(b);a.download="headline-labels.json";a.click()}
</script></body></html>"""


def build(n=300):
    rows = sample(n)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(PAGE.replace("__ROWS__", json.dumps(rows, ensure_ascii=False)).replace("__DOM__", json.dumps(DOMAINS)))
    print(f"{len(rows)} headlines -> {OUT}")


def import_labels(path):
    LABELS.parent.mkdir(parents=True, exist_ok=True)
    have = {json.loads(l)["url"] for l in LABELS.read_text().splitlines()} if LABELS.exists() else set()
    new = [r for r in json.load(open(path)) if r["url"] not in have]
    with LABELS.open("a") as fh:
        for r in new:
            fh.write(json.dumps({"url": r["url"], "title": r["title"], "place": r["place"], "date": r["date"], "tagger": r["domains"],
                                 "real": r["real"], "domain": r.get("domain", ""), "note": r.get("note", "")}, ensure_ascii=False) + "\n")
    print(f"added {len(new)} labels -> {LABELS}")


def score():
    rows = [json.loads(l) for l in LABELS.read_text().splitlines()] if LABELS.exists() else []
    if not rows:
        print("no labels yet"); return
    real = [r for r in rows if r["real"]]
    agree = sum(1 for r in real if r["domain"] in r["tagger"])
    first = sum(1 for r in real if r["tagger"][0] == r["domain"])
    print(f"{len(rows)} labelled; {len(real)} real incidents, {len(rows) - len(real)} not incidents")
    print(f"tagger domain list contains your domain: {agree}/{len(real)}; first guess right: {first}/{len(real)}")
    miss = collections.Counter((r["domain"], r["tagger"][0]) for r in real if r["tagger"][0] != r["domain"])
    for (want, got), c in miss.most_common(8):
        print(f"  you said {want} {DOMAINS.get(want,'')}, tagger said {got}: {c}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    if cmd == "build": build(int(sys.argv[2]) if len(sys.argv) > 2 else 300)
    elif cmd == "import": import_labels(sys.argv[2])
    elif cmd == "score": score()
