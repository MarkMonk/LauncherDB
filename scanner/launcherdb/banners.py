"""Turns an owner's uploaded picture into a small banner (hub #4, owner_pages.py).

The file we were sent is never kept or shown. It is opened, cut to 4:1 around the middle, scaled to WIDTH x HEIGHT
and written again as WebP, so whatever else was in it goes: the camera's place and time, comments, or something
hidden in the file. Only the first picture of an animation stays.
"""
from __future__ import annotations

import io
import threading
import warnings

from PIL import Image, ImageOps

WIDTH, HEIGHT = 1200, 300
MIN_WIDTH, MIN_HEIGHT = 600, 150
MAX_UPLOAD = 5 * 1024 * 1024
MAX_PIXELS = 25_000_000                   # looked at before the picture is unpacked
TARGET = 100 * 1024                       # bytes: they are in every backup too
FORMATS = ("JPEG", "PNG", "WEBP")
_slots = threading.BoundedSemaphore(2)    # an unpacked picture takes up to 100 MB of memory


class BadPicture(ValueError):
    """The text is shown to the owner."""


def make(raw: bytes) -> bytes:
    """The banner as WebP. Raises BadPicture."""
    with _slots:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")              # Pillow warns about big pictures; we have our own limit
                im = Image.open(io.BytesIO(raw), formats=FORMATS)
                if im.width * im.height > MAX_PIXELS:
                    raise BadPicture("This picture is too big: at most 25 megapixels")
                im.load()
                im = ImageOps.exif_transpose(im)
                if im.width < MIN_WIDTH or im.height < MIN_HEIGHT:
                    raise BadPicture(f"This picture is too small: at least {MIN_WIDTH} x {MIN_HEIGHT}, best is {WIDTH} x {HEIGHT}")
                im = ImageOps.fit(im.convert("RGBA"), (WIDTH, HEIGHT), Image.Resampling.LANCZOS)
                flat = Image.new("RGB", im.size, (24, 24, 27))      # behind see-through parts
                flat.paste(im, mask=im.getchannel("A"))
                for quality in (82, 70, 55, 40, 25):
                    out = io.BytesIO()
                    flat.save(out, "WEBP", quality=quality, method=4)
                    if out.tell() <= TARGET:
                        break
                return out.getvalue()
        except BadPicture:
            raise
        except Exception:  # noqa: BLE001 - whatever a broken or crafted file makes the decoder say
            raise BadPicture("We can't read this picture. Use a JPEG, PNG or WebP file") from None
