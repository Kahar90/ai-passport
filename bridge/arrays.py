"""numpy, loaded without the memory it reserves for big matrices.

Its OpenBLAS part sets aside about 25 MB for every processor core, over 600 MB on
a laptop, and Passport never multiplies matrices. The setting is taken back so
programs that Passport starts keep their own.
"""

from __future__ import annotations

import os

_NAME = "OPENBLAS_NUM_THREADS"
_own = _NAME in os.environ
os.environ.setdefault(_NAME, "1")
try:
    import numpy as np
finally:
    if not _own:
        del os.environ[_NAME]

__all__ = ("np",)
