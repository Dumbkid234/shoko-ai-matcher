"""What speaks against a match the exact rules are sure of.

The exam over the whole library (43,392 matches that would be linked without anyone looking, AniDB's hash knows the answer to all)
had 27 wrong ones. In 23 of them something else said so: the release's own number or title, Sonarr's title, the day or the length. The
same signs show at 371 right ones, so they don't refuse a match: the AI looks at it too, and only when it finds the same episode by
itself is the file linked. Read only; no lookups beyond the entry's episodes."""
import os
import re

from . import clients, parser

_GENERIC = re.compile(r"(?:episode|part|volume|vol|ova|oad|movie|special|complete movie|tba|tbd)? ?s?\d*")
_SMALL = {"the", "a", "an", "of", "and", "to", "in", "is", "for", "with", "on", "s"}


HARD = "its length says so too"      # with this the AI's agreement isn't enough: three of 25 times it was talked into the wrong episode


def _n(t):
    return parser.norm_title(t or "")


def _share(a, b, small=()):
    x, y = set(_n(a).split()) - set(small), set(_n(b).split()) - set(small)
    return len(x & y) / min(len(x), len(y)) if x and y else 0.0


def own_name(arr_hint):
    """The release's own file name, not the name the Hunter gave it. -> str"""
    from . import audit
    for k in ("original_file_path", "torrent_name", "scene_name"):
        v = str((arr_hint or {}).get(k) or "")
        if v:
            base = v.replace("\\", "/").rstrip("/").split("/")[-1]
            return re.sub(r"\.(?:mkv|mp4|avi|wmv|ogm|m4v|ts)$", "", audit.hunter_original_title(base), flags=re.I)
    return ""


def _closer(me, other, minutes):
    a, b, m = float(me.get("duration_min") or 0), float(other.get("duration_min") or 0), float(minutes or 0)
    return f", {HARD}" if a and b and m and abs(m - b) + 0.5 <= abs(m - a) else ""


