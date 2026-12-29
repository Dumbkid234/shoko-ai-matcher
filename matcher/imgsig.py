"""Tiny, stdlib-only image fingerprints: is this big poster the same artwork as that small one?

JPEG: only the DC coefficient of each 8x8 luma block is needed (it is the block's average brightness), so this
decodes the entropy-coded data just far enough to read DC values. That gives a 1/8-scale brightness map.
Progressive JPEGs carry all DC values in their first scan and are read up to there; baseline JPEGs need every
block's AC codes skipped, so keep inputs small (thumbnails: TMDB w185, AniDB ~240px, AniList 'medium').
PNG: zlib + scanline filters (8-bit, non-interlaced).

signature(bytes) -> {"w", "h", "grid"} where grid is a GW x GH brightness map (aspect ignored).
similarity(sig_a, sig_b) -> Pearson correlation in [-1, 1], best over small symmetric/asymmetric crops so a
poster with a slightly different crop or border still matches. Same artwork scores ~0.9+, different art < 0.6.
"""
import functools
import math
import struct
import zlib

_dot = getattr(math, "sumprod", None) or (lambda a, b: sum(x * y for x, y in zip(a, b)))   # Python 3.12+ has it in C

GW, GH = 12, 18          # signature grid (portrait posters)


class ImageError(Exception):
    pass


# --------------------------------------------------------------------------------------------- JPEG
def _build_huff(counts, symbols):
    """Canonical Huffman table -> {(length, code): symbol}."""
    table, code, k = {}, 0, 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            table[(length, code)] = symbols[k]
            code += 1
            k += 1
        code <<= 1
    return table


def _unstuff(data, pos):
    """Entropy-coded bytes from pos up to the next real marker -> (list of chunks split at RSTn, end pos)."""
    chunks, cur, n = [], bytearray(), len(data)
    i = pos
    while i < n:
        b = data[i]
        if b != 0xFF:
            cur.append(b)
            i += 1
            continue
        nxt = data[i + 1] if i + 1 < n else 0xD9
        if nxt == 0x00:
            cur.append(0xFF)
            i += 2
        elif 0xD0 <= nxt <= 0xD7:          # restart marker: new chunk, predictors reset
            chunks.append(bytes(cur))
            cur = bytearray()
            i += 2
        elif nxt == 0xFF:                  # fill byte
            i += 1
        else:
            break
    chunks.append(bytes(cur))
    return chunks, i


class _Bits:
    __slots__ = ("d", "p", "acc", "n")

    def __init__(self, d):
        self.d, self.p, self.acc, self.n = d, 0, 0, 0

    def bit(self):
        if self.n == 0:
            if self.p < len(self.d):
                self.acc = self.d[self.p]
                self.p += 1
            else:
                self.acc = 0          # padding past the end reads as zeros
            self.n = 8
        self.n -= 1
        return (self.acc >> self.n) & 1

    def bits(self, k):
        v = 0
        for _ in range(k):
            v = (v << 1) | self.bit()
        return v

    def huff(self, table):
        code = 0
        for length in range(1, 17):
            code = (code << 1) | self.bit()
            s = table.get((length, code))
            if s is not None:
                return s
        raise ImageError("bad Huffman code")


def _extend(v, t):
    return v - (1 << t) + 1 if t and v < (1 << (t - 1)) else v


