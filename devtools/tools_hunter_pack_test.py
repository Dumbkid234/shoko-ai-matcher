import time
"""Offline cases for the hunter's 'Sonarr can't number / can't recognise it' rules. Run: python3 tools_hunter_pack_test.py"""
from matcher import hunter

UNMAPPED = ["Unable to identify correct episode(s) using release name and scene mappings"]
UNKNOWN = ["Unknown Series"]
GETTER = {"title": "Getter Robo", "year": 1974, "runtime": 25}
GT = {"title": "Getter Robo", "alt_titles": []}
SID = 7


def pack(title, rej, mapped, gb):
    return {"title": title, "rejections": rej, "mappedSeriesId": mapped, "size": int(gb * 1e9)}


PACKS = [
    # (release, season, season size, regular seasons, expected)
    (pack("[Various Groups] Getter Robo S01 (1973) 1 - 51", UNKNOWN, 0, 14.9), 1, 51, {1, 2, 3, 4}, True),
    (pack("[Various Groups] Getter Robo (1973) 1 - 51", UNMAPPED, SID, 14.9), 1, 51, {1, 2, 3, 4}, True),
    (pack("[Various Groups] Getter Robo S01 (1973) 1 - 51", UNKNOWN, 0, 14.9), 2, 39, {1, 2, 3, 4}, False),   # wrong season
    (pack("Getter Robo Complete", UNKNOWN, 0, 14.9), 1, 51, {1, 2, 3, 4}, False),                              # no season, several seasons
    (pack("Getter Robo Complete", UNKNOWN, 0, 14.9), 1, 51, {1}, True),                                         # one-season show
    (pack("Getter Robo (2004) 1 - 51", UNKNOWN, 0, 14.9), 1, 51, {1}, False),                                   # another year
    (pack("Shin Getter Robo 1 - 13", UNKNOWN, 0, 5.0), 1, 13, {1}, False),                                      # another show
    (pack("Getter Robo 1 - 26", UNKNOWN, 0, 7.0), 1, 51, {1}, False),                                           # half the season
    (pack("Getter Robo S01-S02", UNKNOWN, 0, 20.0), 1, 51, {1, 2}, False),                                      # several seasons
    (pack("Getter Robo Movie Collection", UNKNOWN, 0, 9.0), 1, 51, {1}, False),
    (pack("Getter Robo S01 (1973) 1 - 51", ["Wrong series"], 99, 14.9), 1, 51, {1}, False),
    (pack("Getter Robo [DUAL] [BD 1080p] [Leg: Shin Seiki Animes]", UNKNOWN, 0, 20.0), 1, 51, {1}, False),      # Portuguese subtitles
    (pack("Getter Robo [Dual Audio] [English Subs] [Leg]", UNKNOWN, 0, 20.0), 1, 51, {1}, True),
    (pack("Getter Robo (1973) 1 - 39", UNKNOWN, 0, 10.0), 2, 39, {1, 2}, False),                               # no season named: not S2                    # Sonarr: another show
]


def eps(n_by_season):
    out, a = [], 0
    for sn, n in n_by_season:
        for e in range(1, n + 1):
            a += 1
            out.append({"id": sn * 1000 + e, "seasonNumber": sn, "episodeNumber": e, "absoluteEpisodeNumber": a})
    return out


GREN = {"title": "UFO Robot Grendizer", "year": 1975}
GRT = {"title": "UFO Robot Grendizer", "alt_titles": []}
SINGLES = [
    # (release, season, episodes, expected episode id)
    (pack("[Johnny-englishsubs]_UFO_Robot_Grendizer_31_ S01 [5DF4867F].mkv", UNKNOWN, 0, 0.3), 1, eps([(1, 74)]), 1031),
    (pack("[Johnny-englishsubs]_UFO_Robot_Grendizer_31_[5DF4867F].mkv", UNKNOWN, 0, 0.3), 1, eps([(1, 74)]), 1031),
    (pack("[X] UFO Robot Grendizer 60 [DVD]", UNKNOWN, 0, 0.3), 2, eps([(1, 50), (2, 24)]), 2010),        # absolute number
    (pack("[X] UFO Robot Grendizer 31 S02", UNKNOWN, 0, 0.3), 1, eps([(1, 74)]), None),                    # season tag differs
    (pack("[X] UFO Robot Grendizer 01-04", UNKNOWN, 0, 1.2), 1, eps([(1, 74)]), None),                     # a batch
    (pack("[X] UFO Robot Grendizer vs Mazinger 01", UNKNOWN, 0, 0.3), 1, eps([(1, 74)]), None),            # another title
    (pack("[X] UFO Robot Grendizer 31", ["Custom Formats score"], 12, 0.3), 1, eps([(1, 74)]), None),      # Sonarr knows it
    (pack("[X] UFO Robot Grendizer 31", UNKNOWN, 0, 0.01), 1, eps([(1, 74)]), None),                       # too small to be real
]

FOREIGN = [("Goldorak.S01E70.MULTi.1080p.WEBRip.DD2.0.x265-[BATGirl]", True), ("[DragsterPS] Saint Seiya S01 [1080p] [Multi-Audio] [Multi-Subs]", False),
           ("Macross [DUAL] [BD 1080p] [Leg: Shin Seiki Animes]", True), ("Show.S01.MULTi.1080p.BluRay.x264-ENGLiSH", False),
           ("[Erai-raws] Show - 01 [1080p][Multiple Subtitle]", False), ("Show S01 VOSTFR 1080p", True), ("City.Hunter.the.Movie.Angel.Dust.2023.SUB.1080p.WEB.H264-FW", True), ("[Erai-raws] Show - 01 [1080p][Multi-Sub]-FW", False), ("Show.S01.TRUEFRENCH.720p", True)]

NOT_VIDEO = [('[HorribleSubs] Saki - The Nationals - 13 [1080p] [01/37] - "[HorribleSubs] Saki - The Nationals - 13 [1080p].mkv.001"', "", True),
             ('[CBM] Prison School (Dual Audio) [BD 1080p x265 10bit] [1/5] - "[CBM].Prison.School.-.OAD.-.Mad.Wax.(480p.Subbed).[x265.10bit].[C64100AB].mkv"', "Mad Wax", False),
             ('[DmonHiro] Dr.Stone - Stone Wars (BD, 720p) [1/9] - "00 - Eve Of The Battle.ass"', "Eve of the Battle", True),
             ("Strike.Witches.501st.JOINT.FIGHTER.WING.Take.Off.S01.1080p.JPN.Blu-ray.AVC.LPCM.2.0-NAN0", "", True),
             ("[Project Z Scans, Cornpone Flicks] Mazinger Z - Grandizer vs Great Mazinger (Trailer, Gag Sub)", "Grendizer vs Great Mazinger", True),
             ("[Erai-raws] Given - Uragawa no Sonzai [1080p][Multiple Subtitle][36E2EAA7]", "Uragawa no Sonzai", False),
             ("Slam.Dunk.S00.Bluray.EAC3.2.0.1080p.x265-iVy", "", False),
             ("[hchcsen] Show S01 [BD Remux 1080p AVC FLAC]", "", False),
             ("Show PV 1", "PV Collection", False)]

