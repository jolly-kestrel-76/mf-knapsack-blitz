"""Exact 0/1 knapsack solver, optimised for speed in pure Python.

Every case meets at least one of four bounds (n = usable items):
  (1) n * W <= 2e6            -> DP over capacities
  (2) n * total value <= 2e6  -> DP over values
  (3) n <= 30                 -> meet in the middle
  (4) total weight <= W       -> everything fits, answer is the value sum

The two DPs are packed into a single Python big integer (SWAR): each DP
cell is a fixed-width field, and one item update is a shift, an add and a
branch-free per-field max/min done with a guard bit per field.  That turns
the inner loop into a handful of C-level big-int operations instead of a
Python loop over every cell, which measured several times faster than the
classic list-comprehension DP on every large shape.

Per case the cheapest applicable method is picked from a simple cost
model.  When there are far more items than capacity, items are first
pruned per weight (at most floor(W/w) items of weight w can ever be taken,
so only the most valuable ones of each weight are kept).
"""

import os

try:
    from _bisect import bisect_right
except ImportError:  # pragma: no cover
    from bisect import bisect_right

try:
    from _heapq import heappush, heapreplace
except ImportError:  # pragma: no cover
    from heapq import heappush, heapreplace

# --- fast integer parsing -------------------------------------------------
# list(map(int, data.split())) is the usual fast path; the C JSON scanner
# is measurably faster still on the large inputs.  The input format is
# fixed (decimal integers separated by one space, LF line endings), so
# turning separators into commas makes it a JSON array.  Any surprise
# falls back to the split/map path.
try:
    import _json

    class _ScanCtx:
        object_hook = None
        object_pairs_hook = None
        parse_int = int
        parse_float = float
        strict = True
        memo = {}

        @staticmethod
        def parse_constant(s):
            raise ValueError(s)

    _scan = _json.make_scanner(_ScanCtx())
    _table = bytes.maketrans(b" \n", b",,")
except Exception:  # pragma: no cover
    _scan = None


def parse_ints(data):
    if _scan is not None:
        try:
            text = "[" + data.translate(_table).strip(b",").decode() + "]"
            return _scan(text, 0)[0]
        except Exception:
            pass
    return list(map(int, data.split()))


# --- capacity DP, SWAR packed ---------------------------------------------
# Fields are stored in reverse capacity order: field i holds the best
# value for capacity W-i, biased by B = 2^(f-2).  Taking an item of
# weight w is then a right shift by w fields plus adding v to every
# field; fields beyond the reachable end get just v, which always loses
# the max against a biased field (>= B > v), so no masking is needed.
# B > total_value + max_value also guarantees no field ever carries into
# its neighbour and the guard bit (bit f-1) stays clear in both operands,
# which is what makes the per-field max below exact:
#   g = ((dp | H) - cand) & H   guard bit set where dp >= cand
#   mask = g - (g >> (f-1))     all-ones (below the guard) there
#   dp = cand ^ ((dp ^ cand) & mask)
_cap_cache = {}


