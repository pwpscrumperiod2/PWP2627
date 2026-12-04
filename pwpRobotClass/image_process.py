import collections

import cv2 as cv
import numpy as np

"""
Lane / path detection for the tape course.

The course is a corridor between two tape lines. It can go straight, turn
90 degrees, or curve. This module finds the two lanes, the center line between
them, and follows the corridor through turns.

No specific tape color is assumed. Tape is found by two cues:
  - grayscale contrast: tape darker than the floor around it (black-hat)
  - saturation: tape that is more colorful than the gray/beige floor, whatever
    its hue (blue, red, green...). Set USE_SATURATION = False to use the
    grayscale cue only.

Pipeline (detect_path):
  1. TAPE MASK: both cues combined, thin tile seams and small specks removed,
     background above ROI_TOP ignored.
  2. NEAR LANES (as in lane_detection.py): Hough line segments are split into
     left and right lanes, stray segments are rejected with a weighted median,
     and each lane becomes one straight line. Lanes are smoothed over video
     frames and kept for a few frames if they briefly disappear.
  3. WALK: starting between the near lanes, step along the corridor:
       - re-center between the tapes (across an image row, or a column once the
         path runs sideways after a turn). If only one lane is visible, use the
         expected corridor width (it shrinks linearly up the image).
       - the heading follows the direction actually moved, so the walk bends
         along curves.
       - if a straight lane suddenly ends (open floor where it should be)
         while the other lane goes on, that is a 90 degree turn to that side.
         This finds corners whose end wall is too far or thin to see.
       - if tape blocks the way: measure the direction of that tape (the
         "wall") and look both ways along it:
           both ends closed -> DEAD END
           both ends open   -> T JUNCTION (or tape across the path)
           one end open     -> turn that way. A wall square to the path is a
                               90 degree corner, a slanted one is a curve.
  4. TURN: straight / left / right (90 degree turn or curve) / dead end /
     junction, from the corners and the heading change along the walk.
  If the walk fails, the straight near lanes and their center line are used.

process_image draws: lanes (green), center path with an arrow (red), turn
marker and label (magenta). The label is the most common one over the last few
frames so it does not flicker.
"""

# ------------------------- Tunable parameters -------------------------

# --- tape mask ---
USE_SATURATION = True    # also detect colorful tape by saturation (any hue)
SAT_MIN = 70             # saturation (0-255) that counts as colorful tape
VAL_MIN = 45             # ignore very dark pixels for the saturation cue
BLACKHAT_SIZE = 31       # grayscale cue: kernel must be wider than the tape
MIN_TAPE_CONTRAST = 25   # grayscale cue: minimum darkness vs. surroundings
SEAM_KERNEL = 3          # remove features thinner than this (tile seams)
ROI_TOP = 0.25           # ignore everything above this fraction of the image
BORDER_MARGIN = 24       # grayscale cue: ignore image sides (vignetting)
MIN_BLOB_SIZE = 12       # drop mask blobs smaller than this (work pixels)
GAP_CLOSE = 4            # bridge gaps up to this long in crossing tape (work px)

# --- near lanes (Hough, from lane_detection.py) ---
LANE_TOP = 0.42          # reference row for the lane line model (fraction of h)
HOUGH_THRESHOLD = 25
HOUGH_MIN_LENGTH = 30
HOUGH_MAX_GAP = 65
NEAR_ROWS = 0.6          # below this row (fraction of h) tape is wide, so...
NEAR_MIN_THICKNESS = 7   # ...thinner features (tile seams, cracks) are ignored
LANE_SMOOTHING = 0.65    # weight of the previous frame's lane (0 = none)
LANE_HOLD_FRAMES = 5     # keep a lane this many frames after losing it

