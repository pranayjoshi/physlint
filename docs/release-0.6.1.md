# Physlint 0.6.1

This release fixes how datasets are checked when one episode has a different joint count from the others. Rules, options, and defaults are unchanged since [0.6.0](release-0.6.0.md). See the [changelog](https://github.com/pranayjoshi/physlint/blob/master/CHANGELOG.md).

## Fixed

When several episodes share a Parquet file and one of them had a joint missing, 0.6.0 and earlier:

- reported a shape mismatch for every episode, not only the affected one;
- could report healthy episodes as exact duplicates;
- stopped `numeric.configured_bounds` and `numeric.discontinuity` with an error, so limits were not checked for any episode.

With one file per episode, `numeric.outlier_jumps` stopped with an error. Now `manifest.shape_consistency` reports only the affected episode, and the other episodes are checked as usual. Rules that compare episodes leave the affected one out.

Limits whose length never matches the declared joint count are still an error.

## Evidence

The [0.6.1 verification directory](https://github.com/pranayjoshi/physlint/tree/master/validation/reports/release-0.6.1) records fresh runs with this release:

- All four pinned LeRobot v3 sources passed, and all three controlled corruptions were detected.
- All four MCAP/ROS 2 cases matched their expected outcomes.
- Both public LeRobot v2 sources passed without findings or errors.

Findings of the non-video rules were also identical to 0.6.0 on the public LeRobot datasets available locally. Public examples establish scoped compatibility; they do not certify every dataset using that format.

## Upgrading

- The `pranayjoshi/physlint@v1` GitHub Action tag still points to 0.4.0. Pin `@v0.6.1` to use this release.
