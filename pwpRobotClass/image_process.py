import cv2 as cv
import numpy as np

"""
Lane / path detection for the tape course. Grayscale only (no color), so it
keeps working if the tape color or lighting changes.

The course is a corridor bounded by tape on both sides. It can go straight,
turn 90 degrees, or curve. Instead of fitting two straight lines, this follows
("walks") the corridor from the bottom of the image:

  1. TAPE MASK: grayscale -> black-hat morphology (bright where something is
     darker than the floor around it) -> threshold -> opening to remove the
     thin tile seams -> drop small blobs. Only the tape remains.
  2. START: scan rows from the bottom up for the nearest lane on the left and
     right of center. The midpoint is where the walk starts.
  3. WALK: repeat
       - re-center between the tapes, measuring across an image row (or a
         column once the path runs sideways after a turn). If only one lane is
         visible, use the expected corridor width (it shrinks linearly up the
         image because of perspective).
       - let the heading follow the direction actually moved, so the walk
         bends along curves.
       - step forward a fraction of the corridor width.
       - if tape blocks the way: measure the direction of the blocking tape
         (the "wall") and look both ways along it.
           both ends closed -> DEAD END
           both ends open   -> T JUNCTION (or tape across the path)
           one end open     -> turn that way. A wall square to the path is a
                               90 degree corner, a slanted one is a curve.
         After a turn, re-measure the corridor width on the new leg.
     until the corridor gets too narrow (far away) or leaves the image.
  4. TURN ANALYSIS: from the corners and how the heading changed along the
     walk, report straight / left / right (90 degree turn or curve) /
     dead end / junction.
  5. DRAW: lane edges (green), the center path through turns with an arrow
     (red), and the turn marker + label (magenta).
"""

#### Tunable parameters ####
# black-hat kernel size: must be wider than the tape is (in pixels)
BLACKHAT_SIZE = 31

# minimum black-hat contrast that counts as tape (Otsu can go lower than this)
MIN_TAPE_CONTRAST = 25

# opening kernel: removes features thinner than this (tile seams)
SEAM_KERNEL = 3

# ignore everything above this fraction of the image (background / furniture)
ROI_TOP = 0.25

# ignore this many pixels at the left/right edges (camera vignetting looks like
# a dark stripe there)
BORDER_MARGIN = 24

# the walk runs on a downscaled mask for speed
WORK_SCALE = 0.5

# mask blobs smaller than this (work-scale pixels, longest side) are ignored
MIN_BLOB_SIZE = 12

# where to look for the start of the lanes (fraction of image height, from the
# bottom up to this row)
START_SEARCH_TOP = 0.3

# at the start the corridor must be at least this wide (fraction of image width)
START_MIN_WIDTH = 0.25

# a lane crosses a row in a short piece; a longer piece (fraction of image
# width) is a horizontal tape crossing the path, not a lane
MAX_LANE_RUN = 0.25

# walker settings (angles in degrees, distances in work-scale pixels)
STEP_FRACTION = 0.25    # step length as a fraction of the corridor width
HEADING_GAIN = 0.6      # how quickly the heading follows the path (0..1)
TURN_FAN_MIN = 40       # when blocked, look for an opening this far to the side...
TURN_FAN_MAX = 110      # ...up to this far (never back the way we came)
FAN_STEP = 5
WALL_SQUARE_TOLERANCE = 25  # blocking tape within this of perpendicular = 90 deg corner
DEAD_END_RATIO = 0.9    # wall ahead + tape along it closer than this x width = dead end
MIN_STEP = 2
MAX_STEP = 12
MIN_WIDTH = 6           # stop when the corridor is narrower than this
MAX_LOST_STEPS = 15     # after a turn, give up if the new leg is not found by then
MAX_STEPS = 120

# turn classification
TURN_MIN_ANGLE = 30     # total heading change below this counts as straight

# smoothing of the starting point between video frames (0 = none)
SMOOTHING = 0.5

