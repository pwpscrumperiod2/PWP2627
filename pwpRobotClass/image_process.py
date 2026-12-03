import cv2 as cv
import numpy as np

"""
Lane detection for the tape track. Grayscale only (no color), so it keeps
working if the tape color or lighting changes.

Pipeline:
  1. Convert to grayscale and blur lightly.
  2. Black-hat morphology: highlights thin features that are DARKER than the
     floor around them (the tape), regardless of the overall brightness.
  3. Threshold (Otsu with a minimum floor), then an opening to remove the very
     thin tile seams so only the wide tape stripes remain.
  4. Canny + HoughLinesP on that mask.
  5. Throw away near-horizontal segments (cross pieces / end of lane tape) and
     segments that disagree with the main direction of their side.
  6. Split into left (negative slope) and right (positive slope) groups and
     fit one line per side, weighted by length.
  7. If one side is missing, use the last good one from a recent frame, or
     mirror the visible side so a left lane, right lane and center line are
     always drawn when at least one lane is seen.
"""

#### Tunable parameters ####
# black-hat kernel size: must be wider than the tape is (in pixels)
BLACKHAT_SIZE = 31

# minimum black-hat contrast that counts as tape (Otsu can go lower than this)
MIN_TAPE_CONTRAST = 25

# opening kernel: removes features thinner than this (tile seams)
SEAM_KERNEL = 5

# ignore everything above this fraction of the image (background / furniture)
ROI_TOP = 0.25

# ignore this many pixels at the left/right edges (dark border artifacts)
BORDER_MARGIN = 8

# segments lying entirely within this fraction of the left/right edge are
# ignored (camera vignetting shows up there as a fake vertical stripe)
EDGE_ZONE = 0.05

# segments flatter than this (|dy/dx|) are treated as horizontal and ignored
MIN_ABS_SLOPE = 0.3

# segments more than this many degrees from a side's main direction are dropped
ANGLE_TOLERANCE = 12

# how many frames a remembered lane is allowed to be reused for
MEMORY_FRAMES = 10

# smoothing between frames (0 = no smoothing, closer to 1 = smoother/slower)
SMOOTHING = 0.5

LANE_COLOR = (0, 255, 0)
ESTIMATED_COLOR = (0, 200, 255)
CENTER_COLOR = (0, 0, 255)

# lane memory, lanes are stored as (m, b) where x = m*y + b
_state = {"left": None, "right": None, "left_age": 0, "right_age": 0}


def reset_state():
    """Forget the remembered lanes (use between unrelated still images)."""
    _state.update(left=None, right=None, left_age=0, right_age=0)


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

    # region of interest: drop the top of the frame
    height = mask.shape[0]
    mask[: int(height * ROI_TOP), :] = 0
    mask[:, :BORDER_MARGIN] = 0
    mask[:, -BORDER_MARGIN:] = 0
    return mask


def reject_outliers(segments):
    """
    Keep only segments whose angle is close to the dominant (length weighted)
    angle of the group. Removes things like chair legs mixed in with the tape.
    """
    if len(segments) < 2:
        return segments

    segs = np.array(segments, dtype=np.float64)
    angles = np.degrees(np.arctan2(segs[:, 3] - segs[:, 1], segs[:, 2] - segs[:, 0])) % 180
    lengths = np.hypot(segs[:, 2] - segs[:, 0], segs[:, 3] - segs[:, 1])

    # length weighted histogram of angles (5 degree bins), take the peak bin
    hist, edges = np.histogram(angles, bins=36, range=(0, 180), weights=lengths)
    peak = (edges[np.argmax(hist)] + edges[np.argmax(hist) + 1]) / 2

    keep = np.abs(angles - peak) <= ANGLE_TOLERANCE
    return [tuple(s) for s in segs[keep]]


def fit_lane(segments):
    """
    Fit one line through a group of segments.
    Returns (m, b, y_top) with x = m*y + b, or None.
    Uses x as a function of y because lanes are close to vertical.
    """
    if not segments:
        return None

    segments = reject_outliers(segments)

    points = []
    weights = []
    for x1, y1, x2, y2 in segments:
        length = np.hypot(x2 - x1, y2 - y1)
        points.extend([(x1, y1), (x2, y2)])
        weights.extend([length, length])

    points = np.array(points, dtype=np.float64)
    weights = np.array(weights, dtype=np.float64)

    # weighted least squares x = m*y + b
    m, b = np.polyfit(points[:, 1], points[:, 0], 1, w=np.sqrt(weights))
    y_top = int(points[:, 1].min())
    return m, b, y_top


