"""Test runner copied into each sandbox skill project as _jarvis_testrun.py.

It uses pytest when the sandbox Python has it. Otherwise a small built-in runner supports the common subset:
plain asserts, pytest.raises, pytest.approx, pytest.mark.parametrize, Test* classes. It prints a pytest-style
summary line ("N passed, M failed").
"""

RUNNER = r'''
import importlib, inspect, math, re, sys, traceback, types

try:
    import pytest as _real  # noqa: F401
    sys.exit(_real.main(["-q", "--no-header", "-p", "no:cacheprovider", "test_skill.py"]))
except ImportError:
    pass

pt = types.ModuleType("pytest")


class _Raises:
    def __init__(self, exc, match=None):
        self.exc, self.match, self.value = exc, match, None

    def __enter__(self):
        return self

    def __exit__(self, t, v, tb):
        if t is None:
            raise AssertionError(f"DID NOT RAISE {self.exc}")
        if not issubclass(t, self.exc):
            return False
        if self.match and not re.search(self.match, str(v)):
            raise AssertionError(f"pattern {self.match!r} not found in {v!r}")
        self.value = v
        return True


class _Approx:
    def __init__(self, expected, rel=1e-6, abs=1e-12):
        self.e, self.rel, self.abs = expected, rel, abs

    def _eq(self, a, b):
        if isinstance(b, (list, tuple)):
            return isinstance(a, (list, tuple)) and len(a) == len(b) and all(self._eq(x, y) for x, y in zip(a, b))
        if isinstance(b, dict):
            return isinstance(a, dict) and a.keys() == b.keys() and all(self._eq(a[k], b[k]) for k in b)
        return math.isclose(a, b, rel_tol=self.rel, abs_tol=self.abs)

    def __eq__(self, other):
        try:
            return self._eq(other, self.e)
        except TypeError:
            return False

    def __repr__(self):
        return f"approx({self.e!r})"


class _Mark:
    def parametrize(self, names, values, **_):
        names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)

        def deco(fn):
            cases = getattr(fn, "_cases", [{}])
            new = []
            for c in cases:
                for v in values:
                    v = v if len(names) > 1 else (v,)
                    new.append({**c, **dict(zip(names, v))})
            fn._cases = new
            return fn
        return deco

    def __getattr__(self, _):
        return lambda *a, **k: (a[0] if a and callable(a[0]) and not k else (lambda f: f))


pt.raises = lambda exc, match=None: _Raises(exc, match)
pt.approx = _Approx
pt.mark = _Mark()
pt.fixture = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda f: f))
sys.modules["pytest"] = pt
sys.path.insert(0, ".")

passed = failed = 0
try:
    mod = importlib.import_module("test_skill")
except Exception:
    traceback.print_exc()
    print("0 passed, 1 error")
    sys.exit(2)


def _run(label, fn):
    global passed, failed
    for case in getattr(fn, "_cases", [{}]):
        try:
            fn(**case)
            passed += 1
        except Exception as e:
            failed += 1
            print(f"FAILED {label}{case if case else ''}: {type(e).__name__}: {e}")
            print("".join(traceback.format_exc().splitlines(True)[-4:]))


for name, obj in list(vars(mod).items()):
    if name.startswith("test") and inspect.isfunction(obj):
        _run(name, obj)
    elif name.startswith("Test") and inspect.isclass(obj):
        inst = obj()
        for m in dir(inst):
            if m.startswith("test"):
                _run(f"{name}.{m}", getattr(inst, m))
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 and passed > 0 else 1)
'''
