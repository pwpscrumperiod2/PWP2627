import cv2 as cv
import numpy as np

"""Tape detection and centerline visualization for a two-boundary course.

The detector does not assume that tape is straight or a particular color.
It uses grayscale local contrast to create a tape mask, removes narrow
features such as tile grout, skeletonizes each detected tape strip, and
searches across rows AND columns for pairs of neighboring tape strips.

Colors in process_image():
    green  = detected tape regions
    yellow = centerline of each individual tape strip
    red    = centerline between paired tape boundaries

Public entry points retained:
    tape_mask(colorImage)
    detect_path(colorImage)
    process_image(inputImage)
"""

# ------------------------- Tunable parameters -------------------------

# Local-background morphology kernel. It should be wider than the tape.
BACKGROUND_KERNEL = 51

# Minimum local contrast needed to consider a pixel tape.
MIN_TAPE_CONTRAST = 16

# Width filter in original-image pixels. Grout is usually thinner than tape.
# The threshold changes slightly with image height to account for perspective.
MIN_TAPE_RADIUS_TOP = 2.8
MIN_TAPE_RADIUS_BOTTOM = 3.8

# Ignore the upper part of the image (furniture / distant background).
ROI_TOP = 0.46

# Ignore camera-edge artifacts.
BORDER_MARGIN = 45

# A pair's clear gap must fall within this fraction of the scan dimension.
# These are deliberately broad because perspective changes apparent spacing.
MIN_PAIR_GAP_RATIO = 0.10
MAX_PAIR_GAP_RATIO = 0.95

# Scan every N pixels; smaller values give denser lines but cost more CPU.
SCAN_STEP = 2

# Break a drawn centerline if consecutive scanlines have a large gap.
MAX_SCAN_GAP = 8

# Overlay colors are BGR (OpenCV convention).
TAPE_COLOR = (0, 220, 0)       # green
TAPE_CENTER_COLOR = (0, 255, 255)  # yellow
CORRIDOR_CENTER_COLOR = (0, 0, 255)  # red


# ------------------------- Image segmentation -------------------------

def _gray_image(color_image):
    if color_image.ndim == 2:
        gray = color_image
    else:
        gray = cv.cvtColor(color_image, cv.COLOR_BGR2GRAY)
    return cv.GaussianBlur(gray, (5, 5), 0)


def tape_mask(colorImage):
    """Return a binary mask of tape-like features, independent of tape color.

    Both dark tape (black-hat) and bright tape (top-hat) are considered.
    Thin features are not removed here; that is done in _filter_thin_features.
    """
    gray = _gray_image(colorImage)
    k = max(15, int(BACKGROUND_KERNEL) | 1)
    kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (k, k))

    blackhat = cv.morphologyEx(
        gray, cv.MORPH_BLACKHAT, kernel, borderType=cv.BORDER_REPLICATE
    )
    tophat = cv.morphologyEx(
        gray, cv.MORPH_TOPHAT, kernel, borderType=cv.BORDER_REPLICATE
    )
    contrast = cv.max(blackhat, tophat)

    otsu, _ = cv.threshold(
        contrast, 0, 255, cv.THRESH_BINARY + cv.THRESH_OTSU
    )
    threshold = max(float(otsu), float(MIN_TAPE_CONTRAST))
    _, mask = cv.threshold(contrast, threshold, 255, cv.THRESH_BINARY)

    h, w = mask.shape
    mask[: int(h * ROI_TOP), :] = 0
    if BORDER_MARGIN > 0:
        mask[:, :BORDER_MARGIN] = 0
        mask[:, w - BORDER_MARGIN:] = 0

    # Close tiny breaks along tape without aggressively joining nearby strips.
    mask = cv.morphologyEx(
        mask, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_RECT, (3, 3))
    )
    return mask


def _filter_thin_features(mask):
    """Remove pixels belonging only to narrow lines such as floor grout.

    The distance transform measures the radius of the largest inscribed circle
    at each foreground pixel. A row-dependent cutoff compensates for tape
    becoming smaller toward the top of a front-facing camera image.
    """
    binary = (mask > 0).astype(np.uint8)
    if not np.any(binary):
        return np.zeros_like(mask)

    distance = cv.distanceTransform(binary, cv.DIST_L2, 5)
    h, _ = mask.shape
    row_cutoffs = np.linspace(
        MIN_TAPE_RADIUS_TOP, MIN_TAPE_RADIUS_BOTTOM, h, dtype=np.float32
    )[:, None]
    kept = (distance >= row_cutoffs).astype(np.uint8) * 255

    # Reconnect tiny gaps left by trimming the edges, without restoring thin grout.
    kept = cv.morphologyEx(
        kept, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_RECT, (3, 3))
    )
    return kept


