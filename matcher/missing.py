"""Every episode, special and film still missing: why, and what the Release Hunter does about it next."""
import html
import re
import time

from . import config, db, http_pool

CAUSES = [   # (key, heading, what happens next)
    ("downloading", "Downloading or importing now", "Goes in by itself when it finishes."),
    ("sent", "Sent, waiting for the file", "If it hasn't arrived after 12 hours, another copy is looked for."),
    ("never", "Not searched for yet", "In line: every run works through the ones that have waited longest."),
    ("refused", "Found, but not usable", "Copies turned up that your rules or the name check kept out. Searched again on the date shown."),
    ("unnamed", "Found, but the number doesn't fit", "Copies turned up that couldn't be proved to be this episode. Searched again on the date shown."),
    ("nothing", "Nothing on your indexers", "No copy anywhere at the last search. Searched again on the date shown."),
    ("new", "Aired in the last two weeks", "Usually arrives by itself."),
]


def cause(r, queued, aired_days):
    """hunt_log row (or None) -> cause key"""
    if queued:
        return "downloading"
    res = str((r or {}).get("result") or "")
    if aired_days is not None and aired_days < 14:
        return "new"
    if not r or res.startswith("deferred:"):
        return "never"
    if r.get("pushed_at") and int(time.time()) - int(r["pushed_at"]) < 3 * 86400:
        return "sent"
    if "maps none" in res:
        return "unnamed"
    if "rejected" in res or res.startswith("nothing usable"):
        return "refused"
    return "nothing"


def next_search(r):
    """The Hunter's own waiting time: 1, 2, 4, then 8 days. -> timestamp or 0"""
    if not r or not r.get("last_hunt"):
        return 0
    return int(r["last_hunt"]) + 86400 * (2 ** min(int(r.get("misses") or 0), 3))


def why(res):
    """The stored reason in short, plain words"""
    res = str(res or "")
    if "maps none" in res or res.startswith("nothing found"):
        return ""
    out = []
    if re.search(r"\bAV1\b", res):
        out.append("AV1 only")
    if re.search(r"\bLQ Groups\b", res):
        out.append("low-quality group")
    if re.search(r"\bRaws?\b", res):
        out.append("raw, no subtitles")
    if re.search(r"Dubs? Only|Block Foreign", res):
        out.append("wrong language")
    if "smaller than minimum" in res:
        out.append("very small file")
    if "seeders" in res:
        out.append("nobody seeding")
    if "blocklist" in res.lower():
        out.append("failed before")
    if not out and "below" in res:
        out.append("below your minimum score")
    return ", ".join(out) or res[:110]


def _days(iso, now):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)", str(iso or ""))
    return (now - time.mktime((int(m[1]), int(m[2]), int(m[3]), 0, 0, 0, 0, 0, -1))) / 86400 if m else None


def collect():
    """-> {cause: [(kind, show, label, title, why, next search)]}"""
    from . import hunter
    now = int(time.time())
    try:
        with db.db_conn() as c:
            log = {r["item_key"]: dict(r) for r in c.execute("SELECT * FROM hunt_log")}
    except Exception:
        log = {}
    out = {k: [] for k, _, _ in CAUSES}
    if config.ANIME_SONARR_URL:
        q = http_pool.arr_req("sonarr", "GET", "/api/v3/queue?pageSize=2000", timeout=60) or {}
        queued = {x.get("episodeId") for x in q.get("records") or []}
        for kind, e in hunter._sonarr_wanted():
            d = _days(e.get("airDateUtc"), now)
            if kind != "missing" or d is None or d < 0:
                continue
            r, sn = log.get(f"sonarr:ep:{e['id']}"), int(e.get("seasonNumber") or 0)
            k = cause(r, e["id"] in queued, d)
            out[k].append(("Special" if sn == 0 else "Episode", (e.get("series") or {}).get("title") or "", f"S{sn:02d}E{int(e.get('episodeNumber') or 0):02d}",
                           e.get("title") or "", why((r or {}).get("result")) if k == "refused" else "", next_search(r) if k in ("refused", "unnamed", "nothing") else 0))
    if config.ANIME_RADARR_URL:
        q = http_pool.arr_req("radarr", "GET", "/api/v3/queue?pageSize=1000", timeout=60) or {}
        queued = {x.get("movieId") for x in q.get("records") or []}
        for m in http_pool.arr_req("radarr", "GET", "/api/v3/movie", timeout=90) or []:
            if not m.get("monitored") or m.get("hasFile") or not m.get("isAvailable"):
                continue
            r = log.get(f"radarr:movie:{m['id']}")
            k = cause(r, m["id"] in queued, None)
            out[k].append(("Film", m.get("title") or "", str(m.get("year") or ""), "", why((r or {}).get("result")) if k == "refused" else "",
                           next_search(r) if k in ("refused", "unnamed", "nothing") else 0))
    for v in out.values():
        v.sort(key=lambda x: (x[1].lower(), x[2]))
    return out


