import cv2 as cv
import numpy as np
from scipy import ndimage

"""
Tape lane midlines for courses with only straight tape: straight lanes,
90 degree turns, junctions and dead ends (no curves). Any tape color.

1. Shrink the frame (speed).
2. Tape = pixels that stand out from the floor around them: more colorful
   (any color), or much darker/lighter and thicker than grout lines.
   Blobs much thicker than tape are dropped, and the tape is redrawn as
   straight segments along its center (this also fills gaps in dashed tape).
3. Every floor pixel finds its closest tape. Where two walls on different
   sides are equally close, that pixel is in the middle of a lane. At a
   junction the midlines of all the lanes meet in the middle.
4. The midlines are straightened into segments and drawn.

process_image(img) -> copy of img with tape (green) and midlines (red) drawn.
"""

# ------------------------- Tunable parameters -------------------------
WORK_WIDTH = 320         # frames are shrunk to this width before processing
MIN_COLOR_DIFF = 8       # tape is this much more colorful than the floor (Lab a/b)...
MIN_LIGHT_DIFF = 40      # ...or this much darker/lighter (Lab L) and thicker than grout
MIN_PIECE = 0.08         # tape pieces at least this long (fraction of width)
MAX_HALF_THICK = 0.025   # tape is at most this half-thick (fraction of width); thicker = not tape
MIN_SEGMENT = 0.08       # shortest straight tape / midline segment (fraction of width)
MAX_GAP = 0.04           # bridge gaps up to this long along a line (fraction of width)
MIN_HALF = 0.03          # lane half-width limits (fraction of width)
MAX_HALF = 0.6
SAME_FACING = -0.5       # walls of one tape: angle between them over ~120 degrees
OTHER_FACING = 0.3       # walls of two tapes: over ~70 degrees
MIN_LINE = 0.06          # drop midline bits shorter than this (fraction of width)

TAPE_COLOR = (0, 255, 0)
MIDLINE_COLOR = (0, 0, 255)


def keep_long(mask, length):
    """Keep only pieces at least `length` pixels long."""
    n, labels, stats, _ = cv.connectedComponentsWithStats(mask)
    keep = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT]) >= length
    keep[0] = False
    return np.where(keep[labels], 255, 0).astype(np.uint8)


def tape_mask(img):
    """Mask (0/255) of tape pixels."""
    h, w = img.shape[:2]
    lab = cv.cvtColor(img, cv.COLOR_BGR2LAB)
    floor = cv.medianBlur(cv.resize(lab, (w // 8, h // 8), interpolation=cv.INTER_AREA), 9)
    diff = lab.astype(np.float32) - cv.resize(floor, (w, h)).astype(np.float32)
    colorful = np.hypot(diff[..., 1], diff[..., 2]) > MIN_COLOR_DIFF
    dark_light = cv.morphologyEx((np.abs(diff[..., 0]) > MIN_LIGHT_DIFF).astype(np.uint8),
                                 cv.MORPH_OPEN, np.ones((3, 3), np.uint8)) > 0   # drops thin grout
    mask = (colorful | dark_light).astype(np.uint8) * 255
    mask = cv.morphologyEx(mask, cv.MORPH_OPEN, np.ones((2, 2), np.uint8))
    # remove anything much thicker than tape (boxes, shoes, chair bases)
    half = cv.distanceTransform(mask, cv.DIST_L2, 3)
    r = 2 * int(MAX_HALF_THICK * w) + 1
    blob = cv.dilate((half > MAX_HALF_THICK * w).astype(np.uint8), cv.getStructuringElement(cv.MORPH_ELLIPSE, (r, r)))
    mask[blob > 0] = 0
    return keep_long(mask, MIN_PIECE * w)


def thin(mask):
    """One-pixel-wide center lines of the tape (morphological skeleton)."""
    skel, img = np.zeros_like(mask), mask.copy()
    k = cv.getStructuringElement(cv.MORPH_CROSS, (3, 3))
    while img.any():
        eroded = cv.erode(img, k)
        skel |= cv.subtract(img, cv.dilate(eroded, k))
        img = eroded
    return skel


def segments(mask, w):
    """Straight segments (Nx4: x1, y1, x2, y2) found in a mask."""
    min_len = MIN_SEGMENT * w
    lines = cv.HoughLinesP(mask, 1, np.pi / 180, threshold=int(min_len * 0.6),
                           minLineLength=int(min_len), maxLineGap=int(MAX_GAP * w))
    return np.zeros((0, 4), int) if lines is None else lines.reshape(-1, 4)


def midlines(mask):
    """Mask (0/255) of lane midlines: pixels with tape walls equally close on two sides."""
    h, w = mask.shape
    dist, (ty, tx) = ndimage.distance_transform_edt(mask == 0, return_indices=True)
    gap = int(MIN_HALF * w) | 1                # tape pieces; nearby fragments count as one
    piece = cv.connectedComponents(cv.dilate(mask, np.ones((gap, gap), np.uint8)))[1][ty, tx]
    out = np.zeros_like(mask)
    for dy, dx in ((0, 1), (1, 0)):            # compare each pixel with its neighbor
        y, x = np.mgrid[0: h - dy, 0: w - dx]
        # closest tape point for the pixel (a) and for its neighbor (b)
        ay, ax = ty[y, x] - y, tx[y, x] - x
        by, bx = ty[y + dy, x + dx] - y, tx[y + dy, x + dx] - x
        d = dist[y, x]
        # the two closest points are far apart and on different sides: a lane middle.
        # Two walls of the same tape must face each other squarely (not a corner);
        # walls of different tapes may meet at an angle (so junctions join up).
        apart = np.hypot(ay - by, ax - bx) > d
        cos = (ay * by + ax * bx) / (d * d + 1e-9)
        same = piece[y, x] == piece[y + dy, x + dx]
        facing = np.where(same, cos < SAME_FACING, cos < OTHER_FACING)
        out[:h - dy, :w - dx] |= ((apart & facing & (d > MIN_HALF * w) & (d < MAX_HALF * w)) * 255).astype(np.uint8)
    return keep_long(cv.dilate(out, np.ones((2, 2), np.uint8)), MIN_LINE * w)


#image is a numpy array
def process_image(inputImage):
    h, w = inputImage.shape[:2]
    small = cv.resize(inputImage, (WORK_WIDTH, WORK_WIDTH * h // w), interpolation=cv.INTER_AREA)

    # straight tape segments, redrawn as clean lines
    tape = segments(thin(tape_mask(small)), WORK_WIDTH)
    clean = np.zeros(small.shape[:2], np.uint8)
    for x1, y1, x2, y2 in tape:
        cv.line(clean, (int(x1), int(y1)), (int(x2), int(y2)), 255, 3)

    # midlines between the tape, straightened into segments
    mids = segments(midlines(clean), WORK_WIDTH)

    out = inputImage.copy()
    s = w / WORK_WIDTH
    for segs, color in ((tape, TAPE_COLOR), (mids, MIDLINE_COLOR)):
        for x1, y1, x2, y2 in segs:
            cv.line(out, (int(x1 * s), int(y1 * s)), (int(x2 * s), int(y2 * s)), color, 4, cv.LINE_AA)
    return out