fail = 0
for t, wanted, want in NOT_VIDEO:
    if hunter._not_a_video(t, wanted) != want:
        fail += 1
        print("FAIL not-video", t)
for t, want in FOREIGN:
    if hunter._foreign_only(t) != want:
        fail += 1
        print("FAIL foreign", t)
for r, sn, size, regular, want in PACKS:
    got = hunter._whole_season_pack(r, SID, sn, size, regular, GETTER, GT)
    if got != want:
        fail += 1
        print("FAIL pack", r["title"], sn, got)
for r, sn, all_eps, want in SINGLES:
    e = hunter._unknown_single(r, sn, all_eps, GREN, GRT)
    got = e["id"] if e else None
    if got != want:
        fail += 1
        print("FAIL single", r["title"], sn, got)
more = 0


def check(name, got, want):
    global fail, more
    more += 1
    if got != want:
        fail += 1
        print("FAIL", name, got)


def files(*names):
    return [{"path": "/d/" + n, "episodes": [{"id": 1}, {"id": 2}]} for n in names]


S2 = {100 + n: {"seasonNumber": 2, "episodeNumber": n} for n in range(1, 13)}
v = files(*[f"Episode {n}.mkv" for n in (4, 9, 6, 7, 3, 12, 8, 5, 2, 1, 10, 11)])
check("bare season", hunter._number_bare_season(v, S2), True)
check("bare season ids", [x["episodes"][0]["id"] for x in v][:6], [104, 109, 106, 107, 103, 112])
check("bare season gap", hunter._number_bare_season(files(*[f"Episode {n}.mkv" for n in range(1, 12)]), S2), False)
check("bare season offset", hunter._number_bare_season(files(*[f"{n}.mkv" for n in range(13, 25)]), S2), False)
check("bare season named", hunter._number_bare_season(files(*[f"Show - {n}.mkv" for n in range(1, 13)]), S2), False)
K = "[Kuzen] Gina Eiyuu Densetsu - Die Neue These - Seiran (Season 2) [BD 1920x1080 HEVC10 AAC] [Dual-Audio]"
G = ["Legend of the Galactic Heroes: Die Neue These", "Ginga Eiyuu Densetsu: Die Neue These"]
check("typo + season", hunter._names_show_and_season(K, G, 2), True)
check("other season", hunter._names_show_and_season(K, G, 3), False)
check("older show", hunter._names_show_and_season("[X] Ginga Eiyuu Densetsu (Season 2) [DVD]", G, 2), False)
check("special by absolute", hunter._covers("[sam] One Punch Man S2 - OVA - 03 [BD 1080p FLAC]", {"seasonNumber": 0, "episodeNumber": 2, "absoluteEpisodeNumber": 3}), False)
check("special by S00", hunter._covers("Show S00E02 1080p", {"seasonNumber": 0, "episodeNumber": 2, "absoluteEpisodeNumber": 3}), True)
check("regular by absolute", hunter._covers("[X] Show - 26 [1080p]", {"seasonNumber": 2, "episodeNumber": 2, "absoluteEpisodeNumber": 26}), True)
check("op collection", bool(hunter._RE_EXTRA_FILE.search("[KaixeRho-mSubs] Blue Comet SPT Layzner OP Collection Disc 1 [D7D909E8]")), True)
check("not op collection", bool(hunter._RE_EXTRA_FILE.search("Show - 05 - The Stamp Collection")), False)
P = "/anime/Saint Seiya (1986) [tvdb-72775]/Saint Seiya (1986) - S%02dE%02d - 089 - X [HDTV-1080p][x264 8bit]-DragsterPS.mkv"
check("misnumbered group", hunter._misnumbered_groups([P % (2, n) for n in range(3, 9)] + [P % (3, 1)]), {"DragsterPS": 2})
check("two copies only", hunter._misnumbered_groups([P % (2, 3), P % (2, 4), P % (2, 4)]), {})
check("arc episode", hunter._numbered_arc_episode("[1 8]. [Moozzi2].Kimetsu.no.Yaiba.Hashira.Geiko.Hen.-.02.(BD.3840x2160).mkv", {"title": "Kimetsu no Yaiba: Hashira Geiko-hen"}), True)
check("the film", hunter._numbered_arc_episode("Kimetsu no Yaiba Hashira Geiko-hen Movie (BD 1080p)", {"title": "Kimetsu no Yaiba: Hashira Geiko-hen"}), False)
check("minutes", [round(hunter._minutes(x)) for x in ("1:43:20", "23:40", "", None)], [103, 24, 0, 0])
# ---- v10.150: missing episodes in any version
_r = lambda t, rej=(), **k: dict({"title": t, "size": 5e9, "rejections": list(rej), "protocol": "usenet", "customFormatScore": 0}, **k)
check("refusals that don't matter", [hunter._any_version_ok(_r("a", x, **k)) for x, k in ((["Runtime of all episodes is 0, unable to validate size until it is available", "96.5 MB is smaller than minimum allowed 225.0 MB (for 45min)"], {"size": 96e6}),
      (["Unknown is not wanted in profile"], {}), (["Not enough seeders: 2. Minimum seeders: 3"], {}), (["Not enough seeders: 0. Minimum seeders: 3"], {}), (["Release is blocklisted"], {}), (["Runtime of all episodes is 0"], {"size": 3e7}))], [True, True, True, False, False, False])
