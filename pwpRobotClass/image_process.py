import cv2 as cv
import numpy as np

"""
Simple tape lane detection.

1. Find all tape (pixels darker than the floor around them, or colorful).
2. Draw every tape line (green).
3. Find the midline: scan rows from the bottom up, take the nearest tape to
   the left and right of the current center, and put the midpoint between
   them (red).
"""

# ------------------------- Tunable parameters -------------------------
USE_SATURATION = True    # also count colorful pixels (any color) as tape
SAT_MIN = 70
VAL_MIN = 45
BLACKHAT_SIZE = 31       # must be wider than the tape
MIN_TAPE_CONTRAST = 25
ROI_TOP = 0.25           # ignore everything above this fraction of the image
BORDER_MARGIN = 24       # ignore image sides for the darkness cue (vignetting)
ROW_STEP = 4             # rows between midline points
MAX_ROW_TAPE = 0.35      # a row with more tape than this (fraction of w) is crossing tape
MAX_MISSES = 6          # stop the midline after this many rows with no tape

LANE_COLOR = (0, 255, 0)
CENTER_COLOR = (0, 0, 255)


def tape_mask(colorImage):
    """Mask (0/255) of tape pixels."""
    h, w = colorImage.shape[:2]
    gray = cv.GaussianBlur(cv.cvtColor(colorImage, cv.COLOR_BGR2GRAY), (5, 5), 0)
    kernel = cv.getStructuringElement(cv.MORPH_RECT, (BLACKHAT_SIZE, BLACKHAT_SIZE))
    blackhat = cv.morphologyEx(gray, cv.MORPH_BLACKHAT, kernel, borderType=cv.BORDER_REPLICATE)
    otsu, _ = cv.threshold(blackhat, 0, 255, cv.THRESH_BINARY + cv.THRESH_OTSU)
    _, mask = cv.threshold(blackhat, max(otsu, MIN_TAPE_CONTRAST), 255, cv.THRESH_BINARY)
    mask[:, :BORDER_MARGIN] = 0
    mask[:, w - BORDER_MARGIN:] = 0
    if USE_SATURATION:
        hsv = cv.cvtColor(colorImage, cv.COLOR_BGR2HSV)
        mask = cv.bitwise_or(mask, cv.inRange(hsv, (0, SAT_MIN, VAL_MIN), (179, 255, 255)))
    mask = cv.morphologyEx(mask, cv.MORPH_OPEN, np.ones((3, 3), np.uint8))  # tile seams
    mask[: int(h * ROI_TOP)] = 0
    return mask


def tape_lines(mask):
    """All straight tape line segments, Nx4 (x1, y1, x2, y2)."""
    edges = cv.Canny(mask, 50, 150)
    lines = cv.HoughLinesP(edges, 1, np.pi / 180, threshold=25, minLineLength=25, maxLineGap=20)
    return np.zeros((0, 4), np.int32) if lines is None else lines.reshape(-1, 4)


def midline(mask):
    """Midline points (x, y) from the bottom of the image upward, or None."""
    h, w = mask.shape
    cx = w / 2.0
    width = None
    points, misses = [], 0
    for y in range(h - 1, int(h * ROI_TOP), -ROW_STEP):
        row = mask[y]
        c = int(np.clip(cx, 0, w - 1))
        if row[c]:
            break  # ran into tape across the path
        left = np.flatnonzero(row[:c])
        right = np.flatnonzero(row[c:])
        lx = left[-1] if len(left) else None
        rx = c + right[0] if len(right) else None
        if np.count_nonzero(row) > MAX_ROW_TAPE * w and points:
            break  # tape running across the image: end of the corridor
        if lx is not None and rx is not None:
            if width is not None and points and (
                    abs(rx - lx - width) > 0.3 * width or abs((lx + rx) / 2.0 - cx) > 0.08 * w):
                break  # sudden jump: not the same lanes any more
            width = rx - lx
            cx = (lx + rx) / 2.0
        elif lx is not None and width is not None:
            cx = lx + width / 2.0
        elif rx is not None and width is not None:
            cx = rx - width / 2.0
        else:
            misses += 1
            if misses > MAX_MISSES and points:
                break
            continue
        misses = 0
        points.append((cx, y))
    if len(points) < 2:
        return None
    points = np.array(points)
    if points[0][1] < h - 1:
        # extend straight down to the bottom of the image (toward the robot)
        n = min(len(points), 5)
        dx_dy = (points[n - 1][0] - points[0][0]) / (points[n - 1][1] - points[0][1])
        bottom = [points[0][0] + dx_dy * (h - 1 - points[0][1]), h - 1]
        points = np.vstack([bottom, points])
    return points


#image is a numpy array
def process_image(inputImage):
    colorImage = inputImage
    mask = tape_mask(colorImage)

    for x1, y1, x2, y2 in tape_lines(mask):
        cv.line(colorImage, (int(x1), int(y1)), (int(x2), int(y2)), LANE_COLOR, 2, cv.LINE_AA)

    center = midline(mask)
    if center is not None:
        cv.polylines(colorImage, [np.round(center).astype(np.int32)], False, CENTER_COLOR, 3, cv.LINE_AA)
    return colorImage