LANE_COLOR = (0, 255, 0)
CENTER_COLOR = (0, 0, 255)
TURN_COLOR = (255, 0, 255)

# memory between video frames (work-scale pixels)
_state = {"start_x": None, "width": None}


def reset_state():
    """Forget the remembered start point (use between unrelated still images)."""
    _state.update(start_x=None, width=None)


def tape_mask(colorImage):
    gray = cv.cvtColor(colorImage, cv.COLOR_BGR2GRAY)
    gray = cv.GaussianBlur(gray, (5, 5), 0)

    # bright where something is darker than its surroundings (the tape)
    kernel = cv.getStructuringElement(cv.MORPH_RECT, (BLACKHAT_SIZE, BLACKHAT_SIZE))
    # replicate the border so the image edge is not mistaken for a dark stripe
    blackhat = cv.morphologyEx(gray, cv.MORPH_BLACKHAT, kernel, borderType=cv.BORDER_REPLICATE)

    otsu, _ = cv.threshold(blackhat, 0, 255, cv.THRESH_BINARY + cv.THRESH_OTSU)
    _, mask = cv.threshold(blackhat, max(otsu, MIN_TAPE_CONTRAST), 255, cv.THRESH_BINARY)

    # remove thin tile seams / speckle, keep the wide tape
    mask = cv.morphologyEx(mask, cv.MORPH_OPEN, np.ones((SEAM_KERNEL, SEAM_KERNEL), np.uint8))

    # region of interest: drop the top of the frame and the side borders
    height = mask.shape[0]
    mask[: int(height * ROI_TOP), :] = 0
    mask[:, :BORDER_MARGIN] = 0
    mask[:, -BORDER_MARGIN:] = 0
    return mask


def _work_mask(mask):
    """Downscale (keeping any tape pixel) and thicken slightly to close gaps."""
    h, w = mask.shape
    small = cv.resize(mask, (int(w * WORK_SCALE), int(h * WORK_SCALE)), interpolation=cv.INTER_AREA)
    small = (small > 0).astype(np.uint8)
    small = cv.dilate(small, np.ones((3, 3), np.uint8))

    # drop small blobs (specks, seam crossings): tape pieces are long
    n, labels, stats, _ = cv.connectedComponentsWithStats(small, connectivity=8)
    size = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT])
    keep = size >= MIN_BLOB_SIZE
    keep[0] = False  # background label
    return keep[labels].astype(np.uint8)


def _cast(mask, pos, angles, max_len, y_min):
    """
    Cast rays from pos in the given directions (radians, image coords: y down).
    Returns (free distance, hit_tape flag, end points) for each ray.
    A ray stops at tape (hit_tape=True) or at the edge of the usable image.
    """
    h, w = mask.shape
    angles = np.atleast_1d(angles)
    t = np.arange(1, max_len + 1, dtype=np.float32)
    xs = pos[0] + np.cos(angles)[:, None] * t
    ys = pos[1] + np.sin(angles)[:, None] * t
    xi = np.round(xs).astype(np.int32)
    yi = np.round(ys).astype(np.int32)

    outside = (xi < 0) | (xi >= w) | (yi < y_min) | (yi >= h)
    hit = mask[np.clip(yi, 0, h - 1), np.clip(xi, 0, w - 1)] > 0
    stop = outside | hit

    rows = np.arange(len(angles))
    any_stop = stop.any(axis=1)
    idx = np.where(any_stop, stop.argmax(axis=1), max_len - 1)
    dist = np.where(any_stop, idx, max_len).astype(np.float64)
    is_tape = any_stop & hit[rows, idx] & ~outside[rows, idx]
    ends = np.stack([xs[rows, idx], ys[rows, idx]], axis=1)
    return dist, is_tape, ends


