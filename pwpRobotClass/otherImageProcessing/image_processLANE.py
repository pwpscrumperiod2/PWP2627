#claude max
import cv2 as cv
import numpy as np

"""
Lane-only version: finds the two tape lanes the robot is between and the
midline between them (straight corridors and curves). Other tape (lines
running across the path, the arms of junctions, other corridors) is not
drawn, and there are no junction branches.

1. TAPE MASK: pixels darker than the floor around them, or much more colorful
   than the floor (any color). Thin dark lines are removed: the grout between
   floor tiles is much thinner than the tape. The required thickness grows
   toward the bottom of the image, where everything looks bigger. Small
   leftover pieces (dirt, bits of grout) are removed too.
2. LANES (green): rows are scanned from the bottom up. In each row the tape
   nearest to the current center on the left and on the right are the inner
   edges of the left and right lane. Only long pieces of tape can be a lane,
   and once a lane is found only tape close to where it was heading is
   accepted. The scan stops where tape crosses the path. Both edges of the
   two lanes' tape are drawn, only where the lanes were found (tape running
   off a lane, e.g. at a corner, is cut at the lane's own tape width).
3. MIDLINE (red): in the rows where both lanes are seen, halfway between
   them in each row. This stays right in perspective (the far part of the
   corridor looks narrower); a lane that is not seen near the robot is
   continued straight down. Beyond those rows (curves, corridors running
   sideways in the image): every point equally far from the left lane's tape
   and from the right lane's tape, one piece only. If that is not possible,
   the midline is halfway between curves fitted to the two lanes, and if only
   one lane is visible, the corridor width from the last frames is used.
"""

# ------------------------- Tunable parameters -------------------------
# (pixel sizes are for a 480-row image and are scaled for other sizes)

# --- tape mask ---
USE_SATURATION = True    # also count colorful pixels (any color) as tape
SAT_MIN = 70             # colorful: saturation at least this...
SAT_ABOVE_FLOOR = 45     # ...and at least this much above the floor's (median)
VAL_MIN = 45
BLACKHAT_SIZE = 31       # darkness cue: kernel must be wider than the tape
MIN_TAPE_CONTRAST = 25   # darkness cue: minimum darkness vs. surroundings
BORDER_MARGIN = 24       # darkness cue: ignore the image sides (vignetting)
ROI_TOP = 0.25           # ignore everything above this fraction of the image
THICK_TOP = 3            # dark lines thinner than this (px) are grout, at the top
THICK_BOTTOM = 9         # ... and at the bottom of the image
THICK_BANDS = 4          # number of row bands for the thickness filter
THICK_ACROSS = 0.7       # tape running across the view looks this much thinner (perspective)
MIN_PIECE_AREA = 350     # tape pieces smaller than this (px) are dirt or grout

# --- lanes ---
ROW_STEP = 4             # rows between scanned rows
MAX_RUN = 0.3            # tape this long across a row (x width) is crossing tape
LANE_MIN_SPAN = 0.08     # a lane's tape piece is at least this tall (x height)
LANE_JUMP = 0.05         # a lane point this far (x width) from the lane is not the lane
LOCK_POINTS = 5          # points before a lane is trusted (earlier jumps restart it)
LANE_LOST_ROWS = 15      # a lane missing for this many scanned rows has ended
MIN_LANE_POINTS = 4      # fewer points than this is not a lane

# --- midline ---
MIDLINE_STEP = 2         # the midline is computed on an image this many times smaller (speed)
JOIN_GAP = 0.05          # other tape this close (x width) to only one lane is part of it
MIN_PIECE_SHARE = 0.3    # midline pieces smaller than this share of the longest are dropped
OPPOSITE_ANGLE = 45      # directions to the nearest left and right tape differ at least this much
EDGE_MARGIN = 0.05       # a lane this close (x width) to the image side leaves the image
MIDLINE_WIDTH = 3        # drawn thickness (px)
LANE_WIDTH = 2           # drawn thickness of the lane edges (px)
TAPE_WIDTH_SLACK = 1.3   # a lane's tape is at most this times its usual width (more: other tape runs off it)
MAX_SLOPE = 2.0          # (fitted midline) extend a lane only if |dx/dy| < this
WIDTH_MEMORY = 10        # (one lane visible) frames the corridor width is remembered

LANE_COLOR = (0, 255, 0)
CENTER_COLOR = (0, 0, 255)

_state = {}


def reset_state():
    """Forget the corridor width remembered from earlier frames."""
    _state.clear()
    _state.update(width=None, age=0)


