"""Episode-level AniBridge mappings (anibridge/anibridge-mappings) + anime_ids.json fallback + User Overrides."""
import gc
import json
import os
import threading
import time

from . import config, db, http_pool

SCOPE_TO_SHOKO_TYPE = {
    "R": "Episode",
    "S": "Special",
    "O": "Other",
    "C": "Credits",
    "T": "Trailer",
    "P": "Parody",
}
SHOKO_TYPE_TO_SCOPE = {v.lower(): k for k, v in SCOPE_TO_SHOKO_TYPE.items()}


def _parse_src_range(rng_str):
    s = str(rng_str or "").strip()
    if not s:
        return None, None
    if "-" in s:
        a, b = s.split("-", 1)
        if not a.isdigit():
            return None, None
        return int(a), (int(b) if b.isdigit() else None)
    return (int(s), int(s)) if s.isdigit() else (None, None)


def resolve_episode_in_range_dict(ep_num, range_dict):
    """Evaluate AniBridge v3 source->target range mapping (supports offsets, comma segments, and |ratio)."""
    if ep_num is None:
        return []
    ep_num = int(ep_num)
    if not range_dict:
        # Empty dict in AniBridge means 1:1 direct mapping
        return [ep_num]
    for src_k, tgt_v in range_dict.items():
        s_start, s_end = _parse_src_range(src_k)
        if s_start is None or ep_num < s_start or (s_end is not None and ep_num > s_end):
            continue
        tgt_str = str(tgt_v or "").strip()
        if not tgt_str:
            return [ep_num]
        ratio = 1
        if "|" in tgt_str:
            tgt_str, r_part = tgt_str.rsplit("|", 1)
            try:
                ratio = int(r_part)
            except ValueError:
                ratio = 1
        if ratio == 0:
            ratio = 1

        # Expand comma-separated target segments cleanly
        expanded = []
        open_tail_start = None
        for seg in tgt_str.split(","):
            seg = seg.strip()
            if not seg:
                continue
            if "-" in seg:
                a, b = seg.split("-", 1)
                if not a.isdigit():
                    continue
                if b.isdigit():
                    ia, ib = int(a), int(b)
                    if ib >= ia and (ib - ia) <= 2000:
                        expanded.extend(range(ia, ib + 1))
                else:
                    open_tail_start = int(a)
            elif seg.isdigit():
                expanded.append(int(seg))

        idx = ep_num - s_start
        if ratio > 0:
            start_pos = idx * ratio
            if start_pos + ratio <= len(expanded):
                return expanded[start_pos:start_pos + ratio]
            if open_tail_start is not None:
                rem = start_pos - len(expanded)
                return [open_tail_start + rem + k for k in range(ratio)]
            if expanded:
                return [expanded[-1]]
        else:
            step = abs(ratio)
            pos = idx // step
            if pos < len(expanded):
                return [expanded[pos]]
            if open_tail_start is not None:
                return [open_tail_start + (pos - len(expanded))]
    return []