# --- walk ---
WORK_SCALE = 0.5         # the walk runs on a downscaled mask for speed
START_SEARCH_TOP = 0.3   # start of the walk must be below this row (fraction)
START_MIN_WIDTH = 0.25   # corridor at the start at least this wide (fraction of w)
MAX_LANE_RUN = 0.25      # longer tape piece in one row = crossing tape, not lane
STEP_FRACTION = 0.25     # step length as a fraction of the corridor width
HEADING_GAIN = 0.6       # how quickly the heading follows the path (0..1)
TURN_FAN_MIN = 40        # if no wall direction: look for an opening this far...
TURN_FAN_MAX = 110       # ...up to this far to the side (never backwards)
FAN_STEP = 5
WALL_RAY_SPREADS = (25, 45, 65)  # rays this far left/right of the heading measure a wall
WALL_SQUARE_TOLERANCE = 25  # wall within this of perpendicular = 90 deg corner
WALL_SQUARE_TOLERANCE_STRAIGHT = 45  # same, when the wall is a straight tape
EDGE_MARGIN = 16         # no wall decisions this close to the view edge (work px)
DEAD_END_RATIO = 0.9    # tape along the wall closer than this x width = closed
MIN_STEP = 2
MAX_STEP = 12
MIN_WIDTH = 6            # stop when the corridor is narrower than this (work px)
MAX_LOST_STEPS = 15      # after a turn, give up if the new leg is not found
LANE_JUMP = 0.15         # a lane hit this far (x width) from where the lane was
                         # heading is something else (chair leg, other tape)
LANE_STRAIGHT_TOL = 1.5  # lane hits within this of a line = straight lane (work px)
LANE_CORNER_JUMP = 12    # a straight lane whose last hit jumps this far: corner
LANE_GONE = 0.75         # no tape this far (x width) where a lane should be (~0.5)
LANE_END_STEPS = 2       # a lane that was seen, then is missing (open floor) this
                         # many steps while the other lane continues = side turn
MAX_STEPS = 120

# --- turn classification / display ---
TURN_MIN_ANGLE = 30      # total heading change below this counts as straight
LABEL_HISTORY = 5        # frames used to steady the on-screen label

LANE_COLOR = (0, 255, 0)
CENTER_COLOR = (0, 0, 255)
TURN_COLOR = (255, 0, 255)

# memory between video frames
_state = {}


def reset_state():
    """Forget everything remembered from previous frames (use between unrelated
    still images)."""
    _state.clear()
    _state.update(left=None, right=None, left_missed=0, right_missed=0,
                  start_x=None, width=None,
                  labels=collections.deque(maxlen=LABEL_HISTORY))


reset_state()


# ------------------------- Tape mask -------------------------

def tape_mask(colorImage):
    """Full-resolution mask (0/255) of tape pixels."""
    h, w = colorImage.shape[:2]
    gray = cv.cvtColor(colorImage, cv.COLOR_BGR2GRAY)
    gray = cv.GaussianBlur(gray, (5, 5), 0)

    # grayscale cue: bright where something is darker than its surroundings
    kernel = cv.getStructuringElement(cv.MORPH_RECT, (BLACKHAT_SIZE, BLACKHAT_SIZE))
    # replicate the border so the image edge is not mistaken for a dark stripe
    blackhat = cv.morphologyEx(gray, cv.MORPH_BLACKHAT, kernel, borderType=cv.BORDER_REPLICATE)
    otsu, _ = cv.threshold(blackhat, 0, 255, cv.THRESH_BINARY + cv.THRESH_OTSU)
    _, mask = cv.threshold(blackhat, max(otsu, MIN_TAPE_CONTRAST), 255, cv.THRESH_BINARY)
    mask[:, :BORDER_MARGIN] = 0
    mask[:, w - BORDER_MARGIN:] = 0

    # saturation cue: colorful tape of any hue (the floor is nearly gray)
    if USE_SATURATION:
        hsv = cv.cvtColor(colorImage, cv.COLOR_BGR2HSV)
        colorful = cv.inRange(hsv, (0, SAT_MIN, VAL_MIN), (179, 255, 255))
        mask = cv.bitwise_or(mask, colorful)

    # remove thin tile seams / speckle, keep the wide tape
    mask = cv.morphologyEx(mask, cv.MORPH_OPEN, np.ones((SEAM_KERNEL, SEAM_KERNEL), np.uint8))
    mask[: int(h * ROI_TOP), :] = 0

    # close to the robot the tape is wide: drop thin lines there (tile seams)
    near = int(h * NEAR_ROWS)
    kernel = np.ones((NEAR_MIN_THICKNESS, NEAR_MIN_THICKNESS), np.uint8)
    mask[near:] = cv.morphologyEx(mask, cv.MORPH_OPEN, kernel)[near:]
    return mask