def _clean_tape_mask(mask):
    """Clean the mask while retaining long, curved tape components."""
    filtered = _filter_thin_features(mask)
    if not np.any(filtered):
        return filtered

    count, labels, stats, _ = cv.connectedComponentsWithStats(
        (filtered > 0).astype(np.uint8), connectivity=8
    )
    output = np.zeros_like(filtered)
    for label in range(1, count):
        area = stats[label, cv.CC_STAT_AREA]
        width = stats[label, cv.CC_STAT_WIDTH]
        height = stats[label, cv.CC_STAT_HEIGHT]
        # Discard isolated specks, but allow either horizontal or vertical tape.
        if area >= 12 and max(width, height) >= 8:
            output[labels == label] = 255
    return output


# ------------------------- Tape-strip centerlines -------------------------

def _skeletonize(mask):
    """Morphological skeletonization using standard OpenCV operations."""
    image = ((mask > 0).astype(np.uint8) * 255)
    skeleton = np.zeros_like(image)
    if not np.any(image):
        return skeleton

    cross = cv.getStructuringElement(cv.MORPH_CROSS, (3, 3))
    # Each iteration removes the interior layer and keeps its boundary residue.
    while cv.countNonZero(image):
        eroded = cv.erode(image, cross)
        opened = cv.dilate(eroded, cross)
        residue = cv.subtract(image, opened)
        skeleton = cv.bitwise_or(skeleton, residue)
        image = eroded
    return skeleton


def _runs_1d(values):
    """Return inclusive (start, end) runs of nonzero values in a 1-D array."""
    indices = np.flatnonzero(values)
    if len(indices) == 0:
        return []
    split_at = np.where(np.diff(indices) > 1)[0] + 1
    groups = np.split(indices, split_at)
    return [(int(group[0]), int(group[-1])) for group in groups if len(group)]


def _scan_for_pairs(mask, axis):
    """Find midpoints between adjacent tape strips on rows or columns.

    axis='rows': scan across X at each Y (good for paths running up the image).
    axis='cols': scan across Y at each X (good for paths running sideways).
    """
    h, w = mask.shape
    points = []
    if axis == "rows":
        scan_positions = range(int(h * ROI_TOP), h, SCAN_STEP)
        scan_length = w
    else:
        scan_positions = range(0, w, SCAN_STEP)
        scan_length = h

    min_gap = max(6, int(scan_length * MIN_PAIR_GAP_RATIO))
    max_gap = int(scan_length * MAX_PAIR_GAP_RATIO)

    for position in scan_positions:
        line = mask[position, :] if axis == "rows" else mask[:, position]
        runs = _runs_1d(line)
        if len(runs) < 2:
            continue

        # Pair neighboring strips only. Do not skip over an intervening strip.
        for first, second in zip(runs[:-1], runs[1:]):
            gap = second[0] - first[1] - 1
            if min_gap <= gap <= max_gap:
                midpoint = (first[1] + second[0]) / 2.0
                if axis == "rows":
                    points.append((float(midpoint), float(position), "row"))
                else:
                    points.append((float(position), float(midpoint), "col"))

    return points


def _group_scan_points(points, scan_axis):
    """Group scanline midpoints into continuous polylines."""
    if not points:
        return []

    # Each scan orientation is grouped separately. Sort by the scan coordinate.
    points = sorted(points, key=lambda p: p[1] if scan_axis == "row" else p[0])
    groups = []
    current = []
    previous_scan = None

    for x, y, _ in points:
        scan = y if scan_axis == "row" else x
        if previous_scan is not None and scan - previous_scan > MAX_SCAN_GAP:
            if len(current) >= 8:
                groups.append(np.asarray(current, dtype=np.float32))
            current = []
        current.append((x, y))
        previous_scan = scan

    if len(current) >= 8:
        groups.append(np.asarray(current, dtype=np.float32))
    return groups