check("a pack may hold what you have", [hunter._any_version_ok(_r("a", ["Existing file on disk is of equal or higher preference: HDTV"]), pack=p) for p in (True, False)], [True, False])
check("one file is no pack", [hunter._one_file(t) for t in ("Hajimari no Boukensha-tachi Legend of Crystania[712x472][EB9BA832].mkv", "Saint Seiya (1986) 001-114 [WEB 720p]", "[trisk] Kodomo no Omocha S01 (Kodocha) (1996) (BD 480p HEVC Opus)", "[G] Show [1A2B3C4D]")], [True, False, False, True])
check("title of the other language in brackets", [hunter._names_exactly(t, {"title": "Kodocha", "alt_titles": ["Kodomo no Omocha"]}) for t in ("[trisk] Kodomo no Omocha S01 (Kodocha) (1996) (BD 480p HEVC Opus)", "Other Show (Kodocha)")], [True, False])
_miss = {n: {"id": 100 + n} for n in (1, 2, 3, 19, 20)}
check("only what a release holds counts as sent", [sorted(hunter._numbers_of([(_r("x", **k), i)], _miss)) for k, i in (({"mappedEpisodeNumbers": [2]}, None), ({"fullSeason": True}, None), ({}, [119, 120, 7]))], [[2], [1, 2, 3, 19, 20], [19, 20]])
_save = {k: getattr(hunter, k) for k in ("_other_anime", "_named_for_another", "_misnumbered", "_pack_score_ok", "_whole_season_pack")}
hunter._other_anime = hunter._named_for_another = hunter._misnumbered = lambda *a, **k: False
hunter._pack_score_ok = lambda *a: True; hunter._whole_season_pack = lambda *a, **k: False
_all = [{"id": 200 + a, "seasonNumber": 1 if a <= 73 else 2, "episodeNumber": a if a <= 73 else a - 73, "absoluteEpisodeNumber": a, "hasFile": a < 34, "monitored": True} for a in range(1, 100)]
_ss = {"title": "Saint Seiya", "alt_titles": []}; _sr = {"id": 5, "year": 1986, "title": "Saint Seiya"}
_bat = _r("Saint Seiya (1986) 001-114 [WEB 720p] [Multi-Audio] [Multi-Subs]", ["Existing file on disk is of equal or higher preference: HDTV"], size=62e9, mappedSeriesId=5, mappedSeasonNumber=1, mappedEpisodeNumbers=[1, 2, 3], seeders=6, protocol="torrent")
_still = {e["episodeNumber"]: e for e in _all if e["seasonNumber"] == 1 and not e["hasFile"]}
_g = lambda r, gb: hunter._gap_pack([r], 5, 1, _still, _all, _sr, _ss, (), None, {id(r)}, gb, lambda *a: True)
_rp = hunter._replaces; hunter._replaces = lambda *a: (lambda r, eps: sum(1 for e in eps if e["hasFile"]))
check("no gap pack over files you have", _g(_bat, 129), None)
hunter._replaces = lambda *a: (lambda r, eps: 0)
check("a whole-show pack for the gaps", [len(_g(_bat, 129)[1]), _g(_bat, 50), _g(dict(_bat, title="Saint Seiya Omega 001-114 [720p]"), 129)], [66, None, None])
hunter._replaces = _rp
_pp = hunter._part_packs([_r("[Project MUSCLE] Kinnikuman Episodes 7-12 (DVD 480p)", mappedSeriesId=5, size=7e9), _r("Kinnikuman - 01-02 [480p]", mappedSeriesId=5, size=1e9), _r("Kinnikuman Nisei 01-04", mappedSeriesId=5)], 1,
                         {n: {"id": n} for n in (1, 2, 7, 8, 9, 10, 11, 12, 13)}, _sr, {"title": "Kinnikuman", "alt_titles": []}, (), set(), 100, lambda *a: True)
check("packs of a stretch", sorted(x for _, i in _pp for x in i), [1, 2, 7, 8, 9, 10, 11, 12])
check("a bare range is the first season", [bool(hunter._part_packs([_r(t, size=5e9)], sn, {n: {"id": n} for n in range(1, 40)}, _sr, {"title": "Getter Robo", "alt_titles": []}, (), set(), 100, lambda *a: True)) for t, sn in
      (("[Various Groups] Getter Robo 1 - 51", 1), ("[Various Groups] Getter Robo 1 - 51", 2), ("Getter Robo S02 1 - 39", 2))], [True, False, True])
for _k, _v in _save.items(): setattr(hunter, _k, _v)
# ---- v10.168: specials that are an anime of their own
from matcher import ova
_o = {"kimi ga nozomu eien next season", "el hazard the magnificent world", "magic knight rayearth ova", "seitokai yakuindomo bleep ova"}
_o = {hunter.parser.norm_title(x) for x in _o}
check("own-name numbers", [ova.numbers(t, _o, n, y) for t, n, y in (
    ("[Lunar] Kimi ga Nozomu Eien Next Season - 03 [DVD][1A2B3C4D].mkv", 4, {2007}), ("[X] Kimi ga Nozomu Eien ~Next Season~ 01-04 (BD 1080p)", 4, {2007}),
    ("El Hazard The Magnificent World S01E05 1080p BluRay x264-GRP", 7, {1995}), ("[A] El Hazard: The Magnificent World (1995) [Batch]", 7, {1995}),
    ("El Hazard The Magnificent World S02E05 1080p", 7, {1995}), ("[A] El Hazard - The Magnificent World 01-13 [DVD]", 7, {1995}),
    ("[A] Magic Knight Rayearth - 02 [DVD]", 3, {1997}), ("[A] Magic Knight Rayearth OVA - 02 [DVD]", 3, {1997}), ("Kimi ga Nozomu Eien - 03", 4, {2007}),
    ("Kimi ga Nozomu Eien Next Season OVA 2 [480p]", 4, {2007}), ("El Hazard The Magnificent World (2020) - 02", 7, {1995}))],
    [(3, 3), (1, 4), (5, 5), (1, 7), None, None, None, (2, 2), None, (2, 2), None])
_v = lambda *n: [{"path": "/d/" + x, "size": 400e6} for x in n]
_gr = {"total": 4, "episodes": {1: 11, 3: 13}}
check("own-name files", [[i for _, i in ova.plan(_v(*f), g, _o)] for f, g in (
    ([f"[L] Kimi ga Nozomu Eien Next Season - 0{n} [DVD].mkv" for n in (1, 2, 3, 4)] + ["[L] Kimi ga Nozomu Eien - NCOP1.mkv"], _gr),
    (["Next Season.mkv"], _gr), (["a.mkv", "b.mkv"], _gr), (["x9f.mkv"], {"total": 1, "episodes": {1: 9}}), (["Show E01.mkv", "Show 1.mkv"], _gr))], [[11, 13], [], [], [9], []])
_q = lambda t, **k: dict({"title": t, "size": 1.6e9, "protocol": "usenet", "downloadUrl": "x"}, **k)
_pk = lambda *r: [(x["title"][:14], n) for x, n in ova.pick(list(r), _o, 4, {1, 2, 3}, 25, {2007}, lambda t: False)]
check("own-name pack before singles", _pk(_q("[S] Kimi ga Nozomu Eien Next Season - 01 [480p]", size=3e8), _q("[P] Kimi ga Nozomu Eien Next Season 01-04 [480p]")), [("[P] Kimi ga No", [1, 2, 3])])
check("own-name single file is no pack", _pk(_q("[S] Kimi ga Nozomu Eien Next Season [1080p]"), _q("Kimi ga Nozomu Eien Next Season [1A2B3C4D].mkv")), [])
check("own-name spelling", [ova._is_own(hunter.parser.norm_title(a), {hunter.parser.norm_title(b)}) for a, b in (("Hoozuki no Reitetsu OVA", "Hozuki no Reitetsu OAD"), ("Shokugeki no Soma OVA", "Shokugeki no Souma OADs"),
    ("Yamamoto Yohko II", "Yamamoto Yohko I"), ("Yozakura Quartet Hana no Uta", "Yozakura Quartet Hoshi no Umi"), ("THE IDOLMSTER SHINY FESTA", "The Idolmaster: Shiny Festa"))], [True, True, False, False, True])