def _work_mask(mask):
    """Downscale (keeping any tape pixel), close small gaps, drop small blobs."""
    h, w = mask.shape
    small = cv.resize(mask, (int(w * WORK_SCALE), int(h * WORK_SCALE)), interpolation=cv.INTER_AREA)
    small = (small > 0).astype(np.uint8)
    small = cv.dilate(small, np.ones((3, 3), np.uint8))
    # bridge small gaps along thin far crossing tape (horizontal only, so
    # nothing is joined across the corridor)
    small = cv.morphologyEx(small, cv.MORPH_CLOSE, np.ones((1, GAP_CLOSE), np.uint8))

    n, labels, stats, _ = cv.connectedComponentsWithStats(small, connectivity=8)
    size = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT])
    keep = size >= MIN_BLOB_SIZE
    keep[0] = False  # background label
    return keep[labels].astype(np.uint8)


# ------------------------- Near lanes (Hough) -------------------------
# A lane line is stored as (bottom_x, top_x): its x at the bottom row and at
# the LANE_TOP row of the full-resolution image.

def _weighted_median(values, weights):
    values = np.asarray(values, dtype=float)
    weights = np.asarray(weights, dtype=float)
    order = np.argsort(values)
    values, weights = values[order], weights[order]
    index = np.searchsorted(np.cumsum(weights), weights.sum() / 2)
    return float(values[min(index, len(values) - 1)])


def _representative_line(segments, width):
    """One line from many segments; stray segments are rejected first."""
    if not segments:
        return None
    base = np.array([s[0] for s in segments])
    tips = np.array([s[1] for s in segments])
    weights = np.array([s[2] for s in segments])
    median = _weighted_median(base, weights)
    deviations = np.abs(base - median)
    allowed = max(width * 0.08, 2.5 * _weighted_median(deviations, weights))
    accepted = deviations <= allowed
    if not np.any(accepted):
        return None
    return (float(np.average(base[accepted], weights=weights[accepted])),
            float(np.average(tips[accepted], weights=weights[accepted])))


def _hough_lanes(mask):
    """Left and right near lanes as (bottom_x, top_x), or None."""
    h, w = mask.shape
    edges = cv.Canny(mask, 50, 150)
    region = np.zeros_like(edges)
    corners = np.array([[(0, h - 1), (int(w * 0.08), int(h * ROI_TOP)),
                         (int(w * 0.92), int(h * ROI_TOP)), (w - 1, h - 1)]], dtype=np.int32)
    cv.fillPoly(region, corners, 255)
    edges = cv.bitwise_and(edges, region)

    lines = cv.HoughLinesP(edges, 1, np.pi / 180, threshold=HOUGH_THRESHOLD,
                           minLineLength=HOUGH_MIN_LENGTH, maxLineGap=HOUGH_MAX_GAP)
    if lines is None:
        return None, None

    bottom_y = h - 1
    top_y = h * LANE_TOP
    left, right = [], []
    for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4).astype(float):
        dy = y2 - y1
        dx = x2 - x1
        length = float(np.hypot(dx, dy))
        if abs(dy) < 10 or abs(dy) / length < 0.30:
            continue  # near-horizontal: crossing tape, not a lane
        change = dx / dy
        bottom_x = x1 + change * (bottom_y - y1)
        top_x = x1 + change * (top_y - y1)
        # avoid extrapolating short segments into implausible lane lines
        # (wide limits: a low camera close to a lane sees it very slanted)
        if not (-1.0 * w <= bottom_x <= 2.0 * w):
            continue
        if not (-0.5 * w <= top_x <= 1.5 * w):
            continue
        if bottom_x < 0.45 * w and top_x < 0.62 * w and bottom_x <= top_x + 0.14 * w:
            left.append((bottom_x, top_x, length))
        elif bottom_x > 0.55 * w and top_x > 0.38 * w and bottom_x >= top_x - 0.14 * w:
            right.append((bottom_x, top_x, length))
    return _representative_line(left, w), _representative_line(right, w)


