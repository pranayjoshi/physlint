# Physlint 0.6.0

This release adds three rules that check whether recorded motion, commands, and stored velocities describe the same movement. Existing rules and configurations are unchanged. See the [changelog](https://github.com/pranayjoshi/physlint/blob/master/CHANGELOG.md).

## New rules

- `numeric.state_copies_action` reports state that equals the command, sample for sample, while the command moves. Such data holds no measurement, so tracking error is lost.
- `numeric.frozen_joint` reports a joint reading that stays constant while its command moves, or that never changes in any episode.
- `numeric.velocity_consistency` reports stored velocities that are zero, reversed, or on another scale compared with the change in position.

All three are on by default and report warnings, so they do not fail CI unless your contract raises their severity. Details are in the [rule specifications](rules/mvp-rules.md).

## Limits

- Some simulators and grippers without feedback legitimately report the command as state, and `numeric.state_copies_action` still warns about them. When most of a dataset matches one row later, it is treated as the convention that defines action as the next state, and is not reported.
- `numeric.frozen_joint` needs three episodes and a state that usually tracks its action. Short freezes are often missed. Joints named as grippers are reported only if they never move, because a gripper holding an object also stops.
- `numeric.velocity_consistency` finds velocities by name; use its `pairs` option for other names. It has been exercised on only one public dataset with stored velocities.
- During development the new rules raised no findings on the public LeRobot datasets available locally. That is a small sample, not a false-alarm rate.

## Evidence

The [0.6.0 verification directory](https://github.com/pranayjoshi/physlint/tree/master/validation/reports/release-0.6.0) records fresh runs with this release:

- All four pinned LeRobot v3 sources passed, and all three controlled corruptions were detected.
- All four MCAP/ROS 2 cases matched their expected outcomes.
- Both public LeRobot v2 sources passed without findings or errors.

The [corruption benchmark](validation/corruption-benchmark.md) was not rerun; its published results describe 0.5.0. Public examples establish scoped compatibility; they do not certify every dataset using that format.

## Upgrading

- The `pranayjoshi/physlint@v1` GitHub Action tag still points to 0.4.0. Pin `@v0.6.0` to use this release.
