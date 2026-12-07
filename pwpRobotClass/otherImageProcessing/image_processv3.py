#web claude v2

import cv2 as cv
import numpy as np
from scipy import ndimage

"""
Tape lane midlines, including junctions. Works with any tape color.

1. Tape mask: pixels that stand out from the floor around them (darker,
   lighter or more colorful, any color). Each separate piece gets its own label.
2. Every floor pixel finds the tape piece it is closest to.
3. A pixel is on a midline where two different pieces are equally close and
   on different sides of it, or where two facing walls of the same piece are
   (the lane between them).

This draws a midline down every lane. At a junction the midlines of the lanes
that meet there join up in the middle on their own.

process_image(img) -> image with tape (green) and midlines (red) drawn.
analyze(img)       -> {"mask", "midlines", "steer"}.
"""

# ------------------------- Tunable parameters -------------------------
ROI_TOP = 0.30               # ignore the top of the image (furniture, walls); fraction of height
MIN_LIGHT_DIFF = 40          # tape is this much darker/lighter than the floor (Lab L, 0-255)...
MIN_COLOR_DIFF = 8           # ...or this much more colorful (Lab a/b distance). Floor/grout: < 20 and < 5
MIN_THICK = 5                # dark/light (colorless) tape must be at least this thick; grout is ~3 px
FLOOR_BLUR = 9               # floor estimate blur (at 1/8 size); must be wider than the tape
MIN_PIECE = 0.05             # tape pieces must be at least this long (fraction of image width)
MIN_HALF = 0.04              # lane half-width limits (fraction of image width):
MAX_HALF = 1.0               #   tape closer or farther than this is not a lane edge
OPPOSITE = 0.6               # the two tapes must be on different sides (cosine of the angle between them)
SAME_PIECE = -0.5            # two walls of the same tape piece must face each other (cosine)
SCALE = 3                    # find midlines at 1/SCALE resolution (speed)
MIN_LINE = 0.03              # drop midline bits shorter than this fraction of the image height

LANE_COLOR = (0, 255, 0)
CENTER_COLOR = (0, 0, 255)