def _smooth_polyline(points, window=5):
    points = np.asarray(points, dtype=np.float32)
    if len(points) < window:
        return points
    pad = window // 2
    padded = np.pad(points, ((pad, pad), (0, 0)), mode="edge")
    kernel = np.ones(window, dtype=np.float32) / window
    return np.column_stack([
        np.convolve(padded[:, 0], kernel, mode="valid"),
        np.convolve(padded[:, 1], kernel, mode="valid"),
    ])


def _skeleton_components(skeleton):
    """Convert connected skeleton pixels into drawable point arrays."""
    count, labels, stats, _ = cv.connectedComponentsWithStats(
        (skeleton > 0).astype(np.uint8), connectivity=8
    )
    lines = []
    for label in range(1, count):
        if stats[label, cv.CC_STAT_AREA] < 5:
            continue
        ys, xs = np.where(labels == label)
        # Sorting by Y is a visualization ordering, not a straight-line fit.
        order = np.lexsort((xs, ys))
        lines.append(np.column_stack((xs[order], ys[order])).astype(np.float32))
    return lines


# ------------------------- Public detection API -------------------------

def detect_path(colorImage):
    """Detect every tape strip and paired-corridor centerline in the frame.

    Returns full-resolution coordinates. The legacy keys are retained where
    practical so existing callers can migrate without an immediate crash.
    """
    raw_mask = tape_mask(colorImage)
    clean_mask = _clean_tape_mask(raw_mask)
    skeleton = _skeletonize(clean_mask)

    tape_centerlines = _skeleton_components(skeleton)

    row_points = _scan_for_pairs(clean_mask, "rows")
    col_points = _scan_for_pairs(clean_mask, "cols")
    corridor_centerlines = (
        _group_scan_points(row_points, "row") +
        _group_scan_points(col_points, "col")
    )
    corridor_centerlines = [_smooth_polyline(line) for line in corridor_centerlines]

    # Pick the longest paired centerline as the legacy `center` result.
    center = None
    if corridor_centerlines:
        center = max(corridor_centerlines, key=len)

    h, w = clean_mask.shape
    offset = None
    if center is not None and len(center):
        # Use the centerline point nearest the bottom of the image.
        nearest = center[np.argmax(center[:, 1])]
        offset = float(nearest[0] - w / 2.0)

    return {
        "center": center,
        "left": [],
        "right": [],
        "offset": offset,
        "end_heading": None,
        "turn": {"direction": "not classified", "shape": None,
                 "angle": 0.0, "point": None},
        "mask": clean_mask,
        "skeleton": skeleton,
        "tape_centerlines": tape_centerlines,
        "corridor_centerlines": corridor_centerlines,
    }



def process_image(inputImage):
    """Draw detected tape and centerlines."""

    if inputImage.ndim == 2:
        output = cv.cvtColor(inputImage, cv.COLOR_GRAY2BGR)
    else:
        output = inputImage.copy()

    detection = detect_path(inputImage)
    mask = detection["mask"]

    # Green overlay for detected tape
    tape_pixels = mask > 0

    green_layer = np.zeros_like(output)
    green_layer[:, :] = TAPE_COLOR

    # Blend entire images first, then apply only to tape pixels
    blended = cv.addWeighted(
        output, 0.45,
        green_layer, 0.55,
        0
    )

    output[tape_pixels] = blended[tape_pixels]

    # Yellow: individual tape centerlines
    skeleton_pixels = detection["skeleton"] > 0
    output[skeleton_pixels] = TAPE_CENTER_COLOR

    # Red: centerlines between paired tape boundaries
    for line in detection["corridor_centerlines"]:
        pts = np.round(line).astype(np.int32).reshape(-1, 1, 2)

        if len(pts) >= 2:
            cv.polylines(
                output,
                [pts],
                False,
                CORRIDOR_CENTER_COLOR,
                3,
                cv.LINE_AA
            )

    return output


# Optional diagnostic helper for showing the mask and skeleton separately.
def get_debug_images(inputImage):
    """Return (clean_tape_mask, individual_tape_skeleton) for calibration."""
    raw = tape_mask(inputImage)
    clean = _clean_tape_mask(raw)
    return clean, _skeletonize(clean)

