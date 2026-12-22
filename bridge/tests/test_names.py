"""Every global name that the code uses exists.

A missing import in a window only shows when somebody opens that window.
"""

from __future__ import annotations

import builtins
import dis
import importlib
import inspect
import pkgutil
import types
import unittest

import bridge


def used_globals(code: types.CodeType):
    for step in dis.get_instructions(code):
        if step.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
            yield step.argval, step.positions.lineno if step.positions else None
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from used_globals(constant)


class NameTests(unittest.TestCase):
    def test_every_global_name_exists(self):
        names = [
            f"bridge.{module.name}"
            for module in pkgutil.iter_modules(bridge.__path__)
            if module.name not in ("tests", "__main__")
        ]
        missing = []
        for name in ["passport", *names]:
            module = importlib.import_module(name)
            code = compile(inspect.getsource(module), module.__file__, "exec")
            functions = [c for c in code.co_consts if isinstance(c, types.CodeType)]
            local = set()
            stack = list(functions)
            while stack:  # names that a class body defines for itself
                one = stack.pop()
                local.update(one.co_names if one.co_flags & inspect.CO_NEWLOCALS == 0 else ())
                stack.extend(c for c in one.co_consts if isinstance(c, types.CodeType))
            for function in functions:
                for used, line in used_globals(function):
                    if not hasattr(module, used) and not hasattr(builtins, used) and used not in local:
                        missing.append(f"{name}:{line} {used}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