check("no subtitles", [bool(ova._NO_SUBS.search(t)) for t in ("[Moozzi2] Magic Knight Rayearth OVA-03 [DVD]", "Next Season ~ 04 [non!english!subs]", "[project-gxs] Ranma OVA - 06", "[Kulot] Drawing 01")], [True, True, False, False])
check("own-name season with OVAs", _pk(_q("[J] Kimi ga Nozomu Eien Next Season + OVAs [Batch]"), _q("[J] Kimi ga Nozomu Eien Next Season.+.OVA.[Batch]")), [])
from matcher import animedb
_lt = animedb.lookup_title; animedb.lookup_title = lambda t, limit=8: [{"anidb_id": 5}] + ([{"anidb_id": 9}] if t == "Shared Name" else [])
check("own names", [sorted(ova.own_names(5, ["Haikyuu 2014", "Haikyuu 2017", "Haikyuu OVA", "Haikyuu!!", "Shared Name", "OVA"], ["Haikyuu!!", "Haikyuu"], 2014))], [["haikyuu 2017", "haikyuu ova"]])
animedb.lookup_title = _lt
_ns = [{"id": 3, "seasonNumber": 0, "episodeNumber": 3, "title": "The Disciple Who Sucks at Storytelling"}, {"id": 4, "seasonNumber": 0, "episodeNumber": 4, "title": "The Overly-Complicated Ninja"}]
check("number in brackets", [ova.file_number(x, {"ah my goddess ova"}, 5) for x in ("Ah! My Goddess OVA [03] aac ITA ENG JAP sub ITA ENG by Salvo.mkv", "[G] Ah! My Goddess OVA [04v2][1280x720].mkv", "Ah! My Goddess OVA [07].mkv")], [3, 4, None])
_he = [{"seasonNumber": 1, "episodeNumber": 6, "title": "Hellsing VI", "airDate": "2009-07-24", "hasFile": True}, {"seasonNumber": 1, "episodeNumber": 7, "title": "Hellsing VII", "airDate": "2009-12-23", "hasFile": False}]
check("listed twice", [bool(ova.same_regular({"title": t, "airDate": d}, _he + [{"seasonNumber": 2, "episodeNumber": 6, "title": "Here Comes Jurai", "airDate": "1995-09-25", "hasFile": True}], ("Hellsing (2001)", "Hellsing Ultimate"))) for t, d in (("Hellsing Ultimate VI", "2009-07-24"), ("Hellsing Ultimate VII", "2009-12-23"), ("Hellsing Ultimate V", "2009-07-24"), ("Hellsing Ultimate VI", "2012-01-01"), ("The Dawn", "2009-07-24"), ("Hellsing Ultimate VI", None), ("Hellsing Ultimate VI (Extended Cut)", "2009-07-24"), ("Here Comes Jurai 2", "1995-09-25"), ("Here Comes Jurai", "1995-09-25"))], [True, False, False, False, False, False, False, False, True])
check("picture dramas beside the OVAs", [i for _, i in ova.plan(_v("Utawarerumono OVA 2 [BD][958B18EB].mkv", "Utawarerumono OVA 1 [BD].mkv", "Utawarerumono Special - Picture Drama 01 [BD].mkv", "Utawarerumono OVA NCED1 [BD].mkv"), {"total": 3, "episodes": {1: 21, 2: 22, 3: 23}}, {"utawarerumono ova"})], [21, 22])
check("generic OAD number", [ova.numbers(t, {"one punch man ova", "road to hero"}, n, {2015}, {"one punch man ova"}) for t, n in (("[SallySubs].One.Punch.Man-OAD.1.[BD.1080p.FLAC].[36EB1847]", 1), ("[X] One Punch Man OVA [1080p]", 1), ("[X] Road to Hero - 01 [1080p]", 1), ("[X] One Punch Man OVA 2", 3))], [None, (1, 1), (1, 1), (2, 2)])
check("generic names", ova.generic({"one punch man ova", "road to hero"}, ["One-Punch Man"]), {"one punch man ova"})
_b = {hunter.parser.norm_title("Seitokai Yakuindomo Bleep")}
check("numbers beyond the entry", [[i for _, i in ova.plan(_v(*f), g, _b)] for f, g, _ in (
    ([f"Seitokai Yakuindomo Bleep - {n} (DVD 480p).mkv" for n in (14, 15, 16)], {"total": 1, "episodes": {1: 9}}, [13, 26]),
    ([f"Seitokai Yakuindomo Bleep - {n} (DVD 480p).mkv" for n in (15, 16)], {"total": 1, "episodes": {1: 9}}, [13, 26]),
    ([f"Noragami OAD - 0{n} [WEB].mkv" for n in (1, 2, 3, 4)], {"total": 2, "episodes": {1: 5, 2: 6}}, [12]),
    (["Kuro Ouji OVA Part A.mkv", "Kuro Ouji OVA Part B.mkv"], {"total": 1, "episodes": {1: 9}}, [12]))], [[], [], [5, 6], []])
from matcher import arrs, posters, config as _cfg
check("sent names", [arrs.sent_names(x) for x in (arrs.pushed_as("A", "B (2001) [x]"), arrs.pushed_as("A", "A"), None)], [("A", "B (2001) [x]"), ("A", "A"), ("", "")])
check("same upload with mkv behind it", ["[l] Gintama [x264 FLAC] mkv" in hunter._Names(["[l] Gintama [x264 FLAC].mkv"]), hunter._family("[l] Gintama [x264] mkv") == hunter._family("[l] Gintama [x264]")], [True, True])
check("missing first", hunter._missing_first(list("aBcdefGhI"), str.islower), list("acdeBfhG") + ["I"])
_s = {"w": 185, "map": [91.8, 93.6]}
check("fingerprints", [posters._sig_load(posters._sig_pack(_s)), posters._sig_load('{"w": 1}')], [_s, {"w": 1}])
_cfg._ttl_cache.clear(); _cfg.ttl_cached("old", -1, lambda: 1); _cfg._ttl_swept = -1e9; _cfg.ttl_cached("new", 60, lambda: 2)
check("cache forgets", sorted(_cfg._ttl_cache), ["new"])
from matcher import imgsig
_m = [float((x * 7 + y * 13) % 97) for y in range(35) for x in range(24)]
def _slow(v, c, r, x0, y0, x1, y1, gw=12, gh=18):
    o, sx, sy = [], (x1 - x0) / gw, (y1 - y0) / gh
    for gy in range(gh):
        for gx in range(gw):
            t = w = 0.0
            for yy in range(r):
                for xx in range(c):
                    f = max(0, min(y0 + (gy + 1) * sy, yy + 1) - max(y0 + gy * sy, yy)) * max(0, min(x0 + (gx + 1) * sx, xx + 1) - max(x0 + gx * sx, xx))
                    t += v[yy * c + xx] * f; w += f
            o.append(round(t / w, 6))
    return o
