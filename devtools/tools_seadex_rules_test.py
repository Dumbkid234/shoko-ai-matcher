"""SeaDex upgrade decision rules (offline, not shipped)."""
from unittest import mock
from matcher import seadex_upgrade as sx
def R(g, best, dual, sizes, tracker="Nyaa", nyaa="1"):
    return {"group": g, "best": best, "dual": dual, "tracker": tracker, "nyaa": nyaa, "hash": "", "sizes": sizes, "names": [], "tags": []}
def L(sizes, dual=False, known=True):
    return {"files": [{"size": z, "dual": dual, "known": known, "path": ""} for z in sizes], "tvdb": 1, "imdb": None, "slots": set()}
E = lambda *rels, notes="": {"notes": notes, "comparison": "", "incomplete": False, "releases": list(rels)}
cases = [
 ("has Best dual", E(R("A", 1, 1, [10, 11])), L([10, 11], dual=True), "keep"),
 ("has Alt, Best dual exists", E(R("A", 1, 1, [10, 11]), R("B", 0, 0, [20, 21])), L([20, 21]), "upgrade:A"),
 ("lib dub, SeaDex no dub", E(R("A", 1, 0, [10, 11])), L([5, 6], dual=True), "keep"),
 ("lib dub, Alt dub, Best no dub", E(R("A", 1, 0, [10]), R("B", 0, 1, [20])), L([5], dual=True), "upgrade:B"),
 ("lib no dub, Best no dub", E(R("A", 1, 0, [10])), L([5]), "upgrade:A"),
 ("unknown langs, Best no dub", E(R("A", 1, 0, [10])), L([5], known=False), "keep"),
 ("Best only on AB", E(R("A", 1, 1, [10], tracker="AB", nyaa="")), L([5]), "keep"),
 ("same group listed twice", E(R("A", 1, 1, [10]), R("A", 1, 1, [10], tracker="AB")), L([5]), "upgrade:A"),
 ("has Alt dub, Best not dub", E(R("A", 1, 0, [10]), R("B", 0, 1, [20])), L([20], dual=True), "keep"),
 ("empty library", E(R("A", 1, 1, [10])), L([]), "skip"),
]
bad = 0
with mock.patch.object(sx, "_llm_pick", lambda ent, picks, *a: (picks[0], "llm")):
    for name, ent, lib, want in cases:
        a, t, why = sx.decide(ent, lib, name)
        got = a + (":" + t["group"] if a == "upgrade" else "")
        bad += got != want
        print("OK " if got == want else "BAD", name, "->", got, "|", why)
print("failures:", bad)
