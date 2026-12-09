"""Run one shard of the unit tests (the build workflow shards them).

One full run of the suite took 24.1 minutes on windows-latest (6800 tests,
2026-12-09), and 22% of that was three image-heavy files; `.github/workflows/
build.yml` runs this in a 4-way matrix so a release waits about 7 minutes
instead of 24.  Every ``tests/test_*.py`` file runs in exactly one shard:

* the few heaviest files (measured on that run; the list is only about
  balance, never correctness) are spread over the shards;
* every other file goes by a stable hash of its name, so a rerun puts the
  same file in the same shard.

The shards share nothing.  A failing test fails its own shard, which fails
the matrix and so the release.

    python scripts/run_tests_shard.py <shard> <count>
    python scripts/run_tests_shard.py <shard> <count> --list   # no imports
"""

from __future__ import annotations

import hashlib
import importlib
import pathlib
import sys
import unittest

# Heaviest files of a full run (seconds, 2026-12-09): test_page_lookalikes 230,
# test_brightness_stress_1206 93, test_brightness_stress_1205 79,
# test_teleport_brightness_1205 63, test_infinite_gacha 60,
# test_dark_teleport_page_not_loading 59, test_floating_fit 49,
# test_schedule_dialog_fit 46.  Spreading them keeps one shard from taking
# them all; a name that no longer exists is simply skipped.
HEAVIEST = (
    "test_page_lookalikes",
    "test_brightness_stress_1206",
    "test_brightness_stress_1205",
    "test_teleport_brightness_1205",
    "test_infinite_gacha",
    "test_dark_teleport_page_not_loading",
    "test_floating_fit",
    "test_schedule_dialog_fit",
)


def shard_files(paths: list[pathlib.Path], shard: int, count: int) -> list[pathlib.Path]:
    """The files of one shard: different, and all files exactly once."""
    by_stem = {path.stem: path for path in paths}
    heavy = [by_stem[name] for name in HEAVIEST if name in by_stem]
    heavy_stems = {path.stem for path in heavy}
    chosen = [path for index, path in enumerate(heavy) if index % count == shard]
    for path in paths:
        if path.stem in heavy_stems:
            continue
        digest = hashlib.sha1(path.stem.encode("utf-8")).hexdigest()
        if int(digest, 16) % count == shard:
            chosen.append(path)
    return sorted(chosen)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    shard, count = int(argv[1]), int(argv[2])
    if count < 1 or not 0 <= shard < count:
        print(f"shard {shard} does not exist in {count} shards")
        return 2
    root = pathlib.Path(__file__).resolve().parents[1]
    paths = sorted((root / "tests").glob("test_*.py"))
    mine = shard_files(paths, shard, count)
    print(f"shard {shard}/{count}: {len(mine)} of {len(paths)} test files")
    for path in mine:
        print(f"  {path.name}")
    if "--list" in argv:
        return 0

    # `tests` is a namespace package (no __init__.py): the repo root has to be
    # importable by name, the way `python -m unittest discover -s tests` runs.
    sys.path.insert(0, str(root))
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for path in mine:
        suite.addTests(loader.loadTestsFromModule(importlib.import_module(f"tests.{path.stem}")))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