check("resample", [[round(x, 6) for x in imgsig._resample(_m, 24, 35, *b)] == _slow(_m, 24, 35, *b) for b in ((0, 0, 24, 35), (0.72, 1.05, 23.28, 32.9))], [True, True])
from matcher import jobs
_ew = jobs._ensure_worker; jobs._ensure_worker = lambda: None
jobs.submit("t", "T", len); jobs.submit("t", "T", len, "forced"); jobs.submit("t", "T", len)
check("a job asked for by hand replaces the waiting one", jobs._pending.pop("t")["args"], ("forced",)); jobs._ensure_worker = _ew
check("only the show's name in common", [hunter.audit._only_show_words(x, y, ["The Disastrous Life of Saiki K.", "Saiki Kusuo no Psi-nan"]) for x, y in (("Saiki Kusuo no Sainan ONA", "Reawakening Saiki Kusuo"), ("Saiki Kusuo Final Arc", "Final Arc"), ("Final Arc", "Final Arc"), ("Beach", "School"))], [True, False, False, False])
from matcher import look, posterpick
_a = {"printed": "", "mark": "none", "same_show": "yes", "live_action": False, "who": "main characters", "clear": True, "score": 8}
check("a look at the poster", [look.passes(dict(_a, **x), p) for x, p in (({}, False), ({"same_show": "no"}, False), ({"mark": "arc or episode"}, False), ({"mark": "season or part"}, False), ({"mark": "season or part"}, True),
    ({"who": "side character"}, False), ({"score": 2}, False), ({"live_action": True}, False), ({"clear": False}, False), ({"mark": "title"}, False))], [True, False, False, False, True, False, False, False, False, True])
check("not even a suggestion", [look.plainly_wrong(dict(_a, **x)) for x in ({}, {"same_show": "no"}, {"who": "side character", "score": 2}, {"mark": "date or advert"}, {"live_action": True})], [False, True, False, True, True])
_n = {"sid": 1, "tv": True, "shows": [46260], "seasons": {("tmdb:46260", 1), ("tmdb:46260", 2)}}; _sh = {"sid": 2, "tv": True, "shows": [31910], "seasons": {("tmdb:31910", 1)}}
_ow = posterpick.owners([_n, _sh]); _pr = lambda c, e, es=(_n, _sh): posterpick.proof(c, {}, e, list(es), _ow, {})
check("one arc is no proof", [_pr({"listed": ("tmdb:46260", 1), "season": "TMDB season 1"}, _n), bool(_pr({"listed": ("tmdb:31910", 1), "season": "TMDB season 1"}, _sh))], [None, True])
check("the show's own poster", [bool(_pr({"show": 46260}, _n)), _pr({"show": 46260}, _sh), _pr({"show": 46260}, _n, (_n, dict(_n, sid=3)))], [True, None, ""])
check("a part's name on it", [look.names_a_part(t, n) for t, n in (("Initial D Fifth Stage", "Initial D"), ("Initial D Fourth Stage", "Initial D: Fourth Stage"), ("D.Gray-man", "D.Gray-man"), ("NARUTO SAISON 3", "Naruto"), ("Volume 8", "Blast of Tempest"), ("Revue Starlight", "Revue Starlight"), ("Party of Partners", "X"))], [True, False, False, True, True, False, False])
check("a stray season", [bool(_pr({"show": 46260}, x, (_n, {"sid": 7, "tv": True, "shows": [46260], "seasons": {("tmdb:46260", 4)}}))) for x in (_n,)], [True])
from matcher import jf_seasons
_sea = [{"Id": i, "SeriesName": "Naruto", "IndexNumber": n, "ProviderIds": {"Shoko Series": p}} for i, n, p in (("a", 1, "193"), ("b", 11, "3105"), ("c", 15, "3105"), ("d", 0, "3105"), ("e", 7, "195"))]
_eps = [{"SeasonId": i, "Path": f"/v/Naruto S01E001 [Shoko Series={x}] [Shoko File=9].mkv"} for i, x in (("a", 193), ("b", 3390), ("c", 3105), ("d", 2976))]
check("seasons with another's name", jf_seasons.stale(_sea, _eps), [("b", "Naruto", 11, 3390)])
check("title beats number", [hunter._titled_as_another("One-Punch.Man.S00E03.The.Overly-Complicated.Ninja.1080p", e, _ns, "One-Punch Man") for e in _ns] + [hunter._titled_as_another("One-Punch.Man.S00E03.1080p", e, _ns, "One-Punch Man") for e in _ns], [True, False, False, False])
check("numbered elsewhere", [hunter._numbered_elsewhere(t, {"episodeNumber": 1, "title": x}) for t, x in (("[MMWEB].Saiki.Kusuo.no.Sainan.-.Shidou.Hen.-.06.[1080p.AVC][Multi-Audio]", "Saiki Kusuo no Sainan ONA"),
    ("[X] Show Lost Memory - 01 [1080p]", "Lost Memory Case"), ("[X] Initial D Battle Stage - 3 [480p]", "Battle Stage 3"), ("[X] Show Lost Memory [1080p]", "Lost Memory Case"), ("Chobits S01Recap 18.5 Minoru And Yuzuki Chat[Virus123][Bluray]", "Minoru and Yuzuki Chat"))], [True, False, False, False, False])
_lt = animedb.lookup_title; animedb.lookup_title = lambda t, limit=8: [{"anidb_id": 9}] if t == "Magi: Sinbad no Bouken (TV)" else []
check("own names (TV)", sorted(ova.own_names(5, ["Magi: Sinbad no Bouken", "Magi: Sinbad no Bouken OVA"], ["Magi"])), ["magi sinbad no bouken ova"])
animedb.lookup_title = _lt
check("sent name", ova.sent_name("[Lunar] Kimi ga Nozomu Eien 1-4 (BDRip 720p)", "Rumbling Hearts", [4, 3]), "[Lunar] Rumbling Hearts - S00E03E04 [BDRip 720p]")
check("only score or quality", [hunter._only_score_or_quality(x, {"customFormatScore": s}) for x, s in (
    (["Custom Formats  have score 0 below Series profile minimum 100", "Unknown is not wanted in profile"], 0), (["Custom Formats AV1 have score -10000 below Series profile minimum 100"], -10000),
    (["Custom Formats  have score 0 below Series profile minimum 100", "Release is blocklisted"], 0), (["English is not wanted in profile language list here and more words than a quality name has"], 0), ([], 0))], [True, False, False, False, False])
