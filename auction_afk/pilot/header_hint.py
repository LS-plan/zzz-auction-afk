"""Fingerprint only the fixed labels of an auction header, excluding its clock."""

from hashlib import blake2s

import cv2


def auction_header_signature(frame, *, bgr):
    h, w = frame.shape[:2]
    if (w, h) == (1922, 1112):
        frame = frame[31:1111, 1:1921]
        h, w = frame.shape[:2]
    if (w, h) not in ((1920, 1080), (1280, 720)):
        return None
    # Each rectangle encloses one label. Keep the changing timer and HUD away.
    parts = ((455, 18, 587, 58), (680, 18, 816, 58))
    digest = blake2s(digest_size=16)
    for x0, y0, x1, y1 in parts:
        crop = frame[y0*h//720:y1*h//720, x0*w//1280:x1*w//1280]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY if bgr else cv2.COLOR_RGB2GRAY)
        gray = cv2.resize(gray, (x1-x0,y1-y0), interpolation=cv2.INTER_AREA)
        if int(gray.max()) - int(gray.min()) < 50:
            return None
        digest.update(gray.tobytes())
    return digest.hexdigest()