def page(data=None):
    """The whole list as one page"""
    data = collect() if data is None else data
    e, now = html.escape, time.time()
    when = lambda t: "" if not t else "next run" if t <= now else time.strftime("%b %-d", time.localtime(t))
    total = sum(map(len, data.values()))
    kinds = {k: sum(1 for v in data.values() for x in v if x[0] == k) for k in ("Episode", "Special", "Film")}
    body = []
    for key, head, nxt in CAUSES:
        rows = data.get(key) or []
        if not rows:
            continue
        body.append(f"<details><summary><b>{e(head)}</b> <span class='n'>{len(rows):,}</span><div class='s'>{e(nxt)}</div></summary><table>"
                    + "".join(f"<tr data-k='{x[0]}'><td>{e(x[1])}</td><td>{e(x[2])}</td><td>{e(x[3])}</td><td class='s'>{e(x[4])}</td><td class='s'>{when(x[5])}</td></tr>" for x in rows)
                    + "</table></details>")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>What's missing</title><style>
body{{margin:0;background:#17181F;color:#E6E8F0;font:14px/1.5 system-ui,sans-serif}}main{{max-width:1080px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 4px}}a{{color:#6BA0FF}}.s{{color:#939BB2;font-size:13px}}.n{{color:#6BA0FF;font-variant-numeric:tabular-nums;margin-left:6px}}
.f{{display:flex;gap:8px;margin:16px 0;flex-wrap:wrap}}input,select{{background:#14161D;color:#E6E8F0;border:1px solid #2F3447;border-radius:6px;padding:8px 10px;font:inherit}}input{{flex:1;min-width:180px}}
details{{background:#20222E;border:1px solid #2F3447;border-radius:8px;margin:10px 0;overflow-x:auto}}summary{{cursor:pointer;padding:12px 14px}}
table{{border-collapse:collapse;width:100%}}td{{padding:6px 14px;border-top:1px solid #2F3447;vertical-align:top}}td:nth-child(2),td:last-child{{white-space:nowrap}}</style></head><body><main>
<h1>What's missing: {total:,}</h1><div class="s">{kinds['Episode']:,} episodes, {kinds['Special']:,} specials, {kinds['Film']:,} films, sorted by why. <a href="/">Back to the matcher</a></div>
<div class="f"><input id="q" placeholder="Find a show or film" aria-label="Find a show or film"><select id="k" aria-label="Kind"><option value="">Everything</option><option value="Episode">Episodes</option><option value="Special">Specials</option><option value="Film">Films</option></select></div>
{''.join(body) or '<p>Nothing is missing.</p>'}
<script>
const q=document.getElementById('q'),k=document.getElementById('k');
function go(){{const t=q.value.trim().toLowerCase();document.querySelectorAll('details').forEach(d=>{{let n=0;d.querySelectorAll('tr').forEach(r=>{{const s=(!k.value||r.dataset.k===k.value)&&(!t||r.textContent.toLowerCase().includes(t));r.hidden=!s;if(s)n++}});d.hidden=!n;d.querySelector('.n').textContent=n.toLocaleString();if(t)d.open=true}})}}
q.oninput=k.onchange=go;
</script></main></body></html>"""