from matcher import freeleech
_fh = lambda n, new, q="": [{"date": f"2026-12-2{d}T10:00:0{i % 10}Z", "successful": True, "data": {"queryResults": str(n)}} for d in (1, 2, 3) for i in range(10)] + [{"date": "2026-12-25T17:00:00Z", "successful": True, "data": {"queryResults": str(new), "query": q}}]
check("a tracker that opened", [freeleech.opened(h, "2026-12-25T19:00:00Z", "2026-12-24T19:00:00Z") for h in (_fh(82, 182), _fh(82, 95), _fh(82, 182, "Naruto"), _fh(2, 5), [])], [True, False, False, False, False])
_tl = hunter.audit._sonarr_title_library; hunter.audit._sonarr_title_library = lambda: {}
check("only its videos", freeleech.videos([{"title": "Kinnikuman Season 1 (DVD 480p) [HnG Muscle Subs]", "categories": [{"name": "Anime Series"}]}, {"title": "Kinnikuman Soundtrack [FLAC]", "categories": [{"name": "Soundtrack"}]},
    {"title": "Cowboy Bebop Season 1 (BD 1080p)", "categories": [{"name": "Anime Series"}]}], {"title": "Kinnikuman", "alt_titles": []}), ["Kinnikuman Season 1 (DVD 480p) [HnG Muscle Subs]"])
hunter.audit._sonarr_title_library = _tl; hunter.config.DB_PATH = __import__("tempfile").mkdtemp() + "/f.db"; hunter._ensure_table()
hunter._log("sonarr:fill:1:1", "A S01 (any version)", int(time.time())); hunter._log("sonarr:ova:7", "A: Extra", int(time.time())); hunter._log("sonarr:ep:5", "A S01E01", int(time.time()), "sent")
check("woken", [freeleech.wake(["sonarr:fill:1:1", "sonarr:ep:5"], ["A: "]), [hunter._due(k, int(time.time())) for k in ("sonarr:fill:1:1", "sonarr:ova:7")], hunter._last_hunt("sonarr:ep:5") > 0], [2, [True, True], True])
hunter.db.init_db(); _fs = (freeleech.limited, freeleech._prowlarr, freeleech._gaps); _asked = []
freeleech.limited = lambda: [(29, "B")]; freeleech._gaps = lambda now: [("s1", {"title": "A", "alt_titles": []}, ["sonarr:fill:1:1"], []), ("s2", {"title": "B", "alt_titles": []}, [], [])]
def _fp(path, timeout=60):
    if "history" in path:
        t0 = time.time(); z = lambda a: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0 - a))
        return [{"date": z(90000 + i), "successful": True, "data": {"queryResults": "82"}} for i in range(30)] + [{"date": z(60), "successful": True, "data": {"queryResults": "182"}}]
    _asked.append(path); return []
freeleech._prowlarr = _fp
check("a freeleech is asked once", [freeleech.run(int(time.time()))["asked"], freeleech.run(int(time.time()))["asked"], len(_asked)], [2, 0, 2])
freeleech.limited, freeleech._prowlarr, freeleech._gaps = _fs
_nn = lambda t, own, total=1, years=(): ova.numbers(t, {hunter.parser.norm_title(x) for x in own}, total, years)
check("names with something put in", [_nn("Mahou no Tenshi Creamy Mami: Long Goodbye  Season 1 (BD 1080p) [Inka-Subs]", ["Mahou no Tenshi Creamy Mami: Long Goodbye"], 1, {1985}), _nn("[Inka-Subs] Magical Angel Creamy Mami S01  - The Long Goodbye", ["Magical Angel Creamy Mami: Long Goodbye"]),
    _nn("[M74] Mazinger Z vs. Devilman (BD 720p) [8465C3E3]-Chamele0n", ["Mazinger-Z Vs. Devilman"]), _nn("[X] 1973 Mazinger Z Tai Devilman [BD 1920x804]", ["Mazinger Z Tai Devilman"], 1, {1973}), _nn("Macross Flash Back 2012 (BDRip 1440x1080p x265 HEVC FLAC 2.0)[sxales]", ["Macross Flash Back 2012"], 1, {1987}),
    _nn("[GJ.Y] Demon Slayer (Kimetsu no Yaiba) - Tsuzumi Mansion Arc (B-Global 1920x1080 HEVC AAC MKV) [5043F8FA]", ["Demon Slayer: Kimetsu no Yaiba - Tsuzumi Mansion Arc"]), _nn("Mobile.Suit.Gundam.SEED.Destiny.Special.Edition.IV.The.Cost.of.Freedom.2007.1080p.BluRay.FLAC.2.0.x264-Kitsune", ["Mobile Suit Gundam SEED DESTINY Special Edition IV: The Cost of Freedom"], 1, {2007}),
    _nn("Rurouni Kenshin Season 1 (2012) (BD 1080p)", ["Rurouni Kenshin Seisouhen"]), _nn("Mazinger.Z.Tai.Devilman.1980.720p", ["Mazinger Z Tai Devilman"], 1, {1973})], [(1, 1)] * 7 + [None, None])