def _lane_like(mask, x, y):
    """
    True if the tape at (x, y) looks like part of a lane running up the image,
    not a horizontal crossing tape: the tape piece in this row is short, and
    there is tape again a few rows higher close by.
    """
    h, w = mask.shape
    row = mask[y]
    x0 = x
    while x0 > 0 and row[x0 - 1]:
        x0 -= 1
    x1 = x
    while x1 < w - 1 and row[x1 + 1]:
        x1 += 1
    if x1 - x0 > MAX_LANE_RUN * w:
        return False
    above = mask[max(y - 6, 0), max(x0 - 8, 0):min(x1 + 9, w)]
    return bool(above.any())


def _find_start(mask):
    """Find the starting point between the lanes near the bottom of the image."""
    h, w = mask.shape
    guess = int(_state["start_x"]) if _state["start_x"] is not None else w // 2
    one_side = None

    for y in range(h - 2, int(h * START_SEARCH_TOP), -2):
        row = mask[y]
        if row[max(guess - 3, 0):guess + 4].any():
            continue  # on (or right next to) tape in this row, e.g. a crossing line
        left = np.flatnonzero(row[:guess])
        right = np.flatnonzero(row[guess:])
        lx = left[-1] if len(left) and _lane_like(mask, left[-1], y) else None
        rx = guess + right[0] if len(right) and _lane_like(mask, guess + right[0], y) else None
        if lx is not None and rx is not None:
            if rx - lx > START_MIN_WIDTH * w:
                return (lx + rx) / 2.0, float(y), float(rx - lx)
        elif one_side is None and (lx is not None or rx is not None):
            one_side = (y, lx, rx)

    if one_side is None:
        return None

    # only one lane visible: start halfway between it and the other image edge
    y, lx, rx = one_side
    width = _state["width"] or w * 0.6
    if lx is not None:
        x = min((lx + w) / 2.0, lx + width / 2)
    else:
        x = max(rx / 2.0, rx - width / 2)
    return x, float(y), float(width)


def _angle_diff(a, b):
    """Signed smallest difference a - b (radians)."""
    return (a - b + np.pi) % (2 * np.pi) - np.pi


def _wall_direction(mask, pos, heading, width, y_min):
    """
    When the way ahead is blocked, measure the direction of the blocking tape:
    cast two parallel rays a bit left and right of the heading and join the
    two points where they hit tape. Returns the wall angle (radians) or None.
    """
    right_dir = np.array([np.cos(heading + np.pi / 2), np.sin(heading + np.pi / 2)])
    off = max(3.0, 0.15 * width)
    hits = []
    for sgn in (-1, 1):
        p = pos + sgn * off * right_dir
        d, tape, ends = _cast(mask, p, heading, int(2 * width) + 5, y_min)
        if not tape[0]:
            return None
        hits.append(ends[0])
    wall = hits[1] - hits[0]
    return float(np.arctan2(wall[1], wall[0]))


