"""A keyed scene drawn into one per-pixel-alpha window.

Callers describe what should be on screen now. The scene works out the motion:
a key that stays moves to its new place, a new key fades in, a missing key
fades out. All coordinates are screen pixels, so one scene can hand an item to
another without a jump.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Dict, Hashable, Iterable, List, Mapping, Optional, Tuple, Union

from .arrays import np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from .motion import ACTIVE_FPS, FADE, IDLE_FPS, MOVE, QUICK, Spring
from .overlay import _rgb
from .silk import PANEL_BOTTOM, PANEL_TOP

Rect = Tuple[int, int, int, int]
Picture = Union[Image.Image, Callable[[float], Image.Image]]

SMOOTH = 4
SHADOW_COLOR = (5, 9, 24)
SHADOW_ALPHA = 0.30
EDGE_ALPHA = 28
FOREVER = float("inf")
ROOM_DELAY = 0.14
ROOM_TRAVEL = 120.0


@dataclass(frozen=True)
class Plate:
    """A rounded graphite card. ``margin`` is the room its shadow needs."""

    key: Hashable
    rect: Rect
    radius: int
    margin: int = 0
    shadow_y: int = 0
    blur: int = 0


@dataclass(frozen=True, eq=False)
class Element:
    """A picture at a place. A callable picture gets its age in seconds.

    ``life`` is how long that picture keeps changing. ``clip`` names the plate
    the picture must stay inside while that plate grows or shrinks. A new
    element comes up by ``rise`` pixels, and leaves upward by the same amount.
    It travels with its nearest neighbour that was already there, so it never
    crosses text that moves. With ``pin="bottom"`` it hangs on the plate's
    bottom edge instead.
    """

    key: Hashable
    picture: Picture
    x: int
    y: int
    width: int
    height: int
    alpha: float = 1.0
    life: float = 0.0
    clip: Optional[Hashable] = None
    rise: int = 0
    delay: float = 0.0
    pin: str = "top"


def picture_element(key: Hashable, image: Image.Image, x: int, y: int, **extra: Any) -> Element:
    return Element(key, image, x, y, image.width, image.height, **extra)


@lru_cache(maxsize=16)
def rounded_mask(width: int, height: int, radius: int) -> Image.Image:
    """Anti-aliased rounded rectangle, 8-bit."""
    big = Image.new("L", (width * SMOOTH, height * SMOOTH), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        (0, 0, width * SMOOTH - 1, height * SMOOTH - 1), radius=radius * SMOOTH, fill=255
    )
    return big.resize((width, height), Image.BOX)


def _stretch(tile: Image.Image, corner: int, width: int, height: int) -> Image.Image:
    """Grow a square tile to any size by stretching its one-pixel middle."""
    last = corner + 1
    right, bottom = width - corner, height - corner
    out = Image.new(tile.mode, (width, height))
    columns = ((0, corner, 0, corner), (corner, last, corner, right), (last, last + corner, right, width))
    rows = ((0, corner, 0, corner), (corner, last, corner, bottom), (last, last + corner, bottom, height))
    for sx0, sx1, dx0, dx1 in columns:
        for sy0, sy1, dy0, dy1 in rows:
            if dx1 <= dx0 or dy1 <= dy0:
                continue
            part = tile.crop((sx0, sy0, sx1, sy1))
            if part.size != (dx1 - dx0, dy1 - dy0):
                part = part.resize((dx1 - dx0, dy1 - dy0), Image.NEAREST)
            out.paste(part, (dx0, dy0))
    return out


@lru_cache(maxsize=8)
def _plate_tiles(radius: int, margin: int, shadow_y: int, blur: int):
    inner = 2 * radius + 1
    mask = rounded_mask(inner, inner, radius)
    hole = Image.new("L", (inner, inner), 0)
    hole.paste(rounded_mask(inner - 2, inner - 2, max(1, radius - 1)), (1, 1))
    ring = ImageChops.subtract(mask, hole).point(lambda value: value * EDGE_ALPHA // 255)
    if not margin:
        return mask, ring, None, 0
    corner = margin + radius + shadow_y + 2 * blur
    side = 2 * corner + 1
    shadow = Image.new("L", (side, side), 0)
    body = side - 2 * margin
    shadow.paste(rounded_mask(body, body, radius), (margin, margin + shadow_y))
    shadow = shadow.filter(ImageFilter.GaussianBlur(blur)).point(
        lambda value: int(value * SHADOW_ALPHA)
    )
    return mask, ring, shadow, corner


@lru_cache(maxsize=4)
def _slope(length: int) -> np.ndarray:
    """Half of the gradient's colour change along one side."""
    top = np.array(_rgb(PANEL_TOP), dtype=np.float32)
    change = np.array(_rgb(PANEL_BOTTOM), dtype=np.float32) - top
    return (top + np.linspace(0.0, 1.0, length, dtype=np.float32)[:, None] * change) * 0.5