reset_state()


def _odd(x):
    return max(1, 2 * int(round((x - 1) / 2.0)) + 1)


# ------------------------- Tape -------------------------

def _drop_thin(mask, scale):
    """Remove dark lines thinner than the tape (grout). The kernel is wider
    than tall because tape crossing the view looks thinner (perspective)."""
    h = mask.shape[0]
    out = np.zeros_like(mask)
    bounds = np.linspace(int(h * ROI_TOP), h, THICK_BANDS + 1).astype(int)
    for i in range(THICK_BANDS):
        t = (THICK_TOP + (THICK_BOTTOM - THICK_TOP) * (i + 0.5) / THICK_BANDS) * scale
        kx, ky = max(3, _odd(t)), max(3, int(round(THICK_ACROSS * t)))
        kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (kx, ky))
        a, b = bounds[i], bounds[i + 1]
        a0, b0 = max(a - ky, 0), min(b + ky, h)
        out[a:b] = cv.morphologyEx(mask[a0:b0], cv.MORPH_OPEN, kernel)[a - a0:b - a0]
    return out


def _tape_pieces(colorImage):
    """Tape mask (0/255), its pieces (label image, 0 = no tape) and their stats."""
    h, w = colorImage.shape[:2]
    scale = h / 480.0
    roi = int(h * ROI_TOP)

    # darkness cue: darker than the floor around it, and thick enough
    gray = cv.GaussianBlur(cv.cvtColor(colorImage, cv.COLOR_BGR2GRAY), (5, 5), 0)
    k = _odd(BLACKHAT_SIZE * scale)
    kernel = cv.getStructuringElement(cv.MORPH_RECT, (k, k))
    blackhat = cv.morphologyEx(gray, cv.MORPH_BLACKHAT, kernel, borderType=cv.BORDER_REPLICATE)
    otsu, _ = cv.threshold(blackhat, 0, 255, cv.THRESH_BINARY + cv.THRESH_OTSU)
    _, dark = cv.threshold(blackhat, max(otsu, MIN_TAPE_CONTRAST), 255, cv.THRESH_BINARY)
    margin = int(BORDER_MARGIN * scale)
    dark[:, :margin] = 0
    dark[:, w - margin:] = 0
    dark[:roi] = 0
    mask = _drop_thin(dark, scale)

    # saturation cue: much more colorful than the floor (tape of any color)
    if USE_SATURATION:
        hsv = cv.cvtColor(colorImage, cv.COLOR_BGR2HSV)
        floor = float(np.median(hsv[roi::4, ::4, 1]))
        sat_min = int(max(SAT_MIN, floor + SAT_ABOVE_FLOOR))
        colorful = cv.inRange(hsv, (0, sat_min, VAL_MIN), (179, 255, 255))
        colorful = cv.morphologyEx(colorful, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))
        colorful[:roi] = 0
        mask = cv.bitwise_or(mask, colorful)

    # remove small pieces
    n, labels, stats, _ = cv.connectedComponentsWithStats(mask, connectivity=8)
    small = stats[:, cv.CC_STAT_AREA] < MIN_PIECE_AREA * scale * scale
    small[0] = True
    if small[1:].any():
        labels = np.where(small, 0, np.arange(n)).astype(np.int32)[labels]
    return cv.compare(labels, 0, cv.CMP_GT), labels, stats


def tape_mask(colorImage):
    """Mask (0/255) of tape pixels."""
    return _tape_pieces(colorImage)[0]


# ------------------------- Lanes -------------------------

def _line_fit(lane):
    """Straight line x = a * y + b through a lane's last points: where it is heading."""
    pts = lane[-6:]
    n = len(pts)
    my = sum(p[0] for p in pts) / n
    mx = sum(p[1] for p in pts) / n
    syy = sum((p[0] - my) ** 2 for p in pts)
    a = sum((p[0] - my) * (p[1] - mx) for p in pts) / syy if syy else 0.0
    return a, mx - a * my