def _walk(mask, start):
    h, w = mask.shape
    y_min = int(h * ROI_TOP)
    x, y, width = start
    pos = np.array([x, y])
    heading = -np.pi / 2  # straight up the image
    max_len = int(np.hypot(h, w))
    turn_fan = np.radians(np.r_[np.arange(-TURN_FAN_MAX, -TURN_FAN_MIN + 1, FAN_STEP),
                                np.arange(TURN_FAN_MIN, TURN_FAN_MAX + 1, FAN_STEP)])

    centers, lefts, rights, headings, widths = [], [], [], [], []
    corners = []  # (index, square corner?, heading before) where we turned at a wall
    last_vertical = None
    remeasure = False   # True right after a turn: corridor width must be measured again
    remeasure_from = 0
    dead_end = False
    junction = False
    width_hist = []     # (y, width) of recent two-sided row measurements
    lost = 0

    for _ in range(MAX_STEPS):
        # 1. re-center between the tapes. Measure across an image row while
        #    heading mostly up/down, across a column while heading mostly
        #    sideways (after a turn). A row cut gives the exact center even with
        #    perspective, and it does not depend on small heading errors.
        vertical = abs(np.sin(heading)) >= abs(np.cos(heading))
        side = np.array([np.pi, 0.0]) if vertical else np.array([-np.pi / 2, np.pi / 2])
        if last_vertical is not None and vertical != last_vertical and not remeasure:
            remeasure = True  # switched between row/column cuts: width changes
            remeasure_from = len(centers)
        last_vertical = vertical
        reach = max_len if remeasure else int(width * 1.5) + 5
        d, tape, ends = _cast(mask, pos, side, reach, y_min)
        axis = np.array([np.cos(side[1]), np.sin(side[1])])  # from side 0 toward side 1
        # which cast is on the walker's left: cross(heading, axis) > 0 means side 1 is right
        hdir = np.array([np.cos(heading), np.sin(heading)])
        one_is_right = hdir[0] * axis[1] - hdir[1] * axis[0] > 0
        p0 = p1 = None

        both = tape[0] and tape[1]
        jumped = False
        if vertical and not remeasure and len(width_hist) >= 3:
            # perspective: corridor width shrinks linearly going up the image,
            # so predict it from the recent two-sided measurements
            ys, ws = np.array(width_hist[-6:]).T
            if np.ptp(ys) > 1:
                a, b = np.polyfit(ys, ws, 1)
                width = float(max(a * pos[1] + b, MIN_WIDTH))
        if both and (remeasure or 0.5 * width < d[0] + d[1] + 2 < 1.6 * width):
            width = d[0] + d[1] + 2
            if vertical:
                width_hist.append((pos[1], width))
            else:
                width_hist.clear()
            pos = pos + axis * (d[1] - d[0]) / 2
            p0, p1 = ends[0], ends[1]
            jumped = remeasure  # jumped onto the new leg: not a real movement
            remeasure = False
            lost = 0
        elif remeasure:
            # just turned: keep going until tape is seen on both sides again
            lost += 1
            if lost > MAX_LOST_STEPS:
                # new leg never found: keep the path up to where we lost it
                # (the corner), the turn direction is still known
                k = max(remeasure_from, 1)
                for lst in (centers, lefts, rights, headings, widths):
                    del lst[k:]
                corners = [c for c in corners if c[0] < k]
                heading = headings[-1]
                break
        elif tape[0] and d[0] < width:
            pos = ends[0] + axis * width / 2
            p0 = ends[0]
        elif tape[1] and d[1] < width:
            pos = ends[1] - axis * width / 2
            p1 = ends[1]
        left_pt, right_pt = (p0, p1) if one_is_right else (p1, p0)

        if not (0 <= pos[0] < w and y_min <= pos[1] < h) or mask[int(pos[1]), int(pos[0])]:
            break

        # 2. heading follows the direction we actually moved (follows curves)
        if centers and not jumped:
            move = pos - centers[-1]
            if np.hypot(*move) > 1e-3:
                heading += HEADING_GAIN * _angle_diff(np.arctan2(move[1], move[0]), heading)

        centers.append(pos.copy())
        lefts.append(left_pt)
        rights.append(right_pt)
        headings.append(heading)
        widths.append(width)

        if width < MIN_WIDTH:
            break

        # 3. step forward; if tape blocks the way, turn toward the open side
        step = float(np.clip(STEP_FRACTION * width, MIN_STEP, MAX_STEP))
        if remeasure:
            step = MIN_STEP  # small steps until the new leg of the corridor is found
        ahead, ahead_tape, _ = _cast(mask, pos, heading, int(2 * step) + 2, y_min)
        if ahead[0] < 1.5 * step:
            if not ahead_tape[0]:
                break  # reached the edge of the image / region of interest
            wall = _wall_direction(mask, pos, heading, width, y_min)
            if wall is not None:
                # look both ways along the wall: an end is open if the way
                # along the wall is not closed off by tape close by
                options = np.array([wall, wall + np.pi])
                rel = np.array([_angle_diff(o, heading) for o in options])
                dists, ends_tape, _ = _cast(mask, pos, options, max_len, y_min)
                is_open = (~ends_tape | (dists >= DEAD_END_RATIO * width)) & \
                          (np.abs(rel) <= np.radians(TURN_FAN_MAX)) & (dists >= 2 * step)
                if not is_open.any():
                    dead_end = True
                    break
                if is_open.all():
                    junction = True  # T junction / tape across the path
                    break
                best = int(np.argmax(is_open))
                turn_by = rel[best]
                square = abs(abs(np.degrees(turn_by)) - 90) < WALL_SQUARE_TOLERANCE
            else:
                dists, _, _ = _cast(mask, pos, heading + turn_fan, max_len, y_min)
                best = int(np.argmax(dists))
                if dists[best] < 2 * step:
                    dead_end = True
                    break
                turn_by = turn_fan[best]
                square = False
            corners.append((len(centers) - 1, square, heading))
            heading += turn_by
            headings[-1] = heading
            remeasure = True
            remeasure_from = len(centers)
            ahead, _, _ = _cast(mask, pos, heading, int(2 * step) + 2, y_min)
            if ahead[0] < step:
                break
        pos = pos + step * np.array([np.cos(heading), np.sin(heading)])

    return {
        "centers": np.array(centers),
        "lefts": lefts,
        "rights": rights,
        "headings": np.unwrap(np.array(headings)) if headings else np.array([]),
        "widths": np.array(widths),
        "corners": corners,
        "end_heading": heading,
        "dead_end": dead_end,
        "junction": junction,
    }


