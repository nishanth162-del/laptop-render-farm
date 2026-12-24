"""Compares tiny summaries of frames, to spot pictures that came out wrong.

Each laptop sends a summary with its frame: the brightest value anywhere in it, and
the brightness of 8 by 5 areas, all as two-digit hexadecimal numbers."""


def _areas(look):
    raw = bytes.fromhex(look)
    return raw[1:]


def valid(look):
    return isinstance(look, str) and len(look) == 82 and all(c in "0123456789abcdef" for c in look)


def black(look):
    return bytes.fromhex(look[:2])[0] <= 2


def distance(a, b):
    """0 for the same picture, 1 for black against white."""
    a, b = _areas(a), _areas(b)
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a) / 255


def odd_one_out(before, this, after):
    """The frames on both sides resemble each other, and this one resembles neither."""
    jump = min(distance(before, this), distance(this, after))
    return jump > 0.1 and distance(before, after) < jump / 4
