#web claude v1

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
MIN_LIGHT_DIFF = 40          # tape is this much darker/lighter than the floor (Lab L, 0-255)...
MIN_COLOR_DIFF = 8           # ...or this much more colorful (Lab a/b distance). Floor/grout: < 20 and < 5
MIN_THICK = 5                # dark/light (colorless) tape must be at least this thick; grout is ~3 px
FLOOR_BLUR = 9               # floor estimate blur (at 1/8 size); must be wider than the tape
MIN_PIECE = 0.05             # tape pieces must be at least this long (fraction of image width)
MIN_HALF = 0.04              # lane half-width limits (fraction of image width):
MAX_HALF = 0.7               #   tape closer or farther than this is not a lane edge
OPPOSITE = 0.6               # the two tapes must be on different sides (cosine of the angle between them)
SAME_PIECE = -0.5            # two walls of the same tape piece must face each other (cosine)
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
    n, labels, stats, _ = cv.connectedComponentsWithStats(mask)
    long_ = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT]) >= MIN_PIECE * w
    long_[0] = False
    return np.where(long_[labels], 255, 0).astype(np.uint8)


def midlines(mask):
    """Mask (0/255) of the midline of every lane."""
    h, w = mask.shape
    # label tape pieces; fragments closer than the narrowest lane count as one piece
    gap = int(MIN_HALF * w) | 1
    pieces = cv.connectedComponents(cv.dilate(mask, np.ones((gap, gap), np.uint8)))[1]
    dist, (ny, nx) = ndimage.distance_transform_edt(mask == 0, return_indices=True)
    nearest = pieces[ny, nx]                       # closest tape piece to each pixel
    out = np.zeros_like(mask)
    for dy, dx in ((0, 1), (1, 0)):                # compare each pixel with its neighbor
        ys, xs = np.mgrid[0: h - dy, 0: w - dx].reshape(2, -1)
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
    long_ = np.maximum(stats[:, cv.CC_STAT_WIDTH], stats[:, cv.CC_STAT_HEIGHT]) >= MIN_LINE * h
    long_[0] = False
    return np.where(long_[labels], 255, 0).astype(np.uint8)


def analyze(img):
    """Tape mask, midlines mask, and steer in [-1, 1] (negative = left) toward the
    midline nearest the bottom center of the image (None if there is no midline)."""
    h, w = img.shape[:2]
    mask = tape_mask(img)
    lines = midlines(mask)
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