def alarms(me, sonarr, entry, name, minutes, folder="", twins=()):
    """me: the matched episode; sonarr: {season, title, air_date} or {} for a film; entry: all episodes of me's entry; name: the release's
    own name; minutes: the file's length; twins: other local films of the same day. Episodes: {episode_id, type, number, title, air_date,
    duration_min}. -> [what speaks against it]"""
    out = []
    title, mine = (sonarr or {}).get("title") or "", me.get("title") or ""
    p = parser.parse_anime_filename(name) if name else {}
    n, s, shown = p.get("episode"), p.get("season"), _n(p.get("title") or "")
    text = " " + _n(re.sub(r"[._]", " ", name or "")) + " "
    has = lambda t: len(_n(t).split()) >= 3 and f" {_n(t)} " in text and _n(t) not in shown
    named = bool(title and mine and not _GENERIC.fullmatch(_n(title)) and not _GENERIC.fullmatch(_n(mine)))
    far = bool(named and _share(title, mine) < 0.6 and not parser.titles_genuinely_match(title, mine))
    loose = bool(named and _share(title, mine, _SMALL) < 0.75)
    a, b = parser.parse_date((sonarr or {}).get("air_date") or ""), parser.parse_date(me.get("air_date") or "")
    days = abs((a - b).days) if a and b else None
    regular = [e for e in entry if e.get("type") == "Episode"]
    special = (sonarr or {}).get("season") == 0

    if (n and s in (None, 1) and (me.get("type"), me.get("number")) != ("Episode", n) and any(e["number"] == n for e in regular)
            and not has(mine) and not has(title) and (loose or (days or 0) > 3 or (special and s is None))):
        out.append(f"the release calls itself episode {n}" + _closer(me, next(e for e in regular if e["number"] == n), minutes))
    sp = re.search(r"(?<![A-Za-z])SP[ _.-]?(\d{1,3})(?!\d)", name or "")
    if sp and me.get("type") == "Special" and int(sp.group(1)) != me.get("number") and any(e.get("type") == "Special" and e["number"] == int(sp.group(1)) for e in entry):
        out.append(f"the release calls itself special {int(sp.group(1))}"
                   + _closer(me, next(e for e in entry if e.get("type") == "Special" and e["number"] == int(sp.group(1))), minutes))
    others = [e for e in entry if e.get("episode_id") != me.get("episode_id")]
    ours = shown + " " + _n(folder)
    said = next((e for e in others if has(e.get("title")) and _n(e["title"]) not in ours and _n(e["title"]) not in _n(mine)), None)
    if said and not has(mine) and not has(title):
        out.append(f"the release's name has the title of {said['type']} {said['number']}, '{said['title']}'")
    parts = [e for e in others if len(_n(e.get("title")).split()) >= 2 and not _GENERIC.fullmatch(_n(e["title"]))
             and f" {_n(e['title'])} " in f" {_n(title)} " and _n(e["title"]) not in _n(mine) and _n(e["title"]) not in ours]
    if len(parts) >= 2 or (parts and mine and not _GENERIC.fullmatch(_n(mine)) and f" {_n(mine)} " in f" {_n(title)} "):
        out.append(f"Sonarr's title names more than one episode ('{parts[0]['title']}' too)")
    if re.search(r"(?:E|\s-\s)\d{1,3}\.5\b", name or "") and me.get("type") == "Episode":
        out.append("the release calls itself an in-between episode (x.5)")
    if named and _n(title) != _n(mine) and len(_n(title)) >= 8 and sum(1 for e in others if _n(e.get("title")) == _n(title)) == 1 and not (days is not None and days <= 1 and not loose):
        out.append(f"Sonarr's title '{title}' is another episode's in AniDB")
    if far and (days or 0) > 3:
        out.append(f"title and day both differ from Sonarr's ('{title}', {a})")
    ln = float(me.get("duration_min") or 0)
    if ln and minutes and loose and abs(float(minutes) - ln) > max(3.5, 0.14 * ln):
        out.append(f"the file is {float(minutes):.0f} minutes long, the episode {ln:.0f}, and the titles differ")
    if days is not None and days > 400:
        out.append(f"aired {b}, Sonarr's {a}")
    years = [int(str(e.get("air_date"))[:4]) for e in entry if str(e.get("air_date") or "")[:4].isdigit()]
    if a and not b and years and min(abs(a.year - y) for y in years) > 2:
        out.append(f"the entry is from {min(years)}, Sonarr's episode from {a.year}")
    if special and mine and _GENERIC.fullmatch(_n(mine)) and days is not None and days > 14 and ln and minutes and abs(float(minutes) - ln) > 1.2:
        out.append(f"a special without a title, {days} days from Sonarr's and of another length: {HARD}")
    for t in twins:
        out.append(f"'{t}' came out on the same day")
    return out


def look(match, arr_hint, mi, folder="", cache=None):
    """-> [what speaks against this match], [] when nothing does or it can't be told"""
    try:
        if not match or not arr_hint or not match.get("series_id") or len(match.get("episode_ids") or []) != 1:
            return []
        entry = clients.shoko_list_episodes(int(match["series_id"]), cache=cache)
        me = next((e for e in entry if int(e["episode_id"]) == int(match["episode_ids"][0])), None)
        if not me:
            return []
        eps = arr_hint.get("episodes") or []
        twins = []
        if arr_hint.get("arr") == "radarr" and len(entry) == 1 or (_GENERIC.fullmatch(_n(me.get("title"))) and arr_hint.get("arr") == "radarr"):
            head = " ".join(_n(arr_hint.get("title") or match.get("series_name")).split()[:1])
            for x in clients.shoko_search_series(head, local_only=True, cache=cache)[:12] if len(head) >= 4 else []:
                if int(x["series_id"]) != int(match["series_id"]):
                    twins += [x["name"] for e in clients.shoko_list_episodes(x["series_id"], cache=cache)[:3]
                              if e.get("type") == "Episode" and me.get("air_date") and str(e.get("air_date"))[:10] == str(me["air_date"])[:10]
                              and _GENERIC.fullmatch(_n(e.get("title"))) and _GENERIC.fullmatch(_n(me.get("title")))]
        return alarms(me, eps[0] if len(eps) == 1 else {}, entry, own_name(arr_hint), (mi or {}).get("duration_min"), folder, twins[:2])
    except Exception as ex:
        print(f"[WARN] Self-doubt check: {str(ex)[:120]}")
        return []
