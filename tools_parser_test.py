"""Filename parser test suite (not shipped). Each case: filename -> expected fields (only the keys given are checked).

Run: python3 tools_parser_test.py   (exit code 1 on failures)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import importlib.util

spec = importlib.util.spec_from_file_location("parser", os.path.join(os.path.dirname(os.path.abspath(__file__)), "matcher", "parser.py"))
parser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(parser)

E = "episode"
CASES = [
    # --- fansub style
    ("[SubsPlease] Sousou no Frieren - 28 (1080p) [ABCD1234].mkv", {E: 28, "group": "SubsPlease", "crc32": "ABCD1234", "resolution": "1080p", "title": "Sousou no Frieren"}),
    ("[Erai-raws] Kusuriya no Hitorigoto - 12 [1080p][Multiple Subtitle][0F1E2D3C].mkv", {E: 12, "group": "Erai-raws"}),
    ("[HorribleSubs] One Piece - 1001 [720p].mkv", {E: 1001, "title": "One Piece"}),
    ("[Judas] 86 - 05 [1080p][HEVC x265 10bit].mkv", {E: 5, "title": "86"}),
    ("[Judas] Mob Psycho 100 III - 03.mkv", {E: 3, "title": "Mob Psycho 100 III"}),
    # '25.1280x720' must not read as audio '5.1' (One Outs: parsed as episode 2)
    ("[B2E].ONE.OUTS-25.1280x720.x264.[80B3A247].mkv", {E: 25}),
    ("[Group] Show - 05 [AAC 5.1][1080p].mkv", {E: 5}),
    ("[SubsPlease] Re Zero kara Hajimeru Isekai Seikatsu - 25v2 (1080p).mkv", {E: 25, "version": 2}),
    ("[Group] Steins;Gate 0 - 23.5 [BD 1080p].mkv", {E: 23}),
    ("[Group] Mushoku Tensei S2 - 07 [1080p].mkv", {E: 7, "season": 2}),
    ("[Group] Shingeki no Kyojin The Final Season - 16 (1080p).mkv", {E: 16}),
    ("[Group] Title - Episode 07 [1080p].mkv", {E: 7}),
    ("[Group] Title Ep07 [1080p].mkv", {E: 7}),
    ("[Group] Title - #07 [1080p].mkv", {E: 7}),
    ("[Group] Title - 01-12 [BD 1080p] (Batch)", {E: 1, "ep_end": 12}),
    ("[Group] Title - 01 ~ 13 [1080p].mkv", {E: 1, "ep_end": 13}),
    ("[Group] Title (2019) - 03 [1080p].mkv", {E: 3}),
    ("[Group] Title 2nd Season - 05 [720p].mkv", {E: 5}),
    ("[Group] Title - 1080 [1080p].mkv", {E: 1080}),                       # One Piece era: a 4-digit episode that looks like a resolution
    ("[Group] Title - 05 (BD 1920x1080 x265 FLAC).mkv", {E: 5}),
    ("[Group] Title - 12 END [1080p].mkv", {E: 12}),
    ("[Group] Title - 07 [1080p][Dual Audio].mkv", {E: 7, "dual_audio": True}),
    ("[Group] Title - OVA 2 [1080p].mkv", {"is_ova": True}),
    ("[Group] Title - NCOP1 [1080p].mkv", {"is_junk": True}),
    ("[Group] Title - 12 [BDRip 1080p].mkv", {E: 12, "is_bluray": True}),
    ("Title_-_07_[720p].mkv", {E: 7}),
    ("Title.-.07.[720p].mkv", {E: 7}),
    # --- scene / western style
    ("Title.S01E05.1080p.WEB.H264-GROUP.mkv", {E: 5, "season": 1, "group": "GROUP"}),
    ("Title.S02E10v2.1080p.WEB.mkv", {E: 10, "season": 2, "version": 2}),
    ("Title - S01E01-E02 - Pilot.mkv", {E: 1, "season": 1, "ep_end": 2}),
    ("Title 2x11 720p.mkv", {E: 11, "season": 2}),
    ("Title S3 - 07 [1080p].mkv", {E: 7, "season": 3}),
    ("Title - S01E12 - 012 - TBA [CR][WEBDL-1080p][EAC3 2.0][JA+EN][h264 8bit]-AnoZu.mkv", {E: 12, "season": 1, "absolute": 12}),
    ("Title (2005) - S01E12 - 017 - The Final Battle [Bluray-1080p][AC3 5.1][EN+JA][AV1 10bit]-T1GGR.mkv", {E: 12, "absolute": 17}),
    ("One Piece (1999) - S22E01 - 1086 - Title [WEBDL-1080p].mkv", {E: 1, "season": 22, "absolute": 1086}),
    ("Title (2024) - S00E04 - Special [WEBDL-1080p].mkv", {E: 4, "season": 0}),
    # --- numeric titles that must not be read as the episode
    ("[Group] 3-gatsu no Lion - 22 [1080p].mkv", {E: 22}),
    ("[Group] Mob Psycho 100 - 12 [1080p].mkv", {E: 12}),
    ("[Group] Kaguya-sama - 03 [1080p].mkv", {E: 3}),
    ("[Group] 22-7 - 04 [1080p].mkv", {E: 4}),
    ("[Group] Hunter x Hunter (2011) - 148 [1080p].mkv", {E: 148}),
    ("[Group] Gintama - 201 [480p].mkv", {E: 201}),
    ("[Group] Lupin III Part 6 - 05 [1080p].mkv", {E: 5}),
    ("[Group] Code Geass R2 - 25 [1080p].mkv", {E: 25}),
    ("[Group] Title 2 - 08 [1080p].mkv", {E: 8}),
    # --- movies (no episode)
    ("[Group] Kimi no Na wa (2016) [BD 1080p].mkv", {E: None}),
    ("Title (2019) [imdbid-tt13353502] - [WEBDL-1080p][AAC 2.0][JA][8bit][x264]-URANiME.mkv", {E: None}),
]


def main():
    fails = 0
    for name, want in CASES:
        got = parser.parse_anime_filename(name)
        bad = {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}
        if bad:
            fails += 1
            print(f"FAIL {name}\n     " + ", ".join(f"{k}: got {g!r} want {w!r}" for k, (g, w) in bad.items()))
    print(f"{len(CASES) - fails}/{len(CASES)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