def tape_mask(img):
    """Mask (0/255) of tape: anything more colorful than the floor around it (any
    color), or much darker/lighter and thicker than grout. Keeps only long pieces."""
    h, w = img.shape[:2]
    lab = cv.cvtColor(img, cv.COLOR_BGR2LAB)
    # floor estimate: heavy median blur at 1/8 size (wider than the tape, so tape is ignored)
    floor = cv.medianBlur(cv.resize(lab, (w // 8, h // 8), interpolation=cv.INTER_AREA), FLOOR_BLUR)
    diff = lab.astype(np.float32) - cv.resize(floor, (w, h)).astype(np.float32)
    light = np.abs(diff[..., 0])                    # brightness difference
    color = np.hypot(diff[..., 1], diff[..., 2])     # color difference (any hue)
    # colorful tape counts as is; dark/light tape must be thicker than grout lines
    thick = cv.getStructuringElement(cv.MORPH_ELLIPSE, (MIN_THICK, MIN_THICK))
    dark_or_light = cv.morphologyEx((light > MIN_LIGHT_DIFF).astype(np.uint8), cv.MORPH_OPEN, thick)
    mask = ((dark_or_light > 0) | (color > MIN_COLOR_DIFF)).astype(np.uint8) * 255
    mask = cv.morphologyEx(mask, cv.MORPH_OPEN, np.ones((2, 2), np.uint8))
    mask[: int(h * ROI_TOP)] = 0                     # ignore the top (furniture, walls)
    n, labels, stats, _ = cv.connectedComponentsWithStats(mask)
    long_ = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT]) >= MIN_PIECE * w
    long_[0] = False
    return np.where(long_[labels], 255, 0).astype(np.uint8)


def midlines(mask):
    """Mask (0/255) of the midline of every lane. Tape that runs off the left,
    right or bottom edge is continued in a straight line outside the image, so
    lanes the robot is standing in still get a midline."""
    h, w = mask.shape
    pad = w // 3
    big = cv.copyMakeBorder(mask, 0, pad, pad, pad, cv.BORDER_CONSTANT, value=0)
    edge = np.zeros_like(mask)
    edge[:, :3] = edge[:, -3:] = edge[-3:, :] = 1
    pieces = cv.connectedComponents(mask)[1]
    n, where = cv.connectedComponents(((mask > 0) & (edge > 0)).astype(np.uint8))
    for i in range(1, n):                          # each place where tape leaves the image
        ys, xs = np.nonzero(where == i)
        cy, cx = ys.mean(), xs.mean()
        py, px = np.nonzero(pieces == pieces[ys[0], xs[0]])
        near = np.hypot(py - cy, px - cx) < 0.12 * w  # the end of that tape, near the edge
        if near.sum() < 10:
            continue
        vx, vy = cv.fitLine(np.c_[px[near], py[near]].astype(np.float32), cv.DIST_L2, 0, 0.01, 0.01).ravel()[:2]
        if vx * (cx - px[near].mean()) + vy * (cy - py[near].mean()) < 0:
            vx, vy = -vx, -vy                      # point the line out of the image
        start = (int(cx) + pad, int(cy))
        end = (int(cx + vx * 3 * w) + pad, int(cy + vy * 3 * w))
        cv.line(big, start, end, 255, int(np.clip(len(ys), 3, 0.08 * w)))
    # forward-running walls (steep in the image) and sideways walls (flat) get
    # separate passes, so the two sides of a lane pair up even with tape across
    # its end; working at 1/SCALE resolution keeps it fast
    H, W = big.shape
    small = cv.resize(big, (W // SCALE, H // SCALE), interpolation=cv.INTER_AREA)
    small = np.where(small > 64, 255, 0).astype(np.uint8)
    f = cv.GaussianBlur(small.astype(np.float32), (0, 0), 2)
    gx, gy = cv.Sobel(f, cv.CV_32F, 1, 0), cv.Sobel(f, cv.CV_32F, 0, 1)
    jxx, jyy = cv.GaussianBlur(gx * gx, (0, 0), 3), cv.GaussianBlur(gy * gy, (0, 0), 3)
    angle = np.degrees(np.arctan2(np.sqrt(jxx), np.sqrt(jyy)))   # tape angle from horizontal
    out = np.zeros_like(small)
    for lo, hi in ((25, 91), (-1, 55)):            # steep walls, then flat walls (overlap for curves)
        part = np.where((small > 0) & (angle > lo) & (angle < hi), 255, 0).astype(np.uint8)
        n, labels, stats, _ = cv.connectedComponentsWithStats(part)
        long_ = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT]) >= MIN_PIECE * w / SCALE
        long_[0] = False
        part = np.where(long_[labels], 255, 0).astype(np.uint8)   # no short bits (ends of dashes)
        if part.any():
            out |= _midlines(part, w // SCALE)
    out = cv.resize(out, (W, H), interpolation=cv.INTER_NEAREST)
    return out[:h, pad: pad + w]


def _midlines(mask, w):
    """Midlines between the tape in `mask` (see midlines); w = image width for the size limits."""
    h, W = mask.shape
    # label tape pieces; fragments closer than the narrowest lane count as one piece
    gap = int(MIN_HALF * w) | 1
    pieces = cv.connectedComponents(cv.dilate(mask, np.ones((gap, gap), np.uint8)))[1]
    dist, (ny, nx) = ndimage.distance_transform_edt(mask == 0, return_indices=True)
    nearest = pieces[ny, nx]                       # closest tape piece to each pixel
    out = np.zeros_like(mask)
    for dy, dx in ((0, 1), (1, 0)):                # compare each pixel with its neighbor
        ys, xs = np.mgrid[0: h - dy, 0: W - dx].reshape(2, -1)
        # closest tape point to the pixel and to its neighbor
        y1, x1, y2, x2 = ny[ys, xs], nx[ys, xs], ny[ys + dy, xs + dx], nx[ys + dy, xs + dx]
        d = dist[ys, xs]
        jump = np.hypot(y1 - y2, x1 - x2)            # far apart = walls on two sides
        v1 = np.stack([y1 - ys, x1 - xs], 1).astype(float)
        v2 = np.stack([y2 - ys, x2 - xs], 1).astype(float)
        cos = (v1 * v2).sum(1) / (np.linalg.norm(v1, axis=1) * np.linalg.norm(v2, axis=1) + 1e-9)
        same = nearest[ys, xs] == nearest[ys + dy, xs + dx]
        ok = (d > MIN_HALF * w) & (d < MAX_HALF * w) & np.where(
            same, (jump > d) & (cos < SAME_PIECE),   # two facing walls of one piece of tape
            cos < OPPOSITE)                           # walls from two different pieces
        out[ys[ok], xs[ok]] = 255
    # join tiny gaps, then drop short bits
    out = cv.dilate(out, np.ones((3, 3), np.uint8))
    n, labels, stats, _ = cv.connectedComponentsWithStats(out)
    long_ = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT]) >= MIN_LINE * 0.75 * w
    long_[0] = False
    return np.where(long_[labels], 255, 0).astype(np.uint8)


def analyze(img):
    """Tape mask, midlines mask, and steer in [-1, 1] (negative = left) toward the
    midline nearest the bottom center of the image (None if there is no midline)."""
    h, w = img.shape[:2]
    mask = tape_mask(img)
    lines = midlines(mask)
    lines[: int(h * ROI_TOP)] = 0
    ys, xs = np.nonzero(lines[h // 2:])
    steer = None
    if len(xs):
        ys = ys + h // 2
        i = np.argmin(np.hypot(xs - w / 2.0, (ys - h) * 2.0))   # closest to the robot
        steer = float(np.clip((xs[i] - w / 2.0) / (w / 2.0), -1, 1))
    return {"mask": mask, "midlines": lines, "steer": steer}


#image is a numpy array
def process_image(inputImage):
    info = analyze(inputImage)
    out = inputImage.copy()
    contours = cv.findContours(info["mask"], cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)[0]
    cv.drawContours(out, contours, -1, LANE_COLOR, 2, cv.LINE_AA)
    out[cv.dilate(info["midlines"], np.ones((3, 3), np.uint8)) > 0] = CENTER_COLOR
    return out