def _stabilize(side, current):
    """Smooth a lane over frames; keep the old one for a few missed frames."""
    previous = _state[side]
    if current is None:
        _state[side + "_missed"] += 1
        if _state[side + "_missed"] > LANE_HOLD_FRAMES:
            _state[side] = None
        return _state[side]
    if previous is not None:
        current = (LANE_SMOOTHING * previous[0] + (1 - LANE_SMOOTHING) * current[0],
                   LANE_SMOOTHING * previous[1] + (1 - LANE_SMOOTHING) * current[1])
    _state[side] = current
    _state[side + "_missed"] = 0
    return current


def _lane_x(line, y, h):
    """x of a lane line at row y (full resolution)."""
    bottom_x, top_x = line
    bottom_y, top_y = h - 1, h * LANE_TOP
    return bottom_x + (top_x - bottom_x) * (bottom_y - y) / (bottom_y - top_y)


def _lanes_plausible(left, right, w, h):
    """Both lanes present and they do not cross in the lower image."""
    if left is None or right is None:
        return False
    return (_lane_x(right, h - 1, h) - _lane_x(left, h - 1, h) > w * 0.15 and
            _lane_x(right, h * LANE_TOP, h) - _lane_x(left, h * LANE_TOP, h) > w * 0.04)


def _start_from_lanes(left, right, w, h):
    """
    Start of the walk from the near lanes: the lowest row where both lanes are
    inside the image. Returns (x, y, width, heading) in full resolution or None.
    """
    for y in range(h - 1, int(h * START_SEARCH_TOP), -4):
        lx, rx = _lane_x(left, y, h), _lane_x(right, y, h)
        if lx >= 0 and rx <= w - 1 and rx - lx > START_MIN_WIDTH * w:
            ahead = y - 20
            cx0 = (lx + rx) / 2
            cx1 = (_lane_x(left, ahead, h) + _lane_x(right, ahead, h)) / 2
            heading = float(np.arctan2(ahead - y, cx1 - cx0))
            return (lx + rx) / 2, float(y), rx - lx, heading
    return None


# ------------------------- Walk -------------------------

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
    """
    Fallback start when the near lanes are not both found: scan rows from the
    bottom up for lane tape left and right of center (work resolution).
    Returns (x, y, width, heading) or None.
    """
    h, w = mask.shape
    guess = int(np.clip(_state["start_x"], 0, w - 1)) if _state["start_x"] is not None else w // 2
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
                return (lx + rx) / 2.0, float(y), float(rx - lx), -np.pi / 2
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
    return x, float(y), float(width), -np.pi / 2


def _angle_diff(a, b):
    """Signed smallest difference a - b (radians)."""
    return (a - b + np.pi) % (2 * np.pi) - np.pi


def _wall_direction(mask, pos, heading, width, y_min):
    """
    When the way ahead is blocked, measure the direction of the blocking tape:
    cast two rays from pos, a bit left and right of the heading, and join the
    two points where they hit tape. Returns (wall angle in radians, straight)
    or (None, False). straight: the hit straight ahead lies on the same line,
    so the wall is straight tape (a corner), not a curving lane.
    (All rays start at pos, inside the corridor, so none can start beyond a
    thin wall.)
    """
    reach = int(2 * width) + 5
    for i, spread_deg in enumerate(WALL_RAY_SPREADS):
        # wider rays if one slips through a gap (dashed or worn tape)
        spread = np.radians(spread_deg)
        d, tape, ends = _cast(mask, pos, np.array([heading - spread, heading, heading + spread]),
                              reach, y_min)
        if not (tape[0] and tape[2]):
            continue
        wall = ends[2] - ends[0]
        length = np.hypot(*wall)
        if length < 1:
            continue
        straight = False
        if tape[1]:
            rel = ends[1] - ends[0]
            off_line = abs(wall[0] * rel[1] - wall[1] * rel[0]) / length
            straight = off_line <= max(2.0, 0.1 * length)
        if i > 0 and not straight:
            continue  # wide rays: only trust a straight wall
        return float(np.arctan2(wall[1], wall[0])), straight
    return None, False