def split_segments(linesP, width):
    left, right = [], []
    # works for both (N, 1, 4) and (N, 4) shaped Hough output
    for x1, y1, x2, y2 in np.asarray(linesP).reshape(-1, 4):
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        if x1 == x2:
            slope = np.inf
        else:
            slope = (y2 - y1) / (x2 - x1)

        if abs(slope) < MIN_ABS_SLOPE:
            continue  # horizontal tape, not a lane edge

        edge = width * EDGE_ZONE
        if max(x1, x2) < edge or min(x1, x2) > width - edge:
            continue  # hugging the image border, vignetting not tape

        mid_x = (x1 + x2) / 2
        # image y grows downward: left lane leans "/" -> negative slope
        if slope < 0 and mid_x < width * 0.75:
            left.append((x1, y1, x2, y2))
        elif slope > 0 and mid_x > width * 0.25:
            right.append((x1, y1, x2, y2))
    return left, right


def _remember(side, fit):
    """Update lane memory for one side, returns the (m, b) to use or None."""
    key_age = side + "_age"
    if fit is not None:
        m, b, _ = fit
        prev = _state[side]
        if prev is not None and _state[key_age] == 0:
            m = SMOOTHING * prev[0] + (1 - SMOOTHING) * m
            b = SMOOTHING * prev[1] + (1 - SMOOTHING) * b
        _state[side] = (m, b)
        _state[key_age] = 0
        return _state[side], False

    _state[key_age] += 1
    if _state[side] is not None and _state[key_age] <= MEMORY_FRAMES:
        return _state[side], True
    _state[side] = None
    return None, True


def _x_at(lane, y):
    m, b = lane
    return m * y + b


def detect_lanes(colorImage):
    """
    Returns a dict with keys left, right, center (each (x1, y1, x2, y2) or None)
    and left_estimated / right_estimated flags.
    """
    height, width = colorImage.shape[:2]
    mask = tape_mask(colorImage)
    edges = cv.Canny(mask, 50, 150)

    linesP = cv.HoughLinesP(
        edges,
        rho=1,
        theta=np.pi / 180,
        threshold=30,
        minLineLength=int(height * 0.08),
        maxLineGap=20,
    )

    left_fit = right_fit = None
    if linesP is not None:
        left_segs, right_segs = split_segments(linesP, width)
        left_fit = fit_lane(left_segs)
        right_fit = fit_lane(right_segs)

    # top of the drawn lines: highest point actually seen on either lane
    tops = [f[2] for f in (left_fit, right_fit) if f is not None]
    y_bottom = height - 1
    y_top = max(min(tops), int(height * ROI_TOP)) if tops else int(height * 0.5)

    left, left_est = _remember("left", left_fit)
    right, right_est = _remember("right", right_fit)

    # one side still missing: mirror the visible side around the image center
    if left is None and right is not None:
        left = (-right[0], width - 1 - right[1])
        left_est = True
    elif right is None and left is not None:
        right = (-left[0], width - 1 - left[1])
        right_est = True

    result = {"left": None, "right": None, "center": None,
              "left_estimated": left_est, "right_estimated": right_est}
    if left is None or right is None:
        return result

    # if the two lines cross inside the drawn region, stop them at the crossing
    dm = left[0] - right[0]
    if abs(dm) > 1e-6:
        y_cross = (right[1] - left[1]) / dm
        if y_top < y_cross < y_bottom:
            y_top = int(y_cross) + 1

    def seg(lane):
        return (int(_x_at(lane, y_bottom)), y_bottom, int(_x_at(lane, y_top)), y_top)

    result["left"] = seg(left)
    result["right"] = seg(right)
    center = ((left[0] + right[0]) / 2, (left[1] + right[1]) / 2)
    result["center"] = seg(center)
    return result


#image is a numpy array
def process_image(inputImage):
    colorImage = inputImage
    lanes = detect_lanes(colorImage)

    if lanes["center"] is None:
        return colorImage

    for side in ("left", "right"):
        x1, y1, x2, y2 = lanes[side]
        color = ESTIMATED_COLOR if lanes[side + "_estimated"] else LANE_COLOR
        cv.line(colorImage, (x1, y1), (x2, y2), color, 3, cv.LINE_AA)

    x1, y1, x2, y2 = lanes["center"]
    cv.line(colorImage, (x1, y1), (x2, y2), CENTER_COLOR, 3, cv.LINE_AA)
    return colorImage