def _analyze_turn(walk):
    """Classify the walked path as straight, or a left/right 90 degree turn/curve."""
    headings = walk["headings"]
    result = {"direction": "straight", "shape": None, "angle": 0.0, "index": None}
    if walk["dead_end"] or walk["junction"]:
        result.update(direction="dead end" if walk["dead_end"] else "junction",
                      index=len(headings) - 1)
        return result
    corners = walk["corners"]
    if len(headings) < 3:
        if corners:
            # turned at a wall right away and the new leg is not in view yet
            index, square, before = corners[0]
            turn = np.degrees(_angle_diff(walk["end_heading"], before))
            result.update(direction="left" if turn < 0 else "right",
                          shape="sharp" if square else "curve",
                          angle=float(abs(turn)), index=index)
        return result

    # starting direction: average of the first few steps (skip step 0, which is
    # always "straight up" before the walker has lined up with the lanes)
    if corners and corners[0][0] < 4:
        h0 = corners[0][2]  # turned right away: compare with the heading before the turn
    else:
        h0 = np.mean(headings[1:4])
    delta = np.degrees(np.unwrap(np.r_[h0, headings])[1:] - h0)
    peak = int(np.argmax(np.abs(delta)))
    total = delta[peak]
    if abs(total) < TURN_MIN_ANGLE:
        return result

    # image y is down, so a decreasing heading means turning left
    result["direction"] = "left" if total < 0 else "right"
    result["angle"] = float(abs(total))
    if corners:
        result["index"] = corners[0][0]
        result["shape"] = "sharp" if corners[0][1] else "curve"
    else:
        result["index"] = int(np.argmax(np.abs(delta) >= 0.15 * abs(total)))
        result["shape"] = "curve"
    return result