check("both sides, one half", [_nn("Baki  Season 1 (2016) | Baki OVA: Most Evil Death Row Convicts Special Anime (WEB 480p) [VON]", ["Baki: Most Evil Death Row Convicts Special Anime", "Baki OVA: Most Evil Death Row Convicts Special Anime"], 1, {2016}), _nn("Ranma \u00bd Super  Season 1 (BD 720p) [GHOST]", ["Ranma 1/2 Super"], 3)], [(1, 1), (1, 3)])
check("the season, not the OVA", [_nn("Assassination Classroom 2013 [S1] [720p] [HEVC x265 10Bit] [Dual-Audio]", ["Assassination Classroom 2013"]), _nn('The Ancient Magus Bride Those Awaiting a Star S01 1080p CR WEB-DL [1/9] - "The.Ancient.Magus.Bride.Those.Awaiting.a.Star.S01E02.Part.2.1080p"', ["The Ancient Magus Bride: Those Awaiting a Star"], 3)], [None, (2, 2)])
_kb = lambda t, gb: [{"title": t, "size": gb * 1e9, "downloadUrl": "x", "seeders": 5, "protocol": "torrent"}]
check("a year's name at a season's size", [len(ova.pick(_kb(t, gb), {"kill me baby 2013"}, 1, {1}, 25, {2013}, lambda t: False)) for t, gb in (("[E-D] Kill Me Baby 2013 S01 [Dual Audio]", 4.4), ("[X] Kill Me Baby 2013 [720p]", 0.5), ("[X] Kill Me Baby 2013 OVA [BD 1080p]", 2.4))], [0, 1, 1])
_lt, _bi = animedb.lookup_title, animedb.by_id
animedb.lookup_title = lambda t, limit=8: [{"anidb_id": 5, "year": 2017}, {"anidb_id": None, "year": 2017 if "Kuma" in t else 2009}] if "(TV)" not in t and " TV" not in t else []; animedb.by_id = lambda **k: {"year": 2017}
check("the same anime twice in the database", ova.own_names(5, ["Futatsu no Kuma", "Mirai Nikki Mono"], ["Sakura"]), {"futatsu no kuma"})
animedb.lookup_title, animedb.by_id = _lt, _bi
check("a heading several specials share", [ova.heading([f"The Endless Odyssey: {x}" for x in "abc"], "Space Pirate Captain Harlock"), ova.heading(["OVA: a", "OVA: b", "OVA: c"], "X"), ova.heading(["The Endless Odyssey: a"], "X")], ["Space Pirate Captain Harlock The Endless Odyssey", None, None])
check("no video", [hunter._not_a_video(x) for x in ("Tokyo Revengers S04E13 1080p UNCENSORED DSNP WEB-DL (Dual-Audio, Multi-Subs).exe", "[WonderhoyRips] Puella Magi Madoka Magica the Movie (2026) [720p CAM V1][H.264]", "[HnG] Kinnikuman 001 (DVD).mkv", "www.site.com")], [True, True, False, False])
_kv = [{"path": "/d/Kinnikuman 087 (DVD).mkv", "episodes": [{"id": 87}]}, {"path": "/d/[\u30a2] \u30ad\u30f3 \u7b2c087\u8a71 (640x480 WMV9).wmv"}, {"path": "/d/[\u30a2] \u30ad\u30f3 \u7b2c136\u8a71 (640x480 WMV9).wmv"}]
hunter._number_some_unread(_kv, {n: {"id": n, "seasonNumber": 1, "episodeNumber": n} for n in (87, 136)})
check("Japanese episode numbers", [[e["id"] for e in v["episodes"]] for v in _kv], [[87], [136]])
_pf = lambda t: tuple(hunter.parser.parse_anime_filename(t).get(k) for k in ("title", "season", "episode"))
check("a season is no episode", [_pf("Uchuu Senkan Yamato 2202: Ai no Senshi-tachi Season 1 (BD 720p) [GHOST]"), _pf("[X] Kaguya-sama Season 3 [BD]"), _pf("[X] Overlord Season 2 - 05 [1080p].mkv")[2], _pf("Naruto Season 3 Episode 12.mkv")[2], _pf("[X] Mob Psycho 100 - 03.mkv")[2],
    hunter._own_title_number("Souten no Ken: Regenesis Season 1 (WEB 720p) [Erai-Raws]"), hunter._own_title_number("Kinnikuman Scramble for the Throne 05 [x265]")],
    [("Uchuu Senkan Yamato 2202: Ai no Senshi-tachi", 1, None), ("Kaguya-sama", 3, None), 5, 12, 3, None, (5, 5)])
_pl = lambda n, files, titles=None: [(i, ova.os.path.basename(v["path"])[:26]) for v, i in ova.plan([{"path": f, "size": 4e8} for f in files], {"total": n, "episodes": {k: k for k in range(1, n + 1)}}, {"seto no hanayome ova", "bakuon"}, titles)]
check("files told apart", [[x[0] for x in _pl(2, ["/d/[Abystoma][Seto no Hanayome][OVA1 - Jin][BDRIP][720P] [F77CE0EF].mkv", "/d/[Abystoma][Seto no Hanayome][OVA2 - Gi][BDRIP][720P] [FD37DEA4].mkv", "/d/Extra/Special/[R] Seto no Hanayome - OVA Gi SP (DVDRip).mkv"])],
    _pl(2, ["/d/Bakuon!!/OVA II.mkv", "/d/Bakuon!!/OVA I.mkv"]), _pl(3, [f"/d/[S] Kenichi OVA - 0{n} (DVD).mkv" for n in (1, 2, 3)] + ["/d/[S] Kenichi OVA 02 - 03 Special (852x480).mkv"])[-1],
    _pl(3, ["/d/The iDOLM@STER - Shiny Festa - Funky Note - Music is a Friend [720p].mkv", "/d/The iDOLM@STER - Shiny Festa - Groovy Tune - Music of Love [720p].mkv", "/d/The iDOLM@STER - Shiny Festa - Honey Sound - Music in the World [720p].mkv"],
        {1: "Shiny Festa Harmonic Score: Music in the World", 2: "Shiny Festa Rhythmic Record: Music is a Friend", 3: "Shiny Festa Melodic Disc: Music of Love"}),
    _pl(2, ["/d/a.mkv", "/d/b.mkv"], {1: "One", 2: "Two"})],
    [[1, 2], [(1, "OVA I.mkv"), (2, "OVA II.mkv")], (3, "[S] Kenichi OVA - 03 (DVD)"), [(1, "The iDOLM@STER - Shiny Fes"), (2, "The iDOLM@STER - Shiny Fes"), (3, "The iDOLM@STER - Shiny Fes")], []])
from matcher import arrs, db as _db, http_pool as _hp
_ar = _hp.arr_req; _hp.arr_req = lambda *a, **k: None
arrs.monitor([901], True); arrs.monitor([902, 903], False)
_hp.arr_req = _ar
with _db.db_conn() as _c:
    check("turned off stays off", [(r[0], bool(r[1])) for r in _c.execute("SELECT episode_id, searched_at FROM specials_log WHERE episode_id IN (901,902,903) ORDER BY 1")], [(902, True), (903, True)])