class MappingIndex:
    """Unified AniBridge v3 episode-level graph + Kometa anime_ids.json fallback + user DB overrides."""
    def __init__(self):
        self._lock = threading.Lock()
        self._ab_mtime = 0
        self._ids_mtime = 0
        # AniBridge episode-level indices:
        # fwd_anidb[(prov, id_str, scope_str)] = [(anidb_id, anidb_scope, range_dict), ...]
        self.fwd_anidb = {}
        # rev_tvdb[(anidb_id, anidb_scope)] = [(tvdb_id, season_int, range_dict), ...]
        self.rev_tvdb = {}
        # Series-level fast lookups
        self.by_tvdb, self.by_tmdb_show, self.by_tmdb_movie, self.by_imdb = {}, {}, {}, {}
        self.by_anilist, self.by_mal = {}, {}
        # Compact per-AniDB reverse tuple: aid -> (tvdb_set, tmdb_set, imdb_set, anilist_id)
        self.anidb_meta = {}
        self.anibridge_edges = 0

    def _download_if_stale(self, path, url, min_bytes=20000):
        try:
            stale = (not os.path.exists(path)) or ((time.time() - os.path.getmtime(path)) > 86400)
            if stale:
                raw = http_pool.http_bytes("GET", url, timeout=30)
                if len(raw) > min_bytes:
                    with open(path + ".tmp", "wb") as fh:
                        fh.write(raw)
                    os.replace(path + ".tmp", path)
        except Exception as e:
            print(f"[WARN] Mapping refresh failed ({os.path.basename(path)}): {e}")

    def refresh_if_needed(self):
        with self._lock:
            self._download_if_stale(config.ANIBRIDGE_PATH, config.ANIBRIDGE_URL, min_bytes=50000)
            self._download_if_stale(config.ANIME_IDS_PATH, config.ANIME_IDS_URL, min_bytes=50000)

            ab_m = os.path.getmtime(config.ANIBRIDGE_PATH) if os.path.exists(config.ANIBRIDGE_PATH) else 0
            ids_m = os.path.getmtime(config.ANIME_IDS_PATH) if os.path.exists(config.ANIME_IDS_PATH) else 0
            if ab_m == self._ab_mtime and ids_m == self._ids_mtime and (self.fwd_anidb or self.by_tvdb):
                return

            fwd_anidb, rev_tvdb = {}, {}
            by_tvdb, by_tmdb_show, by_tmdb_movie, by_imdb, by_anilist, by_mal = {}, {}, {}, {}, {}, {}
            meta_tmp = {}  # aid -> [set(tvdb), set(tmdb), set(imdb), anilist_id]
            edges = 0

            def add_series_id(target_map, key_val, aid):
                lst = target_map.setdefault(key_val, [])
                if aid not in lst:
                    lst.append(aid)

            def ensure_meta(aid):
                m = meta_tmp.get(aid)
                if m is None:
                    m = [set(), set(), set(), None]
                    meta_tmp[aid] = m
                return m

            # 1. Load AniBridge v3 episode-level graph
            if os.path.exists(config.ANIBRIDGE_PATH):
                try:
                    with open(config.ANIBRIDGE_PATH, "r", encoding="utf-8") as fh:
                        ab = json.load(fh)
                    for src_desc, targets in ab.items():
                        if not isinstance(targets, dict):
                            continue
                        sp = src_desc.split(":")
                        s_prov, s_id = sp[0], sp[1] if len(sp) > 1 else ""
                        s_scope = sp[2] if len(sp) > 2 else ""

                        if s_prov == "anidb" and s_id.isdigit():
                            aid = int(s_id)
                            am = ensure_meta(aid)
                            for tgt_desc, rng in targets.items():
                                tp = tgt_desc.split(":")
                                t_prov, t_id = tp[0], tp[1] if len(tp) > 1 else ""
                                t_scope = tp[2] if len(tp) > 2 else ""
                                if t_prov == "tvdb_show" and t_id.isdigit():
                                    tv = int(t_id)
                                    am[0].add(str(tv))
                                    add_series_id(by_tvdb, tv, aid)
                                    if t_scope.startswith("s") and t_scope[1:].isdigit():
                                        rev_tvdb.setdefault((aid, s_scope or "R"), []).append((tv, int(t_scope[1:]), rng or {}))
                                        edges += 1
                                elif t_prov == "tmdb_show" and t_id.isdigit():
                                    am[1].add(t_id)
                                    add_series_id(by_tmdb_show, int(t_id), aid)
                                elif t_prov == "tmdb_movie" and t_id.isdigit():
                                    am[1].add(t_id)
                                    add_series_id(by_tmdb_movie, int(t_id), aid)
                                elif t_prov in ("imdb_movie", "imdb_show") and t_id.lower().startswith("tt"):
                                    am[2].add(t_id.lower())
                                    add_series_id(by_imdb, t_id.lower(), aid)
                                elif t_prov == "anilist" and t_id.isdigit():
                                    if am[3] is None:
                                        am[3] = int(t_id)
                                    add_series_id(by_anilist, int(t_id), aid)
                                elif t_prov == "mal" and t_id.isdigit():
                                    add_series_id(by_mal, int(t_id), aid)
                        elif s_prov in ("tvdb_show", "tmdb_show", "tmdb_movie", "imdb_movie", "imdb_show", "anilist", "mal"):
                            for tgt_desc, rng in targets.items():
                                if not tgt_desc.startswith("anidb:"):
                                    continue
                                tp = tgt_desc.split(":")
                                if len(tp) < 2 or not tp[1].isdigit():
                                    continue
                                aid = int(tp[1])
                                ascope = tp[2] if len(tp) > 2 else "R"
                                fwd_anidb.setdefault((s_prov, s_id.lower(), s_scope), []).append((aid, ascope, rng or {}))
                                edges += 1
                                am = ensure_meta(aid)
                                if s_prov == "tvdb_show" and s_id.isdigit():
                                    am[0].add(s_id)
                                    add_series_id(by_tvdb, int(s_id), aid)
                                elif s_prov == "tmdb_show" and s_id.isdigit():
                                    am[1].add(s_id)
                                    add_series_id(by_tmdb_show, int(s_id), aid)
                                elif s_prov == "tmdb_movie" and s_id.isdigit():
                                    am[1].add(s_id)
                                    add_series_id(by_tmdb_movie, int(s_id), aid)
                                elif s_prov in ("imdb_movie", "imdb_show") and s_id.lower().startswith("tt"):
                                    am[2].add(s_id.lower())
                                    add_series_id(by_imdb, s_id.lower(), aid)
                                elif s_prov == "anilist" and s_id.isdigit():
                                    if am[3] is None:
                                        am[3] = int(s_id)
                                    add_series_id(by_anilist, int(s_id), aid)
                                elif s_prov == "mal" and s_id.isdigit():
                                    add_series_id(by_mal, int(s_id), aid)
                    del ab
                except Exception as e:
                    print(f"[WARN] anibridge_mappings parse failed: {e}")

            # 2. Overlay anime_ids.json for any missing series-level links
            if os.path.exists(config.ANIME_IDS_PATH):
                try:
                    with open(config.ANIME_IDS_PATH, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    for anidb_str, entry in data.items():
                        if not anidb_str.isdigit() or not isinstance(entry, dict):
                            continue
                        aid = int(anidb_str)
                        am = ensure_meta(aid)
                        for key, target, m_idx in (("tvdb_id", by_tvdb, 0), ("tmdb_show_id", by_tmdb_show, 1), ("anilist_id", by_anilist, 3), ("mal_id", by_mal, None)):
                            val = entry.get(key)
                            if val and str(val).isdigit():
                                add_series_id(target, int(val), aid)
                                if m_idx in (0, 1):
                                    am[m_idx].add(str(val))
                                elif m_idx == 3 and am[3] is None:
                                    am[3] = int(val)
                        tmov = entry.get("tmdb_movie_id")
                        if tmov:
                            for tok in str(tmov).split(","):
                                if tok.strip().isdigit():
                                    add_series_id(by_tmdb_movie, int(tok.strip()), aid)
                                    am[1].add(tok.strip())
                        imdb = entry.get("imdb_id")
                        if imdb:
                            for tok in str(imdb).split(","):
                                t = tok.strip().lower()
                                if t.startswith("tt"):
                                    add_series_id(by_imdb, t, aid)
                                    am[2].add(t)
                    del data
                except Exception as e:
                    print(f"[WARN] anime_ids.json parse failed: {e}")

            self.fwd_anidb, self.rev_tvdb = fwd_anidb, rev_tvdb
            self.by_tvdb, self.by_tmdb_show, self.by_tmdb_movie = by_tvdb, by_tmdb_show, by_tmdb_movie
            self.by_imdb, self.by_anilist, self.by_mal = by_imdb, by_anilist, by_mal
            self.anidb_meta = {aid: (tuple(m[0]), tuple(m[1]), tuple(m[2]), m[3]) for aid, m in meta_tmp.items()}
            self.anibridge_edges = edges
            self._ab_mtime, self._ids_mtime = ab_m, ids_m
            gc.collect()

    def lookup(self, tvdb_id=None, tmdb_id=None, imdb_id=None, anilist_id=None, mal_id=None, media_type="show"):
        aids, seen = [], set()
        def add_all(lst):
            for x in lst or []:
                if x not in seen:
                    seen.add(x)
                    aids.append(x)
        if anilist_id:
            add_all(self.by_anilist.get(int(anilist_id)))
        if mal_id:
            add_all(self.by_mal.get(int(mal_id)))
        if imdb_id:
            add_all(self.by_imdb.get(str(imdb_id).lower()))
        if tmdb_id:
            if media_type == "movie":
                add_all(self.by_tmdb_movie.get(int(tmdb_id)))
            add_all(self.by_tmdb_show.get(int(tmdb_id)))
        if tvdb_id:
            add_all(self.by_tvdb.get(int(tvdb_id)))
        return aids[:12]

    def resolve_episode(self, tvdb_id=None, tmdb_id=None, imdb_id=None, season=None, episode=None, media_type="show"):
        """Return exact [(anidb_id, shoko_ep_type, [ep_nums], source_label)] using User Overrides first, then AniBridge v3."""
        # 1. Check user DB overrides first
        if season is not None and episode is not None:
            for ov in db.list_overrides():
                if ov["rule_type"] != "map_series" or not ov.get("anidb_id"):
                    continue
                id_match = (tvdb_id and ov.get("tvdb_id") == int(tvdb_id)) or (tmdb_id and ov.get("tmdb_id") == int(tmdb_id))
                if id_match and (ov.get("season") is None or int(ov["season"]) == int(season)):
                    mapped_ep = int(episode) + int(ov.get("ep_offset") or 0)
                    if mapped_ep >= 1:
                        return [(int(ov["anidb_id"]), "Episode", [mapped_ep], "Override+Arr")]

        # 2. Check AniBridge v3 episode-level graph
        queries = []
        if media_type == "movie":
            if tmdb_id:
                queries.append(("tmdb_movie", str(int(tmdb_id)), ""))
            if imdb_id:
                queries.append(("imdb_movie", str(imdb_id).lower(), ""))
            ep_q = 1
        else:
            if season is None or episode is None:
                return []
            sc = f"s{int(season)}"
            if tvdb_id:
                queries.append(("tvdb_show", str(int(tvdb_id)), sc))
            if tmdb_id:
                queries.append(("tmdb_show", str(int(tmdb_id)), sc))
            if imdb_id:
                queries.append(("imdb_show", str(imdb_id).lower(), sc))
            ep_q = int(episode)

        hits, seen = [], set()
        for qkey in queries:
            for aid, ascope, rng in self.fwd_anidb.get(qkey) or []:
                nums = resolve_episode_in_range_dict(ep_q, rng)
                if nums:
                    etype = SCOPE_TO_SHOKO_TYPE.get(ascope, "Episode")
                    sig = (aid, etype, tuple(nums))
                    if sig not in seen:
                        seen.add(sig)
                        hits.append((aid, etype, nums, "AniBridge+Arr"))
            if hits:
                break
        return hits

    def resolve_anidb_to_tvdb(self, anidb_id, shoko_ep_type, ep_num, tvdb_id=None):
        """Reverse lookup: Shoko (anidb_id, ep_type, ep_num) -> [(tvdb_id, season, [ep_nums])]."""
        if not anidb_id or ep_num is None:
            return []
        scope = SHOKO_TYPE_TO_SCOPE.get(str(shoko_ep_type or "episode").lower(), "R")
        out = []
        for tv, season_num, rng in self.rev_tvdb.get((int(anidb_id), scope)) or []:
            if tvdb_id and tv != int(tvdb_id):
                continue
            nums = resolve_episode_in_range_dict(int(ep_num), rng)
            if nums:
                out.append((tv, season_num, nums))
        if not out and scope == SHOKO_TYPE_TO_SCOPE.get("episode", "R"):
            from . import speclinks
            out = speclinks.special_of(anidb_id, ep_num, tvdb_id)
        return out

    def anidb_matches_external(self, anidb_id, tvdb_id=None, tmdb_id=None, imdb_id=None):
        entry = self.anidb_meta.get(int(anidb_id)) if anidb_id else None
        if not entry:
            return None
        tvs, tms, ims, _ = entry
        if tvdb_id and str(tvdb_id) in tvs:
            return True
        if tmdb_id and str(tmdb_id) in tms:
            return True
        if imdb_id and str(imdb_id).lower() in ims:
            return True
        return False

    def anidb_to_anilist(self, anidb_id):
        entry = self.anidb_meta.get(int(anidb_id)) if anidb_id else None
        return entry[3] if entry else None


MAPPINGS = MappingIndex()