@lru_cache(maxsize=4)
def _grain(rows: int, columns: int) -> np.ndarray:
    tile = np.random.default_rng(7).random((256, 256, 1), dtype=np.float32)
    return np.tile(tile, (rows, columns, 3))


def _gradient(width: int, height: int) -> Image.Image:
    """Corner-to-corner graphite. The grain hides the steps between dark greys."""
    out = _grain(height // 256 + 1, width // 256 + 1)[:height, :width] + _slope(width)[None, :, :]
    out += _slope(height)[:, None, :]
    return Image.fromarray(out.astype(np.uint8))


@lru_cache(maxsize=6)
def plate_image(
    width: int, height: int, radius: int, margin: int, shadow_y: int, blur: int
) -> Image.Image:
    """Shadow, graphite gradient and hairline edge for one card size."""
    radius = max(1, min(radius, (width - 1) // 2, (height - 1) // 2))
    mask, ring, shadow, corner = _plate_tiles(radius, margin, shadow_y, blur)
    body = _gradient(width, height)
    white = Image.new("RGB", (width, height), (255, 255, 255))
    body = Image.composite(white, body, _stretch(ring, radius, width, height)).convert("RGBA")
    body.putalpha(_stretch(mask, radius, width, height))
    if shadow is None:
        return body
    total = (width + 2 * margin, height + 2 * margin)
    out = Image.new("RGBA", total, SHADOW_COLOR + (0,))
    if min(total) > 2 * corner:
        out.putalpha(_stretch(shadow, corner, *total))
    else:
        soft = Image.new("L", total, 0)
        soft.paste(rounded_mask(width, height, radius), (margin, margin + shadow_y))
        soft = soft.filter(ImageFilter.GaussianBlur(blur))
        out.putalpha(soft.point(lambda value: int(value * SHADOW_ALPHA)))
    out.paste(body.crop((0, radius, width, height - radius)), (margin, margin + radius))
    for top, bottom in ((0, radius), (height - radius, height)):
        out.alpha_composite(body.crop((0, top, width, bottom)), (margin, margin + top))
    return out


def faded(image: Image.Image, alpha: float) -> Image.Image:
    if alpha >= 0.996:
        return image
    out = image.copy()
    out.putalpha(image.getchannel("A").point(lambda value: int(value * alpha + 0.5)))
    return out


def _union(rects: Iterable[Rect]) -> Optional[Rect]:
    known = list(rects)
    if not known:
        return None
    return (
        min(rect[0] for rect in known),
        min(rect[1] for rect in known),
        max(rect[2] for rect in known),
        max(rect[3] for rect in known),
    )


class _PlateSprite:
    def __init__(self, plate: Plate, rect: Rect, alpha: float) -> None:
        self.plate = plate
        self.sides = [Spring(side) for side in rect]
        self.radius = Spring(plate.radius)
        self.alpha = Spring(alpha)
        self.leaving = False

    def springs(self) -> List[Tuple[Spring, float]]:
        return [(side, 0.5) for side in self.sides] + [(self.radius, 0.5), (self.alpha, 0.004)]

    def rect(self, now: float) -> Rect:
        left, top, right, bottom = (int(round(side.at(now))) for side in self.sides)
        return left, top, max(left + 4, right), max(top + 4, bottom)


class _Sprite:
    def __init__(self, element: Element, x: float, y: float, alpha: float, now: float) -> None:
        self.element = element
        self.x = Spring(x)
        self.y = Spring(y)
        self.alpha = Spring(alpha)
        self.born = now
        self.leaving = False

    def springs(self) -> List[Tuple[Spring, float]]:
        return [(self.x, 0.5), (self.y, 0.5), (self.alpha, 0.004)]

    def live(self, now: float) -> bool:
        return callable(self.element.picture) and now - self.born < self.element.life

    def picture(self, now: float) -> Image.Image:
        picture = self.element.picture
        return picture(max(0.0, now - self.born)) if callable(picture) else picture


class Scene:
    """Holds the sprites and draws one frame for a moment in time."""

    def __init__(self, still: bool = False) -> None:
        self.still = still
        self._plates: Dict[Hashable, _PlateSprite] = {}
        self._sprites: Dict[Hashable, _Sprite] = {}
        self._bounds: Optional[Rect] = None
        self._base: Optional[Image.Image] = None

    @property
    def empty(self) -> bool:
        return not self._plates and not self._sprites

    def reset(self) -> None:
        self._plates.clear()
        self._sprites.clear()
        self._bounds = None
        self._base = None

    def set(
        self,
        plates: Iterable[Plate],
        elements: Iterable[Element],
        now: float,
        starts: Optional[Mapping[Hashable, Rect]] = None,
    ) -> None:
        """Make this the wanted picture. ``starts`` gives first positions by key."""
        instant = self.still or (self.empty and starts is None)
        origins = starts or {}
        wanted_plates = {plate.key: plate for plate in plates}
        wanted = {element.key: element for element in elements}

        for key, plate in wanted_plates.items():
            sprite = self._plates.get(key)
            if sprite is None:
                start = origins.get(key, plate.rect)
                sprite = _PlateSprite(plate, start, 1.0 if instant else 0.0)
                self._plates[key] = sprite
            sprite.plate = plate
            sprite.leaving = False
            for side, value in zip(sprite.sides, plate.rect):
                side.to(value, now, MOVE)
            sprite.radius.to(plate.radius, now, MOVE)
            sprite.alpha.to(1.0, now, FADE)

        shifts = self._shifts(wanted, origins, now)
        for key, element in wanted.items():
            sprite = self._sprites.get(key)
            delay = 0.0
            if sprite is None:
                if instant:
                    sprite = _Sprite(element, element.x, element.y, element.alpha, now)
                elif key in origins:
                    left, top, _, _ = origins[key]
                    sprite = _Sprite(element, left, top, element.alpha, now)
                else:
                    x, y = self._company(element, shifts, now)
                    delay = max(element.delay, self._room(element, now))
                    sprite = _Sprite(
                        element, element.x + x, element.y + y + element.rise, 0.0, now + delay
                    )
                self._sprites[key] = sprite
            sprite.element = element
            sprite.leaving = False
            sprite.x.to(element.x, now, MOVE)
            sprite.y.to(element.y, now, MOVE)
            sprite.alpha.to(element.alpha, now, FADE, delay)

        for table, keep in ((self._plates, wanted_plates), (self._sprites, wanted)):
            for key in table.keys() - keep.keys():
                sprite = table[key]
                if sprite.leaving:
                    continue
                sprite.leaving = True
                sprite.alpha.to(0.0, now, QUICK)
                if isinstance(sprite, _Sprite):
                    sprite.y.to(sprite.y.target - sprite.element.rise, now, MOVE)

        # What leaves lies under what stays, and the rest keeps the caller's order.
        for table, keep in ((self._plates, wanted_plates), (self._sprites, wanted)):
            for key in keep:
                table[key] = table.pop(key)

        if self.still:
            self._finish()
        self._base = None
        self._bounds = _union(
            rect
            for rect in (None if self.still else self._bounds, self._extent(now), self._extent(None))
            if rect is not None
        )

    def _shifts(
        self, wanted: Mapping[Hashable, Element], origins: Mapping[Hashable, Rect], now: float
    ) -> List[Tuple[Element, Optional[Tuple[float, float]]]]:
        """Each wanted element with the way it still has to go, or None if it is new."""
        found: List[Tuple[Element, Optional[Tuple[float, float]]]] = []
        for key, element in wanted.items():
            sprite = self._sprites.get(key)
            if sprite is not None:
                found.append((element, (sprite.x.at(now) - element.x, sprite.y.at(now) - element.y)))
            elif key in origins:
                found.append((element, (origins[key][0] - element.x, origins[key][1] - element.y)))
            else:
                found.append((element, None))
        return found

    def _company(
        self,
        element: Element,
        shifts: List[Tuple[Element, Optional[Tuple[float, float]]]],
        now: float,
    ) -> Tuple[float, float]:
        """The distance a new element travels together with what is around it."""
        plate = self._plates.get(element.clip) if element.clip is not None else None
        if plate is None:
            return 0.0, 0.0
        if element.pin != "bottom":
            place = next(index for index, (other, _) in enumerate(shifts) if other is element)
            for other, shift in (*reversed(shifts[:place]), *shifts[place:]):
                if shift is not None and other.clip == element.clip and other.pin == element.pin:
                    return shift
        edge = plate.sides[3 if element.pin == "bottom" else 1]
        return 0.0, edge.at(now) - edge.target

    def _room(self, element: Element, now: float) -> float:
        """Seconds to wait until a card that grows a lot has room for its content."""
        plate = self._plates.get(element.clip) if element.clip is not None else None
        if plate is None:
            return 0.0
        travel = max(abs(side.at(now) - side.target) for side in plate.sides)
        return ROOM_DELAY * min(1.0, travel / ROOM_TRAVEL)

    def _finish(self) -> None:
        for sprite in (*self._plates.values(), *self._sprites.values()):
            for spring, _ in sprite.springs():
                spring.jump(spring.target)
        self._drop_gone()

    def _drop_gone(self) -> None:
        for table in (self._plates, self._sprites):
            for key in [key for key, sprite in table.items() if sprite.leaving]:
                del table[key]

    def _extent(self, now: Optional[float]) -> Optional[Rect]:
        """Space needed at ``now``, or at rest when ``now`` is None."""
        rects: List[Rect] = []
        for sprite in self._plates.values():
            left, top, right, bottom = (
                sprite.plate.rect if now is None else sprite.rect(now)
            )
            margin = sprite.plate.margin
            rects.append((left - margin, top - margin, right + margin, bottom + margin))
        for sprite in self._sprites.values():
            element = sprite.element
            x = element.x if now is None else int(round(sprite.x.at(now)))
            y = element.y if now is None else int(round(sprite.y.at(now)))
            rects.append((x, y, x + element.width, y + element.height))
        return _union(rects)

    def settled(self, now: float) -> bool:
        return all(
            spring.settled(now, within)
            for sprite in (*self._plates.values(), *self._sprites.values())
            for spring, within in sprite.springs()
        )

    def fps(self, now: float) -> int:
        """Frame rate this moment needs. 0 means the picture is at rest."""
        if self.still:
            return 0
        if not self.settled(now):
            return ACTIVE_FPS
        lives = [sprite.element.life for sprite in self._sprites.values() if sprite.live(now)]
        if not lives:
            return 0
        return IDLE_FPS if all(life == FOREVER for life in lives) else ACTIVE_FPS

    def place(self, key: Hashable, now: float) -> Optional[Rect]:
        """Where an element is on screen right now."""
        sprite = self._sprites.get(key)
        if sprite is None:
            return None
        x, y = int(round(sprite.x.at(now))), int(round(sprite.y.at(now)))
        return x, y, x + sprite.element.width, y + sprite.element.height

    def drop(self, key: Hashable) -> None:
        """Remove an element at once, because another scene now draws it."""
        if self._sprites.pop(key, None) is not None:
            self._base = None

    def _draw(self, canvas: Image.Image, sprite: _Sprite, now: float) -> None:
        alpha = sprite.alpha.at(now)
        if alpha < 0.004 or self._bounds is None:
            return
        element = sprite.element
        image = sprite.picture(now)
        x = int(round(sprite.x.at(now)))
        y = int(round(sprite.y.at(now)))
        left, top, right, bottom = self._bounds
        plate = self._plates.get(element.clip) if element.clip is not None else None
        if plate is not None:
            edge = plate.rect(now)
            left, top = max(left, edge[0]), max(top, edge[1])
            right, bottom = min(right, edge[2]), min(bottom, edge[3])
        crop = (
            max(0, left - x),
            max(0, top - y),
            min(image.width, right - x),
            min(image.height, bottom - y),
        )
        if crop[2] <= crop[0] or crop[3] <= crop[1]:
            return
        if crop != (0, 0, image.width, image.height):
            image = image.crop(crop)
        canvas.alpha_composite(
            faded(image, min(1.0, alpha)),
            (x + crop[0] - self._bounds[0], y + crop[1] - self._bounds[1]),
        )

    def frame(self, now: float) -> Optional[Tuple[Image.Image, int, int]]:
        """The picture for ``now`` and its top-left screen corner."""
        settled = self.settled(now)
        if settled:
            self._drop_gone()
            if self._base is None:
                self._bounds = self._extent(None)
        if self._bounds is None:
            return None
        left, top, right, bottom = self._bounds
        live = [sprite for sprite in self._sprites.values() if sprite.live(now)]
        if settled and self._base is not None:
            canvas = self._base.copy()
        else:
            canvas = Image.new("RGBA", (right - left, bottom - top), (0, 0, 0, 0))
            for index, sprite in enumerate(self._plates.values()):
                x0, y0, x1, y1 = sprite.rect(now)
                plate = sprite.plate
                image = plate_image(
                    x1 - x0, y1 - y0, int(round(sprite.radius.at(now))),
                    plate.margin, plate.shadow_y, plate.blur,
                )
                x, y = x0 - plate.margin - left, y0 - plate.margin - top
                crop = (max(0, -x), max(0, -y), image.width, image.height)
                if crop[:2] != (0, 0):
                    image = image.crop(crop)
                image = faded(image, min(1.0, sprite.alpha.at(now)))
                if index == 0:
                    canvas.paste(image, (max(0, x), max(0, y)))
                else:
                    canvas.alpha_composite(image, (max(0, x), max(0, y)))
            for sprite in self._sprites.values():
                if sprite not in live:
                    self._draw(canvas, sprite, now)
            if settled and all(sprite.element.life == FOREVER for sprite in live):
                self._base = canvas.copy() if live else canvas
        for sprite in live:
            self._draw(canvas, sprite, now)
        return canvas, left, top