def _smooth(points, k=3):
    if len(points) < k:
        return np.asarray(points, dtype=np.float64)
    pad = np.pad(points, ((k // 2, k // 2), (0, 0)), mode="edge")
    kernel = np.ones(k) / k
    return np.stack([np.convolve(pad[:, i], kernel, mode="valid") for i in range(2)], axis=1)


def _runs(points):
    """Split a list with None gaps into runs of consecutive points."""
    runs, cur = [], []
    for p in points:
        if p is None:
            if len(cur) > 1:
                runs.append(np.array(cur))
            cur = []
        else:
            cur.append(p)
    if len(cur) > 1:
        runs.append(np.array(cur))
    return runs


def detect_path(colorImage):
    """
    Returns a dict (full resolution image coordinates):
      center: Nx2 array, the center path (through turns), or None
      left / right: lists of Nx2 arrays, the lane edges that were seen
      turn: {"direction": straight/left/right/dead end/junction,
             "shape": sharp/curve/None,
             "angle": degrees, "point": (x, y) where the turn starts or None}
      offset: center x at the start minus image center (pixels, + = right)
      end_heading: direction the path leaves in (radians, image coords)
    """
    height, width = colorImage.shape[:2]
    mask = _work_mask(tape_mask(colorImage))
    result = {"center": None, "left": [], "right": [], "offset": None, "end_heading": None,
              "turn": {"direction": "straight", "shape": None, "angle": 0.0, "point": None}}

    start = _find_start(mask)
    if start is None:
        return result

    # smooth the starting point over video frames
    if _state["start_x"] is not None:
        start = (SMOOTHING * _state["start_x"] + (1 - SMOOTHING) * start[0], start[1], start[2])
    _state["start_x"], _state["width"] = start[0], start[2]

    walk = _walk(mask, start)
    decided = walk["dead_end"] or walk["junction"] or walk["corners"]
    if len(walk["centers"]) < (1 if decided else 3):
        return result

    scale = 1.0 / WORK_SCALE
    turn = _analyze_turn(walk)
    center = _smooth(walk["centers"]) * scale

    result["center"] = center
    result["left"] = [_smooth(r) * scale for r in _runs(walk["lefts"])]
    result["right"] = [_smooth(r) * scale for r in _runs(walk["rights"])]
    result["offset"] = float(center[0][0] - width / 2)
    result["end_heading"] = float(walk["end_heading"])
    result["turn"] = {
        "direction": turn["direction"],
        "shape": turn["shape"],
        "angle": turn["angle"],
        "point": tuple(center[turn["index"]].astype(int)) if turn["index"] is not None else None,
    }
    return result


#image is a numpy array
def process_image(inputImage):
    colorImage = inputImage
    path = detect_path(colorImage)

    if path["center"] is None:
        return colorImage

    for run in path["left"] + path["right"]:
        cv.polylines(colorImage, [np.round(run).astype(np.int32)], False, LANE_COLOR, 3, cv.LINE_AA)

    center = np.round(path["center"]).astype(np.int32)
    cv.polylines(colorImage, [center], False, CENTER_COLOR, 3, cv.LINE_AA)
    # arrow at the end of the path, pointing where the path goes next
    if path["turn"]["direction"] not in ("dead end", "junction"):
        tip = center[-1] + 30 * np.array([np.cos(path["end_heading"]), np.sin(path["end_heading"])])
        cv.arrowedLine(colorImage, tuple(center[-1]), tuple(np.round(tip).astype(int)), CENTER_COLOR, 3,
                       cv.LINE_AA, tipLength=0.4)

    turn = path["turn"]
    if turn["direction"] == "straight":
        label = "STRAIGHT"
    elif turn["direction"] == "dead end":
        label = "DEAD END"
        x, y = center[-1]
        cv.line(colorImage, (x - 25, y), (x + 25, y), TURN_COLOR, 5, cv.LINE_AA)
    elif turn["direction"] == "junction":
        label = "T JUNCTION (left or right)"
        x, y = center[-1]
        cv.arrowedLine(colorImage, (x, y), (x - 40, y), TURN_COLOR, 3, cv.LINE_AA, tipLength=0.3)
        cv.arrowedLine(colorImage, (x, y), (x + 40, y), TURN_COLOR, 3, cv.LINE_AA, tipLength=0.3)
    else:
        kind = "90 TURN" if turn["shape"] == "sharp" else "CURVE"
        label = f"{turn['direction'].upper()} {kind} ({turn['angle']:.0f} deg)"
        if turn["point"] is not None:
            cv.circle(colorImage, turn["point"], 8, TURN_COLOR, 3, cv.LINE_AA)
    cv.putText(colorImage, label, (10, 30), cv.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4, cv.LINE_AA)
    cv.putText(colorImage, label, (10, 30), cv.FONT_HERSHEY_SIMPLEX, 0.8, TURN_COLOR, 2, cv.LINE_AA)
    return colorImage
