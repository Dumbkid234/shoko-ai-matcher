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
import struct
import zlib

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


def jpeg_luma_dc(data):
    """-> (width, height, cols, rows, block means) for the first (luma) component."""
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
            grid = [None] * (comp_y["bw"] * comp_y["bh"])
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
            wanted = any(c is comp_y for c, _, _ in sc) and (not progressive or (ss == 0 and ah == 0))
            if wanted:
                _scan(frame, sc, chunks, restart, progressive, ss, se, al, dc_t, ac_t, grid, comp_y)
                if all(v is not None for v in _real(grid, comp_y)):
                    break   # every luma DC known: the rest of the file isn't needed
    if not frame or grid is None:
        raise ImageError("no image data")
    q0 = (qt.get(comp_y["tq"]) or 1)
    vals = []
    for by in range(comp_y["ch"]):
        for bx in range(comp_y["cw"]):
            v = grid[by * comp_y["bw"] + bx]
            vals.append(128.0 + (v or 0) * q0 / 8.0)
    return frame["w"], frame["h"], comp_y["cw"], comp_y["ch"], vals


def _real(grid, c):
    return (grid[by * c["bw"] + bx] for by in range(c["ch"]) for bx in range(c["cw"]))


def _scan(frame, sc, chunks, restart, progressive, ss, se, al, dc_t, ac_t, grid, comp_y):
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
                                if c is comp_y:
                                    grid[(my * c["v"] + v) * c["bw"] + mx * c["h"] + h] = dc
                else:
                    bx, by = u
                    c, td, ta = sc[0]
                    dc = _block(bits, c, td, ta, progressive, se, al, dc_t, ac_t)
                    if c is comp_y:
                        grid[by * c["bw"] + bx] = dc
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
                lum = 0.299 * r + 0.587 * g + 0.114 * b
            elif ch >= 3:
                lum = 0.299 * line[i] + 0.587 * line[i + 1] + 0.114 * line[i + 2]
            else:
                lum = line[i]
            j = ry * cols + x // step
            acc[j] += lum
            cnt[j] += 1
    return w, h, cols, rows, [a / c if c else 0.0 for a, c in zip(acc, cnt)]


# ------------------------------------------------------------------------------------- fingerprints
def _resample(vals, cols, rows, x0, y0, x1, y1, gw=GW, gh=GH):
    """Area-average the (cols x rows) map, cropped to [x0,x1) x [y0,y1) in cell units, onto gw x gh."""
    out = []
    sx, sy = (x1 - x0) / gw, (y1 - y0) / gh
    for gy in range(gh):
        ya, yb = y0 + gy * sy, y0 + (gy + 1) * sy
        for gx in range(gw):
            xa, xb = x0 + gx * sx, x0 + (gx + 1) * sx
            tot = wt = 0.0
            for yy in range(int(ya), min(rows, int(-(-yb // 1)))):
                fy = min(yb, yy + 1) - max(ya, yy)
                if fy <= 0:
                    continue
                for xx in range(int(xa), min(cols, int(-(-xb // 1)))):
                    fx = min(xb, xx + 1) - max(xa, xx)
                    if fx > 0:
                        tot += vals[yy * cols + xx] * fx * fy
                        wt += fx * fy
            out.append(tot / wt if wt else 0.0)
    return out


def decode_map(data):
    if data[:2] == b"\xff\xd8":
        return jpeg_luma_dc(data)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return png_luma(data)
    raise ImageError("unsupported image format (JPEG/PNG only)")


def signature(data):
    """Brightness map of an image (bytes) -> {'w','h','cols','rows','map'} kept small enough to store."""
    w, h, cols, rows, vals = decode_map(data)
    if cols * rows > 48 * 72:          # keep stored maps small: pre-shrink big maps to 48 x 72
        vals = _resample(vals, cols, rows, 0, 0, cols, rows, 48, 72)
        cols, rows = 48, 72
    return {"w": w, "h": h, "cols": cols, "rows": rows, "map": [round(v, 1) for v in vals]}


def _z(v):
    n = len(v)
    m = sum(v) / n
    var = sum((x - m) ** 2 for x in v) / n
    sd = var ** 0.5
    return [(x - m) / sd for x in v] if sd > 1e-6 else None


_CROPS = (0.0, 0.03, 0.06, 0.1)


def _variants(s):
    """z-scored grids of the image under small crops: (left=right, top, bottom) fractions."""
    cols, rows, vals = s["cols"], s["rows"], s["map"]
    out = []
    for cx in _CROPS[:3]:
        for top in _CROPS:
            for bot in _CROPS:
                if top + bot > 0.16:
                    continue
                z = _z(_resample(vals, cols, rows, cols * cx, rows * top, cols * (1 - cx), rows * (1 - bot)))
                if z:
                    out.append(z)
    return out


def similarity(a, b):
    """Best Pearson correlation of the two brightness maps when either or both are cropped a little (borders,
    trimmed logo bands, slightly different framing). ~0.95+ = same artwork; different artwork stays below ~0.6."""
    za = _z(_resample(a["map"], a["cols"], a["rows"], 0, 0, a["cols"], a["rows"]))
    zb = _z(_resample(b["map"], b["cols"], b["rows"], 0, 0, b["cols"], b["rows"]))
    if not za or not zb:
        return 0.0
    quick = sum(x * y for x, y in zip(za, zb)) / len(za)
    if quick < 0.4:
        return round(quick, 3)    # clearly different artwork: skip the crop search (most pairs end here)
    va, vb = a.get("_v") or _variants(a), b.get("_v") or _variants(b)
    a["_v"], b["_v"] = va, vb   # reuse crop variants when the same image is compared again
    if not va or not vb:
        return 0.0
    n = len(va[0])
    best = max(sum(x * y for x, y in zip(p, q)) for p in va for q in vb) / n
    return round(best, 3)