def _walk(mask, start):
    """Follow the corridor from start = (x, y, width, heading), work resolution."""
    h, w = mask.shape
    y_min = int(h * ROI_TOP)
    x, y, width, heading = start
    pos = np.array([x, y], dtype=np.float64)
    max_len = int(np.hypot(h, w))
    turn_fan = np.radians(np.r_[np.arange(-TURN_FAN_MAX, -TURN_FAN_MIN + 1, FAN_STEP),
                                np.arange(TURN_FAN_MIN, TURN_FAN_MAX + 1, FAN_STEP)])

    centers, lefts, rights, headings, widths = [], [], [], [], []
    corners = []  # (index, square corner?, heading before) where we turned at a wall
    last_vertical = True  # the start width was measured across an image row
    remeasure = False   # True right after a turn: corridor width must be measured again
    remeasure_from = 0
    dead_end = False
    junction = False
    width_hist = []     # (y, width) of recent two-sided row measurements
    lost = 0
    seen = [0, 0]       # steps the tape on each side (row cut) was found
    lane_hist = ([], [])  # recent (y, x) lane hits on each side (row cuts)
    _, pieces = cv.connectedComponents(mask, connectivity=8)  # separate tape pieces

    def piece(point):
        return pieces[int(np.clip(round(point[1]), 0, h - 1)), int(np.clip(round(point[0]), 0, w - 1))]

    def straight_lane(hist):
        # the lane hits just before it ended lie on a straight line (a
        # curve's lane bends gradually). The very last hit may already be on
        # the corner: then it jumps away abruptly from the straight lane.
        for window, last in ((hist[-4:], None), (hist[-4:-1], hist[-1] if hist else None)):
            if len(window) < 3:
                continue
            ys, xs = np.array(window).T
            if np.ptp(ys) <= 1:
                continue
            coef = np.polyfit(ys, xs, 1)
            if float(np.abs(xs - np.polyval(coef, ys)).max()) > LANE_STRAIGHT_TOL:
                continue
            if last is None or abs(last[1] - np.polyval(coef, last[0])) > LANE_CORNER_JUMP:
                return True
        return False
    missing = [0, 0]    # consecutive steps with open floor where that tape was
    missing_from = [0, 0]

    # lane hits and corridor widths on a few rows behind the start, so a lane
    # that ends right after the start (a corner close ahead) is still
    # recognized, and the width can be predicted from the first step
    if abs(np.sin(heading)) >= abs(np.cos(heading)):
        back = np.array([np.cos(heading), np.sin(heading)]) / abs(np.sin(heading))
        for dy in (3 * MAX_STEP, 2 * MAX_STEP, MAX_STEP):
            p = pos - back * dy
            if not (0 <= p[0] < w and p[1] < h) or mask[int(p[1]), int(p[0])]:
                continue
            d, tape, ends = _cast(mask, p, np.array([np.pi, 0.0]), int(width * 1.5) + 5, y_min)
            for k in (0, 1):
                if tape[k]:
                    lane_hist[k].append((p[1], ends[k][0]))
                    seen[k] += 1
            if tape[0] and tape[1] and 0.5 * width < d[0] + d[1] + 2 < 1.6 * width:
                width_hist.append((p[1], d[0] + d[1] + 2))  # for the perspective width model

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
        if vertical and not remeasure and len(width_hist) >= 3:
            # perspective: corridor width shrinks linearly going up the image,
            # so predict it from the recent two-sided measurements
            ys, ws = np.array(width_hist[-6:]).T
            if np.ptp(ys) > 1:
                a, b = np.polyfit(ys, ws, 1)
                width = float(max(a * pos[1] + b, MIN_WIDTH))
        reach = max_len if remeasure else int(width * 1.5) + 5
        d, tape, ends = _cast(mask, pos, side, reach, y_min)
        axis = np.array([np.cos(side[1]), np.sin(side[1])])  # from side 0 toward side 1
        # which cast is on the walker's left: cross(heading, axis) > 0 means side 1 is right
        hdir = np.array([np.cos(heading), np.sin(heading)])
        one_is_right = hdir[0] * axis[1] - hdir[1] * axis[0] > 0
        p0 = p1 = None

        # reject a lane hit far from where that lane was heading. If the hit
        # is further out than expected, the lane bent away (turned outward).
        bent_away = [False, False]
        if vertical and not remeasure:
            tape = tape.copy()
            for k in (0, 1):
                hist = lane_hist[k]
                if tape[k] and len(hist) >= 3:
                    ys, xs = np.array(hist[-4:]).T
                    if np.ptp(ys) > 1:
                        a, b = np.polyfit(ys, xs, 1)
                        jump = ends[k][0] - (a * pos[1] + b)
                        if abs(jump) > LANE_JUMP * width:
                            tape[k] = False
                            # side 0 looks toward -x, side 1 toward +x. Only
                            # the same piece of tape as the lane counts (not a
                            # chair leg or other object beside it).
                            outward = (jump < 0) if k == 0 else (jump > 0)
                            last = (hist[-1][1], hist[-1][0])
                            bent_away[k] = outward and piece(ends[k]) == piece(last)
                if tape[k]:
                    hist.append((pos[1], ends[k][0]))
        else:
            lane_hist[0].clear()
            lane_hist[1].clear()

        # a lane that ends while the other one continues (open floor where the
        # lane should be) is the entrance of a side turn. This also finds far
        # corners whose end wall is too thin to see.
        lane_end = None
        if vertical and not remeasure:
            for k in (0, 1):
                if tape[k]:
                    seen[k] += 1
                    missing[k] = 0
                elif (seen[k] >= 2 and straight_lane(lane_hist[k]) and
                      ((d[k] >= LANE_GONE * width and tape[1 - k]) or
                       (bent_away[k] and (tape[1 - k] or d[1 - k] < reach)))):
                    # open floor where the lane was while the other lane goes
                    # on, or the lane visibly bent outward (the other lane may
                    # then be out of the picture)
                    if missing[k] == 0:
                        missing_from[k] = len(centers)
                    missing[k] += 1
                    if missing[k] >= LANE_END_STEPS:
                        lane_end = k
                else:
                    missing[k] = 0

        both = tape[0] and tape[1]
        jumped = False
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
                if headings:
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

        if lane_end is not None:
            # turn toward the open side, at the row where the lane ended
            index = min(missing_from[lane_end], len(centers) - 1)
            corners.append((index, True, heading))
            turn_by = np.sign(_angle_diff(side[lane_end], heading)) * np.pi / 2
            heading += turn_by
            headings[-1] = heading
            remeasure = True
            remeasure_from = len(centers)
            seen, missing = [0, 0], [0, 0]
            pos = pos + MIN_STEP * np.array([np.cos(heading), np.sin(heading)])
            continue

        # 3. step forward; if tape blocks the way, decide at the wall
        step = float(np.clip(STEP_FRACTION * width, MIN_STEP, MAX_STEP))
        if remeasure:
            step = MIN_STEP  # small steps until the new leg of the corridor is found
        ahead, ahead_tape, _ = _cast(mask, pos, heading, int(2 * step) + 2, y_min)
        if ahead[0] < 1.5 * step:
            if not ahead_tape[0]:
                break  # reached the edge of the image / region of interest
            if (pos[1] - y_min < EDGE_MARGIN or pos[0] < EDGE_MARGIN or
                    pos[0] > w - 1 - EDGE_MARGIN):
                break  # too close to the edge of the view to judge the tape ahead
            wall, straight_wall = _wall_direction(mask, pos, heading, width, y_min)
            if wall is not None:
                # look both ways along the wall: an end is open if the way
                # along the wall is not closed off by tape close by
                options = np.array([wall, wall + np.pi])
                rel = np.array([_angle_diff(o, heading) for o in options])
                dists, ends_tape, _ = _cast(mask, pos, options, max_len, y_min)
                closed = ends_tape & (dists < DEAD_END_RATIO * width)
                backward = np.abs(rel) > np.radians(TURN_FAN_MAX)
                is_open = ~closed & ~backward & (dists >= 2 * step)
                if not is_open.any():
                    # a dead end only if tape closes both ways; otherwise the
                    # corridor just runs out of view here
                    dead_end = bool(np.all(closed | backward))
                    break
                if is_open.all():
                    junction = True  # T junction / tape across the path
                    break
                best = int(np.argmax(is_open))
                turn_by = rel[best]
                # 90 degree corner: the wall is square to the path. Perspective
                # makes a square corner look slanted near the image sides, so
                # a straight wall gets a wider tolerance.
                off_square = abs(abs(np.degrees(turn_by)) - 90)
                square = off_square < (WALL_SQUARE_TOLERANCE_STRAIGHT if straight_wall
                                       else WALL_SQUARE_TOLERANCE)
            else:
                dists, fan_tape, _ = _cast(mask, pos, heading + turn_fan, max_len, y_min)
                best = int(np.argmax(dists))
                if dists[best] < 2 * step:
                    dead_end = bool(np.all(fan_tape))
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
    """Classify the walked path: straight, left/right 90 degree turn or curve,
    dead end or junction."""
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

    # starting direction: the heading before an early first turn, otherwise
    # the average of the first few steps
    early_corner = bool(corners) and corners[0][0] < 4
    h0 = corners[0][2] if early_corner else np.mean(headings[1:4])
    delta = np.degrees(np.unwrap(np.r_[h0, headings])[1:] - h0)
    if not early_corner:
        # the first heading is only the starting guess (straight up when no
        # near lanes were found), not a measured direction of the path
        delta[0] = 0.0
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
    points = np.asarray(points, dtype=np.float64)
    if len(points) < k:
        return points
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


