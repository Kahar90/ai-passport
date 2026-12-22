"""Tells the sound of an empty room from anything that may be a word.

Sound that comes after an early transcription, or after the key goes up, may be left out
only when it is surely the same quiet room. So a pause is compared with the quietest moments
of the recording and never with its loudest one: a voice that fades away is not the room.
"""

from __future__ import annotations

from bisect import insort
from collections import deque
from typing import Any, Deque, List, Tuple

from .arrays import np

BLOCKS = 6  # blocks of 20 ms that must be alike before they count as the room
# This much over the room's own level may be a soft word: one block, and 60 ms together, which
# vary less.
OVER_ROOM = 1.5
OVER_ROOM_60_MS = 1.25
# Below both of these nothing can be a word: the loudness of a block, and of its high tones.
# An "s" or an "f" hardly adds loudness, but many times the high tones of a room.
SMALLEST = (15.0, 3.0)
# Louder than an ordinary room, so it may be a whisper.
ROOM_RMS = 60.0


def _loudness(sound: bytes) -> Tuple[float, float]:
    samples = np.frombuffer(sound, dtype="<i2").astype("float32")
    if samples.size < 2:
        return 0.0, 0.0
    steps = np.diff(samples)
    return (
        float(np.sqrt(np.mean(samples * samples))),
        float(np.sqrt(np.mean(steps * steps))),
    )


class Room:
    """``still`` counts the blocks in a row, up to now, that are surely the empty room."""

    def __init__(self) -> None:
        self.still = 0
        self._sorted: Tuple[List[float], List[float]] = ([], [])
        self._last: Deque[Tuple[float, float]] = deque(maxlen=BLOCKS)
        self._lowest = (0.0, 0.0)  # the quietest 60 ms of this pause
        self._first_lowest = (0.0, 0.0)  # the same, when it began to count

    def hear(self, sound: bytes) -> float:
        """Take in one block of 20 ms and return how loud it is."""

        block = _loudness(sound)
        for values, value in zip(self._sorted, block):
            insort(values, value)
        self._last.append(block)
        averages = self._averages()
        if self.still:
            self._lowest = tuple(map(min, self._lowest, averages[-1]))
            if self._got_quieter() or not self._is_room([block], averages[-1:]):
                self.still = 0
            else:
                self.still += 1
        elif len(self._last) == BLOCKS:
            self._lowest = self._first_lowest = tuple(map(min, zip(*averages)))
            if self._is_room(self._last, averages):
                self.still = BLOCKS
        return block[0]

    def _averages(self) -> List[Tuple[float, ...]]:
        """What every 60 ms of the last blocks come to."""
        blocks = list(self._last)
        return [
            tuple(sum(values) / 3 for values in zip(*blocks[at : at + 3]))
            for at in range(len(blocks) - 2)
        ]

    def _got_quieter(self) -> bool:
        """Then what came before was the soft end of a word and not the room."""
        return any(
            first > max(smallest, OVER_ROOM * lowest)
            for first, smallest, lowest in zip(self._first_lowest, SMALLEST, self._lowest)
        )

    def _is_room(self, blocks: Any, averages: Any) -> bool:
        if any(level > ROOM_RMS for level, _high in blocks):
            return False
        for kind, smallest in enumerate(SMALLEST):
            values = self._sorted[kind]
            room = min(self._lowest[kind], values[len(values) // 10])
            for levels, over in ((blocks, OVER_ROOM), (averages, OVER_ROOM_60_MS)):
                if any(level[kind] > max(smallest, over * room) for level in levels):
                    return False
        return True


__all__ = ["BLOCKS", "ROOM_RMS", "Room"]
