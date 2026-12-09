"""Print the test modules of one shard (the workflows shard the suite).

One full run took 24.1 minutes on windows-latest (6800 tests, 2026-12-09), and
22% of it was three image-heavy files; `.github/workflows/build.yml` and
`test.yml` run this for shard 0..3 and pass the modules to `python -m unittest`,
so a release waits about 8 minutes instead of 24.  The tests themselves must run
in a real `python -m unittest` process: `src/compat/real_pc_guard.py` and
`src/utils/test_run.py` only stand in for the PC / keep their files in a
temporary folder there (2026-12-09: running them from a plain script skipped the
guard, 42 tests failed).

Every ``tests/test_*.py`` file goes to exactly one shard:

* the few heaviest files (measured on that run; the list is only about balance,
  never correctness) are spread over the shards;
* every other file goes by a stable hash of its name, so a rerun puts the same
  file in the same shard.

This file is under ``tests/`` on purpose: ``real_pc_guard.unit_test_process()``
also arms itself for a file in ``tests/`` run directly, so the listing process
cannot touch the PC either.

    python tests/run_tests_shard.py <shard> <count>    # tests.test_a tests.test_b ...
"""

from __future__ import annotations

import hashlib
import pathlib
import sys

# Heaviest files of a full run (seconds, 2026-12-09): test_page_lookalikes 230,
# test_brightness_stress_1206 93, test_brightness_stress_1205 79,
# test_teleport_brightness_1205 63, test_infinite_gacha 60,
# test_dark_teleport_page_not_loading 59, test_floating_fit 49,
# test_schedule_dialog_fit 46.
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
        print(f"shard {shard} does not exist in {count} shards", file=sys.stderr)
        return 2
    root = pathlib.Path(__file__).resolve().parents[1]
    paths = sorted((root / "tests").glob("test_*.py"))
    mine = shard_files(paths, shard, count)
    print(
        f"shard {shard}/{count}: {len(mine)} of {len(paths)} test files",
        file=sys.stderr,
    )
    for path in mine:
        print(f"tests.{path.stem}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