# ------------------------- Public API -------------------------

def detect_path(colorImage):
    """
    Returns a dict (full resolution image coordinates):
      center: Nx2 array, the center path (through turns), or None
      left / right: lists of Nx2 arrays, the lane lines/edges that were seen
      turn: {"direction": straight/left/right/dead end/junction,
             "shape": sharp/curve/None,
             "angle": degrees, "point": (x, y) where the turn starts or None}
      offset: center x at the bottom of the path minus image center
              (pixels, + = path is right of the robot)
      end_heading: direction the path leaves in (radians, image coords)
      near_lanes: (left, right) straight near lanes as (bottom_x, top_x) or None
    """
    h, w = colorImage.shape[:2]
    full_mask = tape_mask(colorImage)
    mask = _work_mask(full_mask)
    result = {"center": None, "left": [], "right": [], "offset": None, "end_heading": None,
              "turn": {"direction": "straight", "shape": None, "angle": 0.0, "point": None},
              "near_lanes": (None, None)}

    # near lanes, smoothed over frames
    left_line, right_line = _hough_lanes(full_mask)
    left_line = _stabilize("left", left_line)
    right_line = _stabilize("right", right_line)
    result["near_lanes"] = (left_line, right_line)
    plausible = _lanes_plausible(left_line, right_line, w, h)

    # where the walk starts: between the near lanes if possible
    start_full = _start_from_lanes(left_line, right_line, w, h) if plausible else None
    if start_full is not None:
        x, y, width, heading = start_full
        start = (x * WORK_SCALE, y * WORK_SCALE, width * WORK_SCALE, heading)
    else:
        start = _find_start(mask)

    walk = None
    if start is not None:
        _state["start_x"], _state["width"] = start[0], start[2]
        walk = _walk(mask, start)
        decided = walk["dead_end"] or walk["junction"] or walk["corners"]
        if len(walk["centers"]) < (1 if decided else 3):
            walk = None

    if walk is None:
        # fallback: the straight near lanes and their center line
        if not plausible:
            return result
        y0, y1 = h - 1, h * LANE_TOP
        lane_pts = [np.array([[_lane_x(line, y0, h), y0], [_lane_x(line, y1, h), y1]])
                    for line in (left_line, right_line)]
        center = (lane_pts[0] + lane_pts[1]) / 2
        result.update(center=center, left=[lane_pts[0]], right=[lane_pts[1]],
                      offset=float(center[0][0] - w / 2),
                      end_heading=float(np.arctan2(center[1][1] - center[0][1],
                                                   center[1][0] - center[0][0])))
        return result

    scale = 1.0 / WORK_SCALE
    turn = _analyze_turn(walk)
    center = _smooth(walk["centers"]) * scale
    lefts = [_smooth(r) * scale for r in _runs(walk["lefts"])]
    rights = [_smooth(r) * scale for r in _runs(walk["rights"])]
    turn_point = tuple(center[turn["index"]].astype(int)) if turn["index"] is not None else None

    if start_full is not None:
        # connect the bottom of the image to the start of the walk along the
        # near lanes, so the lanes and center line always reach the robot
        y_start = start_full[1]
        lefts.insert(0, np.array([[_lane_x(left_line, h - 1, h), h - 1],
                                  [_lane_x(left_line, y_start, h), y_start]]))
        rights.insert(0, np.array([[_lane_x(right_line, h - 1, h), h - 1],
                                   [_lane_x(right_line, y_start, h), y_start]]))
        bottom_center = (_lane_x(left_line, h - 1, h) + _lane_x(right_line, h - 1, h)) / 2
        if y_start < h - 2:
            center = np.vstack([[[bottom_center, h - 1]], center])

    result.update(center=center, left=lefts, right=rights,
                  offset=float(center[0][0] - w / 2),
                  end_heading=float(walk["end_heading"]))
    result["turn"] = {"direction": turn["direction"], "shape": turn["shape"],
                      "angle": turn["angle"], "point": turn_point}
    return result