def _lane_points(labels, stats):
    """Inner edge points (y, x) of the left and right lane, bottom to top."""
    h, w = labels.shape
    lane_like = stats[:, cv.CC_STAT_HEIGHT] >= LANE_MIN_SPAN * h
    big = lane_like | (stats[:, cv.CC_STAT_WIDTH] >= LANE_MIN_SPAN * w)
    lane_like[0] = big[0] = False

    # all runs of tape in the scanned rows
    ys = np.arange(h - 1, int(h * ROI_TOP), -ROW_STEP)
    rows = labels[ys] > 0
    side = np.zeros((len(ys), 1), bool)
    change = np.diff(np.hstack([side, rows, side]).astype(np.int8), axis=1)
    run_row, run_start = np.nonzero(change == 1)
    run_end = np.nonzero(change == -1)[1] - 1
    usable = (run_end - run_start < MAX_RUN * w) & lane_like[labels[ys[run_row], run_start]]
    first = np.searchsorted(run_row, np.arange(len(ys) + 1))

    cx = w / 2.0
    points = ([], [])
    heading = [None, None]
    lost = [0, 0]
    ended = [False, False]
    for i, y in enumerate(ys):
        c = int(min(max(round(cx), 0), w - 1))
        if rows[i, c] and big[labels[y, c]]:
            if len(points[0]) >= LOCK_POINTS or len(points[1]) >= LOCK_POINTS:
                break  # tape across the path: the corridor ends here
            continue
        ok = usable[first[i]:first[i + 1]]
        starts, ends = run_start[first[i]:first[i + 1]][ok], run_end[first[i]:first[i + 1]][ok]
        # inner edges of the tape on each side, nearest to the center first
        sides = (ends[ends < c][::-1], starts[starts > c])
        found = [None, None]
        for k in (0, 1):
            lane, xs = points[k], sides[k]
            if ended[k]:
                continue
            x = None
            if len(lane) >= LOCK_POINTS:
                pred = heading[k][0] * y + heading[k][1]
                if not 0 <= pred < w:
                    ended[k] = True  # the lane left through the image side
                    continue
                if len(xs):
                    j = int(np.argmin(np.abs(xs - pred)))
                    if abs(xs[j] - pred) <= LANE_JUMP * w:
                        x = int(xs[j])
            elif len(xs):
                x = int(xs[0])
                if lane and abs(x - (heading[k][0] * y + heading[k][1])) > LANE_JUMP * w:
                    lane.clear()  # not the same tape: start this lane again
            if x is not None:
                lane.append((int(y), x))
                heading[k] = _line_fit(lane)
                found[k] = x
                lost[k] = 0
            elif lane:
                lost[k] += 1
                if lost[k] >= LANE_LOST_ROWS:
                    if len(lane) >= LOCK_POINTS:
                        ended[k] = True
                    else:
                        lane.clear()
        if ended[0] and ended[1]:
            break
        # keep the scan center between the two lanes
        est = [found[k] if found[k] is not None else
               (heading[k][0] * y + heading[k][1] if len(points[k]) >= 2 else None) for k in (0, 1)]
        if est[0] is not None and est[1] is not None and est[0] < est[1]:
            cx = (est[0] + est[1]) / 2.0
    return tuple(p if len(p) >= MIN_LANE_POINTS else [] for p in points)


def lane_edges(lane, mask, k):
    """Inner and outer edge of a lane's tape (k: 0 left, 1 right lane), each
    Nx2 (x, y) bottom to top, where the lane was found."""
    w = mask.shape[1]
    ys = np.array([y for y, x in lane])
    inner = np.array([x for y, x in lane])
    width = np.empty(len(lane), np.float64)
    for i, (y, x) in enumerate(lane):
        floor = np.flatnonzero(mask[y, :x] == 0) if k == 0 else np.flatnonzero(mask[y, x:] == 0)
        if k == 0:
            width[i] = x - (floor[-1] + 1 if len(floor) else 0)
        else:
            width[i] = (floor[0] - 1 if len(floor) else w - 1 - x)
    # the tape's usual width at each row (it grows toward the robot: perspective),
    # a robust straight-line fit; much wider is other tape running off the lane
    i, j = np.triu_indices(len(ys), 1)
    a = float(np.median((width[j] - width[i]) / (ys[j] - ys[i])))
    b = float(np.median(width - a * ys))
    width = np.minimum(width, TAPE_WIDTH_SLACK * np.maximum(a * ys + b, 1.0) + 2.0)
    outer = inner - width if k == 0 else inner + width
    edges = []
    for x in (inner, outer):
        p = np.pad(x.astype(np.float64), 2, mode="edge")  # median of 5: smooth the ragged tape edge
        x = np.median(np.stack([p[i:i + len(x)] for i in range(5)]), axis=0)
        edges.append(np.stack([x, ys], axis=1).round().astype(np.int32))
    return edges


# ------------------------- Midline -------------------------

