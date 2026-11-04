"""Gilbert-curve pixel rotation compatible with the linked tomato web tool.

Curve traversal adapted from Jakub Červený's generalized Hilbert implementation.
SPDX-License-Identifier: BSD-2-Clause
Copyright (c) 2018 Jakub Červený. See GILBERT_LICENSE.txt.
"""
import math

import numpy as np
from PIL import Image, ImageOps

VERSION = "tomato-gilbert-golden-v1"
MAX_PIXELS = 8_000_000
MAX_SIDE = 4000


def _sign(value):
    if value == 0:
        return 0
    return 1 if value > 0 else -1


def _curve(x, y, axis_x, axis_y, cross_x, cross_y):
    width, height = abs(axis_x + axis_y), abs(cross_x + cross_y)
    step_x, step_y = _sign(axis_x), _sign(axis_y)
    cross_step_x, cross_step_y = _sign(cross_x), _sign(cross_y)
    if height == 1:
        for _ in range(width):
            yield x, y
            x, y = x + step_x, y + step_y
        return
    if width == 1:
        for _ in range(height):
            yield x, y
            x, y = x + cross_step_x, y + cross_step_y
        return
    half_x, half_y = axis_x // 2, axis_y // 2
    half_cross_x, half_cross_y = cross_x // 2, cross_y // 2
    if 2 * width > 3 * height:
        if abs(half_x + half_y) % 2 and width > 2:
            half_x, half_y = half_x + step_x, half_y + step_y
        yield from _curve(x, y, half_x, half_y, cross_x, cross_y)
        yield from _curve(x + half_x, y + half_y, axis_x - half_x, axis_y - half_y, cross_x, cross_y)
    else:
        if abs(half_cross_x + half_cross_y) % 2 and height > 2:
            half_cross_x, half_cross_y = half_cross_x + cross_step_x, half_cross_y + cross_step_y
        yield from _curve(x, y, half_cross_x, half_cross_y, half_x, half_y)
        yield from _curve(x + half_cross_x, y + half_cross_y, axis_x, axis_y, cross_x - half_cross_x, cross_y - half_cross_y)
        yield from _curve(x + axis_x - step_x + half_cross_x - cross_step_x,
                         y + axis_y - step_y + half_cross_y - cross_step_y,
                         -half_cross_x, -half_cross_y, -(axis_x - half_x), -(axis_y - half_y))


def curve(width, height):
    if width >= height:
        return _curve(0, 0, width, 0, 0, height)
    return _curve(0, 0, 0, height, width, 0)


def normalize(source, destination):
    with Image.open(source) as image:
        ImageOps.exif_transpose(image, in_place=True)
        width, height = image.size
        scale = min(1, MAX_SIDE / width, MAX_SIDE / height, math.sqrt(MAX_PIXELS / (width * height)))
        if scale < 1:
            width = max(1, math.floor(width * scale + .5))
            height = max(1, math.floor(height * scale + .5))
            if width * height > MAX_PIXELS:
                height = max(1, MAX_PIXELS // width)
            image.thumbnail((width, height), Image.Resampling.LANCZOS)
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, "white")
        normalized = Image.alpha_composite(background, rgba).convert("RGB")
        normalized.save(destination, format="PNG")


def permute(pixels, *, reverse=False):
    height, width, _ = pixels.shape
    count = width * height
    order = np.fromiter((y * width + x for x, y in curve(width, height)), dtype=np.int32, count=count)
    shift = math.floor((math.sqrt(5) - 1) / 2 * count + .5)
    rotated = np.roll(order, -shift)
    source, target = (rotated, order) if reverse else (order, rotated)
    result = np.empty_like(pixels.reshape(count, 3))
    result[target] = pixels.reshape(count, 3)[source]
    return result.reshape(height, width, 3)


def obfuscate(source, destination):
    with Image.open(source) as image:
        pixels = np.asarray(image.convert("RGB"))
        result = Image.fromarray(permute(pixels))
        result.save(destination, format="JPEG", quality=95, subsampling=0)