def _label(turn):
    if turn["direction"] == "straight":
        return "STRAIGHT"
    if turn["direction"] == "dead end":
        return "DEAD END"
    if turn["direction"] == "junction":
        return "T JUNCTION"
    kind = "90 TURN" if turn["shape"] == "sharp" else "CURVE"
    return f"{turn['direction'].upper()} {kind}"


#image is a numpy array
def process_image(inputImage):
    colorImage = inputImage
    path = detect_path(colorImage)

    if path["center"] is None:
        _state["labels"].append(None)
        return colorImage

    h, w = colorImage.shape[:2]
    for run in path["left"] + path["right"]:
        cv.polylines(colorImage, [np.round(run).astype(np.int32)], False, LANE_COLOR, 3, cv.LINE_AA)

    center = np.round(path["center"]).astype(np.int32)
    cv.polylines(colorImage, [center], False, CENTER_COLOR, 3, cv.LINE_AA)

    turn = path["turn"]
    end = center[-1]
    if turn["direction"] == "dead end":
        cv.line(colorImage, (int(end[0]) - 25, int(end[1])), (int(end[0]) + 25, int(end[1])),
                TURN_COLOR, 5, cv.LINE_AA)
    elif turn["direction"] == "junction":
        for dx in (-40, 40):
            cv.arrowedLine(colorImage, (int(end[0]), int(end[1])), (int(end[0]) + dx, int(end[1])),
                           TURN_COLOR, 3, cv.LINE_AA, tipLength=0.3)
    else:
        # arrow at the end of the path, pointing where the path goes next
        tip = end + 30 * np.array([np.cos(path["end_heading"]), np.sin(path["end_heading"])])
        cv.arrowedLine(colorImage, (int(end[0]), int(end[1])),
                       (int(round(tip[0])), int(round(tip[1]))), CENTER_COLOR, 3,
                       cv.LINE_AA, tipLength=0.4)
        if turn["point"] is not None and turn["direction"] != "straight":
            cv.circle(colorImage, (int(turn["point"][0]), int(turn["point"][1])), 8,
                      TURN_COLOR, 3, cv.LINE_AA)

    # steady label: most common over the last few frames (ties: newest wins)
    _state["labels"].append(_label(turn))
    recent = [lab for lab in _state["labels"] if lab is not None]
    counts = collections.Counter(recent)
    best = max(counts.values())
    label = next(lab for lab in reversed(recent) if counts[lab] == best)
    cv.putText(colorImage, label, (10, 30), cv.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4, cv.LINE_AA)
    cv.putText(colorImage, label, (10, 30), cv.FONT_HERSHEY_SIMPLEX, 0.8, TURN_COLOR, 2, cv.LINE_AA)
    return colorImage