def _corridor(points, h, w):
    """Corner points (x, y) of the corridor: around both lanes, down to the
    bottom of the image, and up along the image side where a lane leaves it."""
    pts = [(x, y) for lane in points for y, x in lane]
    for k, lane in enumerate(points):
        pts.append((lane[0][1], h - 1))  # the corridor goes on down to the robot
        y_top, x_top = lane[-1]
        y = min(y_top, points[1 - k][-1][0])
        if x_top < EDGE_MARGIN * w:
            pts.append((0, y))
        elif x_top > (1 - EDGE_MARGIN) * w:
            pts.append((w - 1, y))
    return np.array(pts, np.float64)


def _between(points, mask, labels, stats, h, w):
    """Midline mask (0/255): corridor points equally far from the left and the
    right lane's tape, with the two tapes on opposite sides."""
    st = MIDLINE_STEP
    lab = labels[::st, ::st]  # smaller image (speed)
    hs, ws = lab.shape
    n = len(stats)
    tape = cv.resize(mask, (ws, hs), interpolation=cv.INTER_AREA) > 0  # keeps thin tape
    ids = [{int(labels[y, x]) for y, x in lane} - {0} for lane in points]
    shared = ids[0] & ids[1]  # one piece of tape on both sides: use the lane points only
    used = np.zeros(n, bool)
    used[list(ids[0] | ids[1])] = True
    # tape running across the image (like the tape the robot is on) is not a lane
    run = max(3, int(MAX_RUN * ws))
    band = cv.dilate(tape.astype(np.uint8), np.ones((3, 5), np.uint8))  # allow a small tilt and gaps
    crossing = cv.morphologyEx(band, cv.MORPH_OPEN, np.ones((1, run), np.uint8)) > 0
    sides = []
    for k in (0, 1):
        lut = np.zeros(n, bool)
        lut[list(ids[k] - shared)] = True
        side = (lut[lab] & ~crossing).astype(np.uint8)
        line = np.array([(x // st, y // st) for y, x in points[k]], np.int32)
        cv.polylines(side, [line], False, 1, 1)
        # only what is still connected to the lane (not bits left over from crossing tape)
        _, parts = cv.connectedComponents(side, connectivity=8)
        keep = np.zeros(parts.max() + 1, np.uint8)
        keep[np.unique(parts[line[:, 1], line[:, 0]])] = 1
        keep[0] = 0
        sides.append(keep[parts])

    # other tape close to only one of the lanes, beyond where that lane starts,
    # is part of it (e.g. the far wall of a turn)
    other = (lab > 0) & ~used[lab]
    if other.any():
        gap = JOIN_GAP * ws
        bottom = stats[:, cv.CC_STAT_TOP] + stats[:, cv.CC_STAT_HEIGHT]
        near = [set(np.unique(lab[other & (cv.distanceTransform(1 - side, cv.DIST_L2, 3) <= gap)]).tolist())
                for side in sides]
        for k in (0, 1):
            join = {i for i in near[k] - near[1 - k] if bottom[i] <= points[k][0][0]}
            if join:
                lut = np.zeros(n, bool)
                lut[list(join)] = True
                sides[k] |= (lut[lab] & ~crossing).astype(np.uint8)

    # equally far from both sides, inside the corridor, not on tape
    yy, xx = np.mgrid[0:hs, 0:ws].astype(np.float32)
    vec = []
    for side in sides:
        _, label = cv.distanceTransformWithLabels(1 - side, cv.DIST_L2, 5, labelType=cv.DIST_LABEL_PIXEL)
        ty, tx = np.nonzero(side)  # label i is the i-th side pixel in raster order
        vec.append((tx[label - 1] - xx, ty[label - 1] - yy))  # to the nearest tape of this side
    (ax, ay), (bx, by) = vec
    da, db = np.hypot(ax, ay), np.hypot(bx, by)  # exact distances
    region = np.zeros((hs, ws), np.uint8)
    cv.fillConvexPoly(region, cv.convexHull(np.round(_corridor(points, h, w) / st).astype(np.int32)), 1)
    cand = (np.abs(da - db) <= 1.0) & (region > 0) & ~tape & (sides[0] == 0) & (sides[1] == 0)
    cy, cx = np.nonzero(cand)
    if len(cy) < 5:
        return None
    # the nearest left and right tape must be on opposite sides of the point
    ax, ay, bx, by, da, db = (a[cy, cx] for a in (ax, ay, bx, by, da, db))
    ok = ax * bx + ay * by < np.cos(np.radians(OPPOSITE_ANGLE)) * da * db
    mid = np.zeros((hs, ws), np.uint8)
    mid[cy[ok], cx[ok]] = 255

    # keep the long pieces (the midline may be cut by tape crossing it)
    count, pieces, pstats, _ = cv.connectedComponentsWithStats(cv.dilate(mid, np.ones((3, 3), np.uint8)), connectivity=8)
    if count < 2:
        return None
    area = pstats[:, cv.CC_STAT_AREA]
    keep = area >= MIN_PIECE_SHARE * area[1:].max()
    keep[0] = False
    mid[~keep[pieces]] = 0
    out = cv.resize(mid, (w, h), interpolation=cv.INTER_NEAREST)
    thick = max(1, int(round(MIDLINE_WIDTH * h / 480.0)))
    return cv.dilate(out, cv.getStructuringElement(cv.MORPH_ELLIPSE, (thick, thick)))


def _fit_lane(points, h, w):
    """Smooth curve x(y) through a lane's points, or None."""
    if len(points) < MIN_LANE_POINTS:
        return None
    ys, xs = np.array(points, np.float64).T
    if np.ptp(ys) < 3 * ROW_STEP:
        return None
    deg = 2 if len(points) >= 10 and np.ptp(ys) > 0.2 * h else 1
    coef = np.polyfit(ys, xs, deg)
    residual = np.abs(np.polyval(coef, ys) - xs)
    keep = residual <= max(3.0, 3.0 * np.median(residual))
    if MIN_LANE_POINTS <= keep.sum() < len(keep):
        ys, xs = ys[keep], xs[keep]
        coef = np.polyfit(ys, xs, deg)
    x_top = np.polyval(coef, ys.min())
    return {"coef": coef, "top": ys.min(), "bottom": ys.max(),
            "exits": x_top < 0.04 * w or x_top > 0.96 * w}  # leaves through the side


def _lane_x(fit, y):
    """x of a lane at rows y; straight continuation beyond where it was seen."""
    yc = np.clip(y, fit["top"], fit["bottom"])
    slope = np.polyval(np.polyder(fit["coef"]), yc)
    return np.polyval(fit["coef"], yc) + slope * (y - yc)


def _slope(fit, y):
    return abs(float(np.polyval(np.polyder(fit["coef"]), y)))


def _rows(fits, h):
    """Rows (bottom to top) where all the given lanes are known."""
    tops = []
    for f in fits:
        others = [g["top"] for g in fits if g is not f]
        if f["exits"] and others and _slope(f, f["top"]) < MAX_SLOPE:
            # this lane leaves through the image side and goes on outside it:
            # it does not limit how far up the midline goes
            tops.append(min(f["top"], min(others)))
        else:
            tops.append(f["top"])
    top = max(tops)
    bottom = min(f["bottom"] for f in fits)
    if all(_slope(f, f["bottom"]) < MAX_SLOPE for f in fits):
        bottom = h - 1  # continue down to the robot
    if bottom - top < 2 * ROW_STEP:
        return None
    return np.arange(bottom, top - 1e-6, -ROW_STEP, dtype=np.float64)


def _fitted_midline(points, h, w):
    """Midline halfway between curves fitted to the lanes, Nx2 (x, y) or None."""
    left, right = (_fit_lane(p, h, w) for p in points)
    if left is not None and right is not None:
        ys = _rows([left, right], h)
        if ys is None:
            return None
        xl, xr = _lane_x(left, ys), _lane_x(right, ys)
        if np.any(xr - xl <= 0):
            return None  # the "lanes" cross: not a corridor
        _state["width"] = np.polyfit(ys, xr - xl, 1)  # remember the corridor width
        _state["age"] = 0
        return np.stack([(xl + xr) / 2.0, ys], axis=1)

    # only one lane: use the corridor width from the last frames
    lane = left if left is not None else right
    if lane is None or _state["width"] is None or _state["age"] > WIDTH_MEMORY:
        return None
    ys = _rows([lane], h)
    if ys is None:
        return None
    width = np.polyval(_state["width"], ys)
    ys, width = ys[width > 0], width[width > 0]
    if len(ys) < 2:
        return None
    side = 1 if lane is left else -1
    return np.stack([_lane_x(lane, ys) + side * width / 2.0, ys], axis=1)


def _row_midline(points, h):
    """Midline (x, y) halfway across each row between the two lanes, in the
    rows where both lanes were found, bottom to top, continued straight down
    to the robot. Unlike "equally far in the image", this is exact for straight
    corridors seen in perspective, and close on curves."""
    top = max(lane[-1][0] for lane in points)
    bottom = h - 1
    ys = np.arange(h - 1, top - 1e-6, -ROW_STEP, dtype=np.float64)
    xs = np.zeros_like(ys)
    for lane in points:
        y, x = np.array(lane, np.float64).T
        # where the lane comes from: median of the slopes between its lowest
        # points (one bad point, e.g. at a corner, does not tilt it)
        i, j = np.triu_indices(min(len(y), 10), 1)
        a = float(np.median((x[j] - x[i]) / (y[j] - y[i])))
        b = float(np.median(x[:10] - a * y[:10]))
        if abs(a) >= MAX_SLOPE:
            bottom = min(bottom, y[0])  # running sideways: do not continue it down
        # the lane's own points; below them, continue it straight down
        xs += np.where(ys > y[0], a * ys + b, np.interp(ys, y[::-1], x[::-1])) / 2.0
    keep = ys <= bottom
    ys, xs = ys[keep], xs[keep]
    if len(ys) < 4:
        return None
    p = np.pad(xs, 2, mode="edge")  # median of 5: drop single bad lane points
    xs = np.median(np.stack([p[i:i + len(xs)] for i in range(5)]), axis=0)
    return np.stack([xs, ys], axis=1)


def _midline(mask, labels, stats, points=None):
    h, w = labels.shape
    _state["age"] += 1
    if points is None:
        points = _lane_points(labels, stats)
    center = _fitted_midline(points, h, w)  # also remembers the corridor width
    thick = max(1, int(round(MIDLINE_WIDTH * h / 480.0)))
    if points[0] and points[1]:
        mid = _between(points, mask, labels, stats, h, w)
        rows = _row_midline(points, h)
        if rows is None:
            if mid is not None:
                return mid
        else:
            # where both lanes are seen: halfway across the rows; beyond
            # (turns): equally far from both lanes, joined to it
            out = np.zeros((h, w), np.uint8)
            x0, y0 = int(round(rows[-1, 0])), int(rows[-1, 1])
            if mid is not None:
                mid[y0:] = 0
                count, parts = cv.connectedComponents(mid, connectivity=8)
                ys, xs = np.nonzero(mid)
                d = np.hypot(xs - x0, ys - y0)
                part = parts[ys, xs]
                # pieces that go on from its end (and are more than a sliver)
                near = np.intersect1d(part[d <= 0.15 * w], part[d >= 0.1 * w])
                if len(near) > 1:  # one way on only (no junction branches): the biggest
                    near = near[[np.argmax(np.bincount(part, minlength=count)[near])]]
                keep = np.zeros(count, bool)
                keep[near] = True
                out[keep[parts]] = 255
                ahead = rows[-1] - rows[max(0, len(rows) - 5)]
                ahead /= max(np.hypot(*ahead), 1e-6)  # direction of the midline at its end
                for i in near:
                    # join it a bit further on in that direction (no sideways step)
                    gap = np.where(part == i, d, np.inf)
                    tx, ty = np.array([x0, y0]) + ahead * 2 * gap.min()
                    j = int(np.argmin(np.where(part == i, np.hypot(xs - tx, ys - ty), np.inf)))
                    out[ys[gap < d[j]], xs[gap < d[j]]] = 0  # its part before that point
                    cv.line(out, (x0, y0), (int(xs[j]), int(ys[j])), 255, thick)
            cv.polylines(out, [np.round(rows).astype(np.int32)], False, 255, thick)
            return out
    if center is None:
        return None
    out = np.zeros((h, w), np.uint8)
    cv.polylines(out, [np.round(center).astype(np.int32)], False, 255, thick)
    return out


def find_midline(mask):
    """Mask (0/255) of the midline of the corridor in front of the robot, or None."""
    _, labels, stats, _ = cv.connectedComponentsWithStats(mask, connectivity=8)
    return _midline(mask, labels, stats)


#image is a numpy array
def process_image(inputImage):
    colorImage = inputImage
    mask, labels, stats = _tape_pieces(colorImage)
    points = _lane_points(labels, stats)  # the two lanes the robot is between

    thick = max(1, int(round(LANE_WIDTH * colorImage.shape[0] / 480.0)))
    for k, lane in enumerate(points):
        if lane:
            cv.polylines(colorImage, lane_edges(lane, mask, k), False, LANE_COLOR, thick, cv.LINE_AA)

    center = _midline(mask, labels, stats, points)
    if center is not None:
        colorImage[np.nonzero(center)] = CENTER_COLOR
    return colorImage
