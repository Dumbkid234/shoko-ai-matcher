"""The TMDB page that really is an AniDB entry's own. Shoko links by date and order: Gundam ZZ to Zeta Gundam, Dragon Ball Super to
Dragon Ball Z Kai, VOTOMS: Case;Irvine to a Naruto OVA. TMDB keeps most specials and OVAs as films of their own, with their own
posters. A page counts when it is animation, its name (in Japanese first) is the entry's and it came out at the same time."""
import difflib
import re
import unicodedata
from urllib.parse import quote

ANIMATION = 16
MIN_SAME = 0.86


def plain(t):
    """A title down to its letters and digits; what brackets add ('(2013)', the reading of a word) is left out. -> str"""
    t = unicodedata.normalize("NFKC", str(t or "")).lower()
    t = re.sub(r"\([^()]*\)|~|\u301c", " ", t)
    return "".join(ch for ch in t if ch.isalnum())


def same_name(a, b):
    """0..1. Names whose numbers differ are never the same: 'Winter Vacation 2000' and '2001'."""
    a, b = plain(a), plain(b)
    if not a or not b or re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return 0.0
    return 1.0 if a == b else difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def fits(titles, year, episodes, kind, page):
    """How sure this page is the entry's: 0 (it isn't) to 1. page: a TMDB search result; titles: the entry's own names"""
    if ANIMATION not in (page.get("genre_ids") or []):
        return 0.0
    out = str(page.get("release_date") or page.get("first_air_date") or "")[:4]
    if not out.isdigit() or not year:
        return 0.0
    late = abs(int(out) - int(year))
    if late > (1 if kind == "movie" and episodes <= 3 else 0):
        return 0.0             # a special shares the plain name of its show; the year tells them apart
    if kind == "movie" and episodes > 8:
        return 0.0
    names = [page.get(k) for k in ("original_title", "original_name", "title", "name") if page.get(k)]
    best = max((same_name(t, n) for t in titles for n in names), default=0.0)
    return round(best - 0.02 * late, 3) if best >= MIN_SAME else 0.0


def find(titles, year, episodes, ask):
    """titles: the entry's own names, Japanese first; ask(path) -> TMDB's answer. -> [(kind, id)], best first, films and shows"""
    hits = {}
    for t in list(dict.fromkeys(titles))[:4]:
        q = re.sub(r"\s*\((?:\d{4}|TV|OVA|ONA|Web)\)", "", str(t)).strip()
        for kind in ("movie", "tv"):
            for p in (ask(f"/search/{kind}?query={quote(q)}") or {}).get("results") or []:
                s = fits(titles, year, episodes, kind, p)
                if s > hits.get((kind, int(p["id"])), 0):
                    hits[(kind, int(p["id"]))] = s
        if max(hits.values(), default=0) >= 1:
            break
    top = max(hits.values(), default=0)
    return [k for k, s in sorted(hits.items(), key=lambda x: -x[1]) if s >= top - 0.03][:3]