def jpeg_dc(data):
    """Block means of every colour component: {'w','h','cols','rows','vals'} for luma (Y) plus 'chroma':
    [(cols, rows, vals) for Cb, Cr] (empty for grayscale). Chroma is usually subsampled (fewer blocks)."""
    if data[:2] != b"\xff\xd8":
        raise ImageError("not a JPEG")
    pos, n = 2, len(data)
    qt, dc_t, ac_t = {}, {}, {}
    frame, restart, progressive = None, 0, False
    grid, comp_y = None, None
    while pos < n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        pos += 2
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xD9:
            break
        seglen = struct.unpack(">H", data[pos:pos + 2])[0]
        seg = data[pos + 2:pos + seglen]
        pos += seglen
        if marker == 0xDB:                                   # DQT
            i = 0
            while i < len(seg):
                pq, tq = seg[i] >> 4, seg[i] & 15
                if pq:
                    qt[tq] = struct.unpack(">H", seg[i + 1:i + 3])[0]
                    i += 129
                else:
                    qt[tq] = seg[i + 1]
                    i += 65
        elif marker in (0xC0, 0xC1, 0xC2):                   # SOF baseline / extended / progressive
            progressive = marker == 0xC2
            if seg[0] != 8:
                raise ImageError("only 8-bit JPEGs")
            h, w, nc = struct.unpack(">HHB", seg[1:6])
            comps = []
            for k in range(nc):
                cid, hv, tq = seg[6 + 3 * k], seg[7 + 3 * k], seg[8 + 3 * k]
                comps.append({"id": cid, "h": hv >> 4, "v": hv & 15, "tq": tq})
            if nc == 4:
                raise ImageError("CMYK JPEG not supported")
            hmax, vmax = max(c["h"] for c in comps), max(c["v"] for c in comps)
            mcux, mcuy = -(-w // (8 * hmax)), -(-h // (8 * vmax))
            for c in comps:
                c["bw"], c["bh"] = mcux * c["h"], mcuy * c["v"]               # padded block grid (interleaved)
                c["cw"] = -(-(-(-w * c["h"] // hmax)) // 8)                    # real blocks (non-interleaved)
                c["ch"] = -(-(-(-h * c["v"] // vmax)) // 8)
                c["pred"] = 0
            frame = {"w": w, "h": h, "comps": comps, "mcux": mcux, "mcuy": mcuy}
            comp_y = comps[0]
            for c in comps:
                c["grid"] = [None] * (c["bw"] * c["bh"])
            grid = comp_y["grid"]
        elif marker in (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            raise ImageError("lossless/arithmetic JPEG not supported")
        elif marker == 0xC4:                                 # DHT
            i = 0
            while i < len(seg):
                tc, th = seg[i] >> 4, seg[i] & 15
                counts = list(seg[i + 1:i + 17])
                total = sum(counts)
                syms = list(seg[i + 17:i + 17 + total])
                (ac_t if tc else dc_t)[th] = _build_huff(counts, syms)
                i += 17 + total
        elif marker == 0xDD:                                 # DRI
            restart = struct.unpack(">H", seg[:2])[0]
        elif marker == 0xDA:                                 # SOS
            if not frame:
                raise ImageError("scan before frame")
            ns = seg[0]
            sc = []
            for k in range(ns):
                cid, t = seg[1 + 2 * k], seg[2 + 2 * k]
                c = next(c for c in frame["comps"] if c["id"] == cid)
                sc.append((c, t >> 4, t & 15))
            ss, se, ahal = seg[1 + 2 * ns], seg[2 + 2 * ns], seg[3 + 2 * ns]
            ah, al = ahal >> 4, ahal & 15
            chunks, pos = _unstuff(data, pos)
            wanted = any(not _done(c) for c, _, _ in sc) and (not progressive or (ss == 0 and ah == 0))
            if wanted:
                _scan(frame, sc, chunks, restart, progressive, ss, se, al, dc_t, ac_t)
                if all(_done(c) for c in frame["comps"]):
                    break   # every DC value known: the rest of the file isn't needed
    if not frame or grid is None:
        raise ImageError("no image data")
    def means(c):
        q0 = qt.get(c["tq"]) or 1
        return [128.0 + (c["grid"][by * c["bw"] + bx] or 0) * q0 / 8.0 for by in range(c["ch"]) for bx in range(c["cw"])]
    chroma = [(c["cw"], c["ch"], means(c)) for c in frame["comps"][1:3] if _done(c)] if len(frame["comps"]) == 3 else []
    return {"w": frame["w"], "h": frame["h"], "cols": comp_y["cw"], "rows": comp_y["ch"], "vals": means(comp_y), "chroma": chroma}


def _done(c):
    g = c["grid"]
    return all(g[by * c["bw"] + bx] is not None for by in range(c["ch"]) for bx in range(c["cw"]))


def _scan(frame, sc, chunks, restart, progressive, ss, se, al, dc_t, ac_t):
    """Decode DC of every block in this scan (AC codes are skipped)."""
    interleaved = len(sc) > 1
    for c, _, _ in sc:
        c["pred"] = 0
    if interleaved:
        units = [(mx, my) for my in range(frame["mcuy"]) for mx in range(frame["mcux"])]
    else:
        c = sc[0][0]
        units = [(bx, by) for by in range(c["ch"]) for bx in range(c["cw"])]
    per_chunk = restart or len(units)
    for ci, chunk in enumerate(chunks):
        start = ci * per_chunk
        if start >= len(units):
            break
        bits = _Bits(chunk)
        for c, _, _ in sc:
            c["pred"] = 0
        try:
            for u in units[start:start + per_chunk]:
                if interleaved:
                    mx, my = u
                    for c, td, ta in sc:
                        for v in range(c["v"]):
                            for h in range(c["h"]):
                                dc = _block(bits, c, td, ta, progressive, se, al, dc_t, ac_t)
                                c["grid"][(my * c["v"] + v) * c["bw"] + mx * c["h"] + h] = dc
                else:
                    bx, by = u
                    c, td, ta = sc[0]
                    dc = _block(bits, c, td, ta, progressive, se, al, dc_t, ac_t)
                    c["grid"][by * c["bw"] + bx] = dc
        except (ImageError, KeyError, IndexError):
            continue   # damaged chunk: keep what was read


def _block(bits, c, td, ta, progressive, se, al, dc_t, ac_t):
    t = bits.huff(dc_t[td])
    diff = _extend(bits.bits(t), t) if t else 0
    c["pred"] += diff
    if not progressive:       # baseline: skip the 63 AC coefficients
        table, k = ac_t[ta], 1
        while k < 64:
            rs = bits.huff(table)
            r, s = rs >> 4, rs & 15
            if s == 0:
                if r == 15:
                    k += 16
                    continue
                break
            k += r
            bits.bits(s)
            k += 1
        return c["pred"]
    return c["pred"] << al


# ---------------------------------------------------------------------------------------------- PNG
def png_luma(data, max_side=96):
    """-> (width, height, cols, rows, values): brightness on a grid of at most max_side cells per side."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageError("not a PNG")
    pos, idat, plte = 8, bytearray(), None
    w = h = depth = ctype = inter = None
    while pos < len(data):
        ln, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype, _, _, inter = struct.unpack(">IIBBBBB", body)
        elif typ == b"PLTE":
            plte = body
        elif typ == b"IDAT":
            idat += body
        elif typ == b"IEND":
            break
    if depth != 8 or inter:
        raise ImageError("only 8-bit non-interlaced PNGs")
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if not ch:
        raise ImageError("unknown PNG colour type")
    raw = zlib.decompress(bytes(idat))
    stride = w * ch
    step = max(1, max(w, h) // max_side)
    cols, rows = -(-w // step), -(-h // step)
    acc = [0.0] * (cols * rows)
    acb = [0.0] * (cols * rows)
    acr = [0.0] * (cols * rows)
    cnt = [0] * (cols * rows)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        f = raw[p]
        line = bytearray(raw[p + 1:p + 1 + stride])
        p += 1 + stride
        if f == 1:
            for i in range(ch, stride):
                line[i] = (line[i] + line[i - ch]) & 255
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                line[i] = (line[i] + ((line[i - ch] if i >= ch else 0) + prev[i]) // 2) & 255
        elif f == 4:
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                b, cc = prev[i], (prev[i - ch] if i >= ch else 0)
                pa, pb, pc = abs(b - cc), abs(a - cc), abs(a + b - 2 * cc)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else (b if pb <= pc else cc))) & 255
        prev = line
        if y % step:
            continue
        ry = y // step
        for x in range(0, w, step):
            i = x * ch
            if ctype == 3:
                k = line[i] * 3
                r, g, b = plte[k], plte[k + 1], plte[k + 2]
            elif ch >= 3:
                r, g, b = line[i], line[i + 1], line[i + 2]
            else:
                r = g = b = line[i]
            j = ry * cols + x // step
            acc[j] += 0.299 * r + 0.587 * g + 0.114 * b
            acb[j] += 128 - 0.168736 * r - 0.331264 * g + 0.5 * b      # JPEG's YCbCr, so both formats compare alike
            acr[j] += 128 + 0.5 * r - 0.418688 * g - 0.081312 * b
            cnt[j] += 1
    avg = lambda a: [x / c if c else 0.0 for x, c in zip(a, cnt)]
    png_luma.chroma = [(cols, rows, avg(acb)), (cols, rows, avg(acr))] if ctype in (2, 3, 6) else []
    return w, h, cols, rows, avg(acc)


# ------------------------------------------------------------------------------------- fingerprints
@functools.lru_cache(maxsize=4096)
def _cells(cols, rows, x0, y0, x1, y1, gw, gh):
    """Which map values make up each grid cell, and with what weight: the same for every picture of this shape"""
    out = []
    sx, sy = (x1 - x0) / gw, (y1 - y0) / gh
    for gy in range(gh):
        ya, yb = y0 + gy * sy, y0 + (gy + 1) * sy
        for gx in range(gw):
            xa, xb = x0 + gx * sx, x0 + (gx + 1) * sx
            idx, wts = [], []
            for yy in range(int(ya), min(rows, int(-(-yb // 1)))):
                fy = min(yb, yy + 1) - max(ya, yy)
                if fy <= 0:
                    continue
                for xx in range(int(xa), min(cols, int(-(-xb // 1)))):
                    fx = min(xb, xx + 1) - max(xa, xx)
                    if fx > 0:
                        idx.append(yy * cols + xx)
                        wts.append(fx * fy)
            tot = sum(wts)
            out.append((tuple(idx), tuple(w / tot for w in wts) if tot else ()))
    return out


def _resample(vals, cols, rows, x0, y0, x1, y1, gw=GW, gh=GH):
    """Area-average the (cols x rows) map, cropped to [x0,x1) x [y0,y1) in cell units, onto gw x gh."""
    return [_dot([vals[i] for i in idx], wts) if idx else 0.0 for idx, wts in _cells(cols, rows, x0, y0, x1, y1, gw, gh)]


def _gif_lzw(data, min_code, npix):
    """GIF LZW decoder: palette indices of one frame (at most npix of them)."""
    clear, end = 1 << min_code, (1 << min_code) + 1
    size = min_code + 1
    table = [bytes([i]) for i in range(clear)] + [b"", b""]
    out = bytearray()
    prev = None
    bits = nbits = 0
    for byte in data:
        bits |= byte << nbits
        nbits += 8
        while nbits >= size:
            code = bits & ((1 << size) - 1)
            bits >>= size
            nbits -= size
            if code == clear:
                size, table, prev = min_code + 1, table[:clear + 2], None
                continue
            if code == end:
                return out
            if code < len(table):
                entry = table[code]
                if prev is not None:
                    table.append(prev + entry[:1])
            elif prev is not None and code == len(table):
                entry = prev + prev[:1]
                table.append(entry)
            else:
                raise ImageError("corrupt GIF data")
            out += entry
            if len(out) >= npix:
                return out
            prev = entry
            if len(table) == (1 << size) and size < 12:
                size += 1
    return out


def gif_luma(data, max_side=96):
    """-> (width, height, cols, rows, values) of the first GIF frame, like png_luma (AniDB still serves some posters
    as GIF); also sets gif_luma.chroma."""
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ImageError("not a GIF")
    w, h, flags = struct.unpack("<HHB", data[6:11])
    pos = 13
    gct = None
    if flags & 0x80:
        n = 3 * (2 << (flags & 7))
        gct, pos = data[pos:pos + n], pos + n
    while pos < len(data):
        b = data[pos]
        if b == 0x21:                                    # extension: skip its sub-blocks
            pos += 2
            while pos < len(data) and data[pos]:
                pos += data[pos] + 1
            pos += 1
        elif b == 0x2C:                                  # image descriptor
            ix, iy, iw, ih, f2 = struct.unpack("<HHHHB", data[pos + 1:pos + 10])
            pos += 10
            pal = gct
            if f2 & 0x80:
                n = 3 * (2 << (f2 & 7))
                pal, pos = data[pos:pos + n], pos + n
            if pal is None:
                raise ImageError("GIF without a palette")
            min_code = data[pos]
            pos += 1
            lzw = bytearray()
            while pos < len(data) and data[pos]:
                lzw += data[pos + 1:pos + 1 + data[pos]]
                pos += data[pos] + 1
            idx = _gif_lzw(bytes(lzw), min_code, iw * ih)
            if f2 & 0x40:                                # interlaced rows: 0,8,16.. then 4,12.. then 2,6.. then 1,3..
                order = [y for st, sp in ((0, 8), (4, 8), (2, 4), (1, 2)) for y in range(st, ih, sp)]
                rows_ = {y: k for k, y in enumerate(order)}
            else:
                rows_ = None
            step = max(1, max(w, h) // max_side)
            cols, rows = -(-w // step), -(-h // step)
            acc, acb, acr, cnt = ([0.0] * (cols * rows) for _ in range(4))
            for y in range(0, ih, 1):
                yy = iy + y
                if yy % step:
                    continue
                src = (rows_[y] if rows_ else y) * iw
                for x in range(0, iw, 1):
                    xx = ix + x
                    if xx % step or src + x >= len(idx):
                        continue
                    k = idx[src + x] * 3
                    if k + 2 >= len(pal):
                        continue
                    r, g, bb = pal[k], pal[k + 1], pal[k + 2]
                    j = (yy // step) * cols + xx // step
                    if j >= len(acc):
                        continue
                    acc[j] += 0.299 * r + 0.587 * g + 0.114 * bb
                    acb[j] += 128 - 0.168736 * r - 0.331264 * g + 0.5 * bb
                    acr[j] += 128 + 0.5 * r - 0.418688 * g - 0.081312 * bb
                    cnt[j] += 1
            avg = lambda a: [v / c if c else 0.0 for v, c in zip(a, cnt)]
            gif_luma.chroma = [(cols, rows, avg(acb)), (cols, rows, avg(acr))]
            return w, h, cols, rows, avg(acc)
        else:
            break
    raise ImageError("GIF without an image")


def decode_map(data):
    """-> dict(w, h, cols, rows, vals, chroma=[(cols, rows, vals) for Cb, Cr])."""
    if data[:2] == b"\xff\xd8":
        return jpeg_dc(data)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h, cols, rows, vals = png_luma(data)
        return {"w": w, "h": h, "cols": cols, "rows": rows, "vals": vals, "chroma": getattr(png_luma, "chroma", [])}
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h, cols, rows, vals = gif_luma(data)
        return {"w": w, "h": h, "cols": cols, "rows": rows, "vals": vals, "chroma": getattr(gif_luma, "chroma", [])}
    raise ImageError("unsupported image format (JPEG/PNG/GIF only)")


def _shrink(cols, rows, vals, mc=48, mr=72):
    if cols * rows > mc * mr:
        return mc, mr, _resample(vals, cols, rows, 0, 0, cols, rows, mc, mr)
    return cols, rows, vals


def signature(data):
    """Brightness map (+ colour maps) of an image (bytes), kept small enough to store."""
    d = decode_map(data)
    cols, rows, vals = _shrink(d["cols"], d["rows"], d["vals"])
    sig = {"w": d["w"], "h": d["h"], "cols": cols, "rows": rows, "map": [round(v, 1) for v in vals]}
    if len(d.get("chroma") or []) == 2:
        sig["chroma"] = []
        for cc, cr, cv in d["chroma"]:
            cc, cr, cv = _shrink(cc, cr, cv, 24, 36)
            sig["chroma"].append({"cols": cc, "rows": cr, "map": [round(v, 1) for v in cv]})
    return sig


def _z(v):
    n = len(v)
    m = sum(v) / n
    var = sum((x - m) ** 2 for x in v) / n
    sd = var ** 0.5
    return [(x - m) / sd for x in v] if sd > 1e-6 else None


_CROPS = (0.0, 0.03, 0.06, 0.1)
COLOUR_MIN_SD = 4.0      # a colour channel this flat (near-greyscale poster) says nothing: skip the colour check
COLOUR_MIN_CORR = 0.55   # same artwork keeps its colour layout; below this the colours differ
COLOUR_FAIL_CAP = 0.70   # ...and the match is capped under the review threshold


def _params():
    out = []
    for cx in _CROPS[:3]:
        for top in _CROPS:
            for bot in _CROPS:
                if top + bot <= 0.16:
                    out.append((cx, top, bot))
    return out


_PARAMS = _params()


def _crop(m, p, gw=GW, gh=GH):
    cx, top, bot = p
    cols, rows = m["cols"], m["rows"]
    return _resample(m["map"], cols, rows, cols * cx, rows * top, cols * (1 - cx), rows * (1 - bot), gw, gh)


def _variants(s):
    """{crop params: z-scored grid} under small crops (left=right, top, bottom fractions)."""
    out = {}
    for p in _PARAMS:
        z = _z(_crop(s, p))
        if z:
            out[p] = z
    return out


def _sd(g):
    m = sum(g) / len(g)
    return (sum((x - m) ** 2 for x in g) / len(g)) ** 0.5


def _colour(a, b, pa, pb):
    """Colour agreement at the crops that matched best -> (corr or None, why or None).
    A colourful poster vs a greyscale/sepia copy is a mismatch; two near-greyscale posters can't be judged (None)."""
    ca, cb = a.get("chroma"), b.get("chroma")
    if not ca and not cb:
        return None, None
    grids_a = [_crop(m, pa, 6, 9) for m in (ca or [])]
    grids_b = [_crop(m, pb, 6, 9) for m in (cb or [])]
    vivid = lambda gs: (sum(_sd(g) for g in gs) / len(gs)) if gs else 0.0   # spread of colour across the poster
    va, vb = vivid(grids_a), vivid(grids_b)
    hi, lo = max(va, vb), min(va, vb)
    if hi >= 2 * COLOUR_MIN_SD and lo < hi / 3:
        return -1.0, "one is in colour, the other is greyscale/monochrome"
    vals = []
    for ga, gb in zip(grids_a, grids_b):
        if _sd(ga) < COLOUR_MIN_SD or _sd(gb) < COLOUR_MIN_SD:
            continue
        za, zb = _z(ga), _z(gb)
        if za and zb:
            vals.append(sum(x * y for x, y in zip(za, zb)) / len(za))
    if not vals:
        return None, None
    c = round(sum(vals) / len(vals), 3)
    return c, (None if c >= COLOUR_MIN_CORR else "the colours differ")


def _whole(m):
    """The whole picture on the grid, worked out once per picture: one poster is compared with hundreds"""
    if "_whole" not in m:
        m["_whole"] = _z(_resample(m["map"], m["cols"], m["rows"], 0, 0, m["cols"], m["rows"]))
    return m["_whole"]


def compare(a, b):
    """-> (score, details). Score = best brightness correlation over small crops of either image; if both posters
    are colourful and their colour layout disagrees, the score is capped below the review threshold."""
    za, zb = _whole(a), _whole(b)
    if not za or not zb:
        return 0.0, {"luma": 0.0}
    quick = _dot(za, zb) / len(za)
    if quick < 0.4:
        return round(quick, 3), {"luma": round(quick, 3)}   # clearly different artwork: skip the crop search
    va, vb = a.get("_v") or _variants(a), b.get("_v") or _variants(b)
    a["_v"], b["_v"] = va, vb   # reuse crop variants when the same image is compared again
    if not va or not vb:
        return 0.0, {"luma": 0.0}
    n = len(za)
    best, bp = -1.0, (None, None)
    for pa, p in va.items():
        for pb, q in vb.items():
            v = _dot(p, q)
            if v > best:
                best, bp = v, (pa, pb)
    luma = round(best / n, 3)
    col, why = _colour(a, b, *bp)
    score = luma if not why else min(luma, COLOUR_FAIL_CAP)
    trim = _trimmed(va[bp[0]], vb[bp[1]])
    return round(score, 3), {"luma": luma, "colour": col, "trim": trim, **({"colour_mismatch": why} if why else {})}


TRIM_FRAC = 0.25   # share of grid cells left out by the trimmed comparison


def _trimmed(p, q, frac=TRIM_FRAC):
    """Correlation over the cells where the two posters agree best, the worst quarter left out: a title logo, a
    banner of credits or a corner badge covers part of one copy, the artwork underneath is the same. The same
    artwork keeps ~0.95+ here; different artwork that happens to share a layout doesn't get past ~0.8, because
    most of its cells disagree, not a band of them. -> float"""
    if not p or not q or len(p) != len(q):
        return 0.0
    d = sorted(range(len(p)), key=lambda i: (p[i] - q[i]) ** 2)
    keep = d[: max(8, int(len(d) * (1 - frac)))]
    zp, zq = _z([p[i] for i in keep]), _z([q[i] for i in keep])
    if not zp or not zq:
        return 0.0
    return round(_dot(zp, zq) / len(keep), 3)



FLAT, EDGE = 5.0, 14.0     # brightness steps of 255: a band this even is empty; a picture that starts beyond it is this different


def flaw(sig):
    """What is wrong with a picture as a poster -> 'a band' (a wide picture padded to poster shape, a stripe at the side),
    'nearly empty' (a logo on a plain ground), or ''. A figure on a white ground has soft, broken edges and passes."""
    m, cols, rows = sig["map"], sig["cols"], sig["rows"]
    lines_h = [m[r * cols:(r + 1) * cols] for r in range(rows)]
    lines_v = [m[c::cols] for c in range(cols)]
    for lines, least in ((lines_h, 0.12), (lines_v, 0.10)):
        n = len(lines)
        for order in (lines, lines[::-1]):
            base = sum(order[0]) / len(order[0])
            k = 0
            while k < n and max(abs(v - base) for v in order[k]) <= FLAT:
                k += 1
            if not least <= k / n < 0.6 or k + 1 >= n:
                continue
            step = [max(abs(a - base), abs(b - base)) for a, b in zip(order[k], order[k + 1])]
            if sum(v > EDGE for v in step) >= 0.85 * len(step):
                return "a band"
    top = max(range(0, 256, 4), key=lambda b: sum(b <= v < b + 8 for v in m))
    return "nearly empty" if sum(top - 4 <= v < top + 12 for v in m) >= 0.72 * len(m) else ""