_dp = "/d/[Hunter] Azur Lane - S00E04E05 [BDRip 480p]/Bonus/RL/[IrizaRaws] Azur Lane Queen's Orders RL (BDRip 1920x1080).mkv"
check("extras in an OVA's place", [ova.is_extra(_dp, ["Special"]), ova.is_extra(_dp, ["Normal"]), ova.is_extra(_dp, []), ova.is_extra("/d/Show OVA/01.mkv", ["Special"]), bool(ova._NO_SUBS.search(_dp)), bool(ova._NO_SUBS.search("[Erai-raws] Show OVA"))], [True, False, False, False, True, False])
_pv = {"crc:7B455E39": 11672, "crc:FF1230AB": 10761}
check("proved files", [ova.proved_other(x, a, _pv) for x, a in (("[Kami Translation] Magi - Sinbad no Bouken - 01 [720p][7B455E39].mkv", 10268), ("[Kami Translation] Magi - Sinbad no Bouken - 01 [720p][7B455E39].mkv", 11672), ("[ZenSub] Seitokai Yakuindomo Bleep OVA  DVD [FF1230AB]", 10810), ("[X] Magi OVA - 01 [AAAAAAAA]", 10268))], [True, False, True, False])
from matcher import audit as _au
check("special named whole", [_au._names_special(r, x) for r, x in (("Room Camp - S00E01 - S01S01 Saunas and Grub and Three-Wheeler Bikes", "Room Camp: Saunas and Grub and Three-Wheeler Bikes"), ("Room Camp - S00E01 - Shizunashi War II", "Room Camp: Saunas and Grub and Three-Wheeler Bikes"), ("Show S00E01", "OVA 1"))], [True, False, False])
with _db.db_conn() as _c:
    _cols = [r[1] for r in _c.execute("PRAGMA table_info(arr_audits)")]
    if _cols:
        _c.execute("INSERT OR REPLACE INTO arr_audits (audit_key, stage, arr_type, title, actual_label, status, severity, target_label, reason) VALUES ('t:1','post_hash','sonarr','S','Shoko ED2K: S (AniDB #10761) | Episode 1 || Pre-import: d/Bleep - 14 [FF1230AB][ZenSub].mkv','remapped','warn','S00E10','r')")
if _cols:
    check("moved files", ["crc:FF1230AB" in hunter._moved_crcs(), ova.proved_files().get("crc:FF1230AB")], [True, 10761])
check("E02 and Reproduction II", [[x[0] for x in _pl(3, [f"/d/New.Fist.of.the.North.Star.E0{n}.{w}.DVD.x264.AC3.5.1.mkv" for n, w in ((3, "When.A.Man.Carries.Sorrow"), (2, "The.Forbidden.Fist"), (1, "The.Cursed.City"))])],
    [(n, f[-4:]) for n, f in _pl(2, [f"/d/Fate_Stay_Night_-_TV_Reproduction_{r}_[3xR-FLsnow][Blu-ray.720p.H264.AAC][{c}].mkv" for r, c in (("II", "E31D8304"), ("I", "119A1DDE"))])] and [x[0] for x in _pl(2, ["/d/F_TV_Reproduction_II_[a].mkv", "/d/F_TV_Reproduction_I_[a].mkv"])]], [[1, 2, 3], [1, 2]])
_hz = [{"eventType": "downloadFolderImported", "data": {"droppedPath": f"/downloads/p/Hoozuki OVA 0{n}.mkv"}} for n in (1, 2)]
_hp.arr_req = lambda *a, **k: {"records": _hz}
check("pack used up", [hunter._all_files_used("X", l) for l in ([{"path": "/downloads/p/Hoozuki OVA 01.mkv"}, {"path": "/downloads/p/Hoozuki OVA 02.mkv"}],
      [{"path": "/downloads/p/Hoozuki OVA 01.mkv"}, {"path": "/downloads/p/Hoozuki OVA 03.mkv"}], [], None)], [True, False, False, False])
_hp.arr_req = _ar
_calls = []
def _lost(app, method, path, **k):
    if method == "DELETE":
        _calls.append(path.split("/queue/")[1]); return {}
    if "/queue?" in path:
        q = lambda i, st, pr, dl: {"id": i, "title": f"T{i}", "status": "completed", "trackedDownloadState": st, "protocol": pr, "downloadId": dl, "added": "2026-01-01T00:00:00Z", "indexer": "X"}
        return {"records": [q(1, "importing", "torrent", "A"), q(2, "importing", "usenet", "B"), q(3, "importing", "usenet", "C"), q(4, "importing", "usenet", "D")]}
    if "/history" in path:
        dl = path.split("downloadId=")[1][0]
        n = {"A": 11, "B": 12, "C": 13}.get(dl)
        return {"records": [{"eventType": "grabbed", "seriesId": 7, "episodeId": n, "episode": {"id": n, "seasonNumber": 0, "monitored": True}}] if n else []}
    if "/episode?" in path:
        return [{"id": 11, "hasFile": True}, {"id": 12, "hasFile": True}, {"id": 13, "hasFile": False}]
    return []
from matcher import config as _cf
_url, _rad = _cf.ANIME_SONARR_URL, _cf.ANIME_RADARR_URL
_cf.ANIME_SONARR_URL, _cf.ANIME_RADARR_URL = "http://x", ""
_hp.arr_req = _lost
hunter.clean_stale_blocked(); _a = list(_calls); _calls.clear()
check("downloads without a series", _a, ["1?removeFromClient=false&blocklist=true&skipRedownload=true", "2?removeFromClient=true&blocklist=false"])
hunter.decide_stalled_queue()
check("lost and still missing", [c for c in _calls if c.startswith(("3", "4"))], ["3?removeFromClient=true&blocklist=true&skipRedownload=true"])
_hp.arr_req = _ar; _cf.ANIME_SONARR_URL, _cf.ANIME_RADARR_URL = _url, _rad
_g13 = [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "hasFile": n == 2} for n in range(1, 51)]
_gp = lambda *f: [(p[-8:-4], e["episodeNumber"]) for p, e in hunter._numbered_after_title(list(f), ["Golgo 13", "Duke Togo"], _g13)]
check("number in the show's name", [_gp("/d/Golgo 13 - 01.mkv", "/d/Golgo 13 - 02.mkv", "/d/[X] Golgo_13_-_13.mkv"), _gp("/d/Golgo 13 - 01.mkv", "/d/Golgo 13.mkv", "/d/Golgo 13 - 03.mkv"),
      _gp("/d/Golgo 13 - 01.mkv", "/d/Golgo 13 - 01v2.mkv", "/d/Golgo 13 - 03.mkv"), hunter._numbered_after_title(["/d/Black Jack - 1.mkv"] * 3, ["Black Jack"], _g13)],
      [[("- 01", 1), ("_-_13"[-4:], 13)], [], [], []])
check("one release that fails is no failed run", hunter._trouble(['THE iDOLM@STER S01 (any version): grab failed: HTTP 409 on http://x: {"message": "Getting'], []), ", 1 didn't work and is tried again: THE iDOLM@STER S01 (any version) (the indexer didn't hand over the release)")
print(f"{len(PACKS) + len(SINGLES) + len(FOREIGN) + len(NOT_VIDEO) + more} cases, failures: {fail}")