def cap_swar(items, W, total_v, max_v):
    f = (total_v + max_v).bit_length() + 2
    if f < 4:
        f = 4
    params = _cap_cache.get((W, f)) if W <= 2000 else None
    if params is None:
        # repunit: a 1 in the low bit of every field
        rep = 1
        block = 1
        fields = W + 1
        while block < fields:
            rep |= rep << (f * block)
            block <<= 1
        rep &= (1 << (f * fields)) - 1
        B = 1 << (f - 2)
        params = (rep, rep << (f - 1), B * rep, (1 << f) - 1, f - 1, B)
        if W <= 2000:
            _cap_cache[(W, f)] = params
    rep, H, dp, fm, sh, B = params
    # v * rep is a full-width big-int multiply per item.  When values
    # repeat a lot (many more items than the value range), caching the
    # addend per distinct v is measurably faster; when they do not, the
    # dict traffic and retained big ints cost more than they save, so
    # only cache then, and cap the cache's total size.
    if len(items) > 8 * max_v:
        addends = {}
        limit = max(16, min(1024, (1 << 25) // ((W + 1) * f)))
        for w, v in items:
            add = addends.get(v)
            if add is None:
                add = v * rep
                if len(addends) < limit:
                    addends[v] = add
            cand = (dp >> (w * f)) + add
            g = ((dp | H) - cand) & H
            dp = cand ^ ((dp ^ cand) & (g - (g >> sh)))
    else:
        for w, v in items:
            cand = (dp >> (w * f)) + v * rep
            g = ((dp | H) - cand) & H
            dp = cand ^ ((dp ^ cand) & (g - (g >> sh)))
    return (dp & fm) - B


# --- value DP, SWAR packed ------------------------------------------------
# Field j (after G guard fields) holds the minimum weight achieving total
# value exactly j, capped at INF = W+1.  The guard fields (G = max item
# value, all INF) feed the low fields of the shifted candidate so an item
# never appears to fit into a value smaller than its own.  f is a multiple
# of 8 so the final scan can read fields out of the byte string.
def val_swar(items, W, total_v, max_v, max_w):
    INF = W + 1
    f = ((INF + max_w).bit_length() + 1 + 7) // 8 * 8
    G = max_v
    F = G + total_v + 1
    fb = f // 8
    unit = b"\x01" + b"\x00" * (fb - 1)
    rep = int.from_bytes(unit * F, "little")
    H = rep << (f - 1)
    sh = f - 1
    valid_mask = ((1 << (f * F)) - 1) ^ ((1 << (f * G)) - 1)
    infb = INF.to_bytes(fb, "little")
    guard = int.from_bytes(infb * G + b"\x00" * (fb * (total_v + 1)), "little")
    dp = int.from_bytes(infb * G + b"\x00" * fb + infb * total_v, "little")
    # Same addend caching as cap_swar, keyed by weight: w * rep is a
    # full-width multiply, worth caching only when weights repeat a lot.
    if len(items) > 8 * max_w:
        addends = {}
        limit = max(16, min(1024, (1 << 25) // (F * f)))
        for w, v in items:
            add = addends.get(w)
            if add is None:
                add = w * rep
                if len(addends) < limit:
                    addends[w] = add
            cand = (dp << (v * f)) + add
            g = ((cand | H) - dp) & H  # guard set where cand >= dp
            dp = ((cand ^ ((dp ^ cand) & (g - (g >> sh))))
                  & valid_mask) | guard
    else:
        for w, v in items:
            cand = (dp << (v * f)) + w * rep
            g = ((cand | H) - dp) & H  # guard set where cand >= dp
            dp = ((cand ^ ((dp ^ cand) & (g - (g >> sh))))
                  & valid_mask) | guard
    data = dp.to_bytes(F * fb, "little")
    for idx in range(F - 1, G - 1, -1):
        if int.from_bytes(data[idx * fb:(idx + 1) * fb], "little") <= W:
            return idx - G
    return 0


# --- meet in the middle ---------------------------------------------------
def mitm(items, W):
    h = len(items) // 2
    ws_a = [0]
    vs_a = [0]
    for w, v in items[:h]:
        ws_a += [x + w for x in ws_a]
        vs_a += [x + v for x in vs_a]
    ws_b = [0]
    vs_b = [0]
    for w, v in items[h:]:
        ws_b += [x + w for x in ws_b]
        vs_b += [x + v for x in vs_b]
    # Pareto frontier of the second half: weight ascending, value strictly
    # increasing, so the best partner for a remaining capacity is a bisect.
    bw = []
    bv = []
    best = -1
    bw_append = bw.append
    bv_append = bv.append
    for w, v in sorted(zip(ws_b, vs_b)):
        if w > W:
            break
        if v > best:
            bw_append(w)
            bv_append(v)
            best = v
    ans = 0
    br = bisect_right
    for w, v in zip(ws_a, vs_a):
        if w <= W:
            c = v + bv[br(bw, W - w) - 1]
            if c > ans:
                ans = c
    return ans


# --- Pareto frontier (fallback; the bounds should never need it) ----------
def pareto(items, W):
    frontier = [(0, 0)]
    for iw, iv in items:
        shifted = [(w + iw, v + iv) for w, v in frontier if w + iw <= W]
        merged = []
        best = -1
        for w, v in sorted(frontier + shifted):
            if v > best:
                merged.append((w, v))
                best = v
        frontier = merged
    return frontier[-1][1]


# --- per-weight pruning for many-items/small-capacity cases ---------------
def prune_by_weight(items, W):
    # When items vastly outnumber the per-weight quotas (the kept set is
    # at most ~W log W items), sorting every bucket wastes most of its
    # work on values that will be discarded.  A bounded min-heap per
    # weight keeps only the current top quota in one pass instead;
    # measured ~2.5x faster at n=100k, W=20.  Zero-weight items always
    # fit, so their quota is unlimited and they are all kept.
    if len(items) > 32 * (W + 1):
        buckets = [[] for _ in range(W + 1)]
        quotas = [len(items)] + [W // w for w in range(1, W + 1)]
        for w, v in items:
            heap = buckets[w]
            if len(heap) < quotas[w]:
                heappush(heap, v)
            elif v > heap[0]:
                heapreplace(heap, v)
        kept = [(0, v) for v in buckets[0]]
        for w in range(1, W + 1):
            kept += [(w, v) for v in buckets[w]]
        return kept
    buckets = [[] for _ in range(W + 1)]
    for w, v in items:
        buckets[w].append(v)
    kept = [(0, v) for v in buckets[0]]
    for w in range(1, W + 1):
        vals = buckets[w]
        quota = W // w
        if len(vals) > quota:
            vals = sorted(vals, reverse=True)[:quota]
        kept += [(w, v) for v in vals]
    return kept


def solve_case(ws, vs, W):
    if not ws:
        return 0
    if W == 0:
        # Only zero-weight items fit, and all of them do.
        return sum(v for w, v in zip(ws, vs) if w == 0)
    max_w_all = max(ws)
    if max_w_all <= W:
        if sum(ws) <= W:
            return sum(vs)  # bound (4): everything fits
        items = [(w, v) for w, v in zip(ws, vs) if v]
        total_v = sum(vs)
        max_v = max(vs)
        max_w = max_w_all
    else:
        items = [(w, v) for w, v in zip(ws, vs) if w <= W and v]
        if not items:
            return 0
        total_w = sum(w for w, v in items)
        total_v = sum(v for w, v in items)
        if total_w <= W:
            return total_v  # bound (4) for the usable items
        max_v = max(v for w, v in items)
        max_w = max(w for w, v in items)
    n = len(items)
    if n == 0:
        return 0
    if n == 1:
        return items[0][1]

    # Far more items than capacity: keep only the best few per weight.
    if W <= 2000 and n > 200 and n > 4 * (W + 1):
        items = prune_by_weight(items, W)
        n = len(items)
        total_v = sum(v for w, v in items)
        max_v = max(v for w, v in items)
        max_w = max(w for w, v in items)

    # Cost model in rough nanoseconds, calibrated on local benchmarks:
    # a SWAR item update is ~11 big-int ops over (fields*f/30) digits.
    cap_cost = None
    if W <= 400000:
        f_cap = (total_v + max_v).bit_length() + 2
        cap_cost = n * (W * f_cap * 0.66 + 500)
    val_cost = None
    if total_v <= 400000:
        f_val = ((W + 1 + max_w).bit_length() + 1 + 7) // 8 * 8
        val_cost = n * ((total_v + max_v) * f_val * 0.78 + 500)
    mitm_cost = (1 << ((n + 1) // 2)) * 2600 if n <= 36 else None

    best = None
    choice = None
    for cost, name in ((cap_cost, "cap"), (val_cost, "val"),
                       (mitm_cost, "mitm")):
        if cost is not None and (best is None or cost < best):
            best = cost
            choice = name
    if choice == "cap":
        return cap_swar(items, W, total_v, max_v)
    if choice == "val":
        return val_swar(items, W, total_v, max_v, max_w)
    if choice == "mitm":
        return mitm(items, W)
    return pareto(items, W)


def main():
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR") or "/input"
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    names = [name for name in os.listdir(in_dir) if name.endswith(".in")]
    if not names:
        names = os.listdir(in_dir)
    name = sorted(names)[0]
    with open(in_dir.rstrip("/") + "/" + name, "rb") as fh:
        nums = parse_ints(fh.read())
    answers = []
    if nums:
        p = 1
        for _ in range(nums[0]):
            n_items = nums[p]
            W = nums[p + 1]
            p += 2
            end = p + 2 * n_items
            ws = nums[p:end:2]
            vs = nums[p + 1:end:2]
            p = end
            answers.append(solve_case(ws, vs, W))
    out_name = name[:-3] + ".out" if name.endswith(".in") else name + ".out"
    os.makedirs(out_dir, exist_ok=True)
    with open(out_dir.rstrip("/") + "/" + out_name, "wb") as fh:
        fh.write(("\n".join(map(str, answers)) + "\n").encode())


if __name__ == "__main__":
    main()
