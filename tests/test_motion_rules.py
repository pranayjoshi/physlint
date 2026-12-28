"""Rules that compare recorded state with commands and stored velocities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from physlint.config import Config, ConfigurationError
from physlint.engine.discovery import discover
from physlint.engine.planner import plan_rules
from physlint.engine.runner import run_validation
from physlint.models.finding import RuleResult, RuleStatus

FPS, LENGTH = 30, 200
JOINTS = ["shoulder", "elbow", "gripper"]
Episodes = list[dict[str, np.ndarray]]


def recordings(count: int = 4) -> Episodes:
    """Smooth commands that a noisy, slightly delayed robot follows."""
    rng = np.random.default_rng(3)
    time = np.arange(LENGTH)[:, None] / FPS
    episodes = []
    for _ in range(count):
        action = np.sin(2 * np.pi * rng.uniform(0.25, 0.4, 3) * time + rng.uniform(0, 6, 3))
        state = np.vstack([action[:1], action[:1], action[:-2]]) + rng.normal(0, 0.001, action.shape)
        episodes.append({"action": action, "state": state, "velocity": np.gradient(state, 1 / FPS, axis=0)})
    return episodes


def write(root: Path, episodes: Episodes, names: list[str] | None = JOINTS, velocity: bool = True) -> Path:
    (root / "meta" / "episodes" / "chunk-000").mkdir(parents=True)
    (root / "data" / "chunk-000").mkdir(parents=True)
    keys = {"action": "action", "state": "observation.state"} | (
        {"velocity": "observation.velocity"} if velocity else {}
    )
    count, total = len(episodes), len(episodes) * LENGTH
    integer = {"dtype": "int64", "shape": [1]}
    vector: dict[str, Any] = {"dtype": "float32", "shape": [3]} | ({"names": names} if names else {})
    info = {
        "codebase_version": "v3.0",
        "robot_type": "testbot",
        "fps": FPS,
        "total_episodes": count,
        "total_frames": total,
        "features": {
            "timestamp": {"dtype": "float64", "shape": [1]},
            **{key: integer for key in ("frame_index", "episode_index", "index")},
            **{key: vector for key in keys.values()},
        },
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
    }
    (root / "meta" / "info.json").write_text(json.dumps(info), encoding="utf-8")
    columns = {
        "timestamp": np.tile(np.arange(LENGTH) / FPS, count),
        "frame_index": np.tile(np.arange(LENGTH), count),
        "episode_index": np.repeat(np.arange(count), LENGTH),
        "index": np.arange(total),
    }
    vectors = {
        key: pa.array(np.concatenate([item[name] for item in episodes]).tolist(), type=pa.list_(pa.float32(), 3))
        for name, key in keys.items()
    }
    pq.write_table(pa.table({**columns, **vectors}), root / "data" / "chunk-000" / "file-000.parquet")
    starts = [index * LENGTH for index in range(count)]
    zeros = [0] * count
    records = {
        "episode_index": list(range(count)),
        "length": [LENGTH] * count,
        "tasks": [["test"]] * count,
        "data/chunk_index": zeros,
        "data/file_index": zeros,
        "dataset_from_index": starts,
        "dataset_to_index": [start + LENGTH for start in starts],
        "meta/episodes/chunk_index": zeros,
        "meta/episodes/file_index": zeros,
    }
    pq.write_table(pa.table(records), root / "meta" / "episodes" / "chunk-000" / "file-000.parquet")
    return root


def check(root: Path, rule: str, config: Config | None = None) -> RuleResult:
    report = run_validation(discover(root), config or Config())
    return next(result for result in report.results if result.rule_id == f"numeric.{rule}")


@pytest.mark.parametrize("rule", ["state_copies_action", "frozen_joint", "velocity_consistency"])
def test_healthy_recordings_pass(tmp_path, rule):
    assert check(write(tmp_path / "data", recordings()), rule).status == RuleStatus.PASSED


@pytest.mark.parametrize(("lag", "joints"), [(0, [0, 1, 2]), (1, [0, 1, 2]), (0, [1])])
def test_copied_state_is_located(tmp_path, lag, joints):
    episodes = recordings()
    action, state = episodes[1]["action"], episodes[1]["state"]
    state[lag:, joints] = action[: LENGTH - lag, joints]
    result = check(write(tmp_path / "data", episodes), "state_copies_action")
    assert [finding.location.episode for finding in result.findings] == ["episode_000001"]
    assert result.findings[0].observed["dimensions"] == joints
    assert result.findings[0].observed["lag_rows"] == lag


def test_next_state_actions_are_a_convention_but_same_row_copies_are_not(tmp_path):
    shifted, same = recordings(), recordings()
    for episode in shifted:
        episode["state"][1:] = episode["action"][:-1]
    for episode in same:
        episode["state"][:] = episode["action"]
    assert check(write(tmp_path / "shifted", shifted), "state_copies_action").status == RuleStatus.PASSED
    assert len(check(write(tmp_path / "same", same), "state_copies_action").findings) == 4


def test_resting_joint_equal_to_its_command_is_not_a_copy(tmp_path):
    episodes = recordings()
    episodes[1]["action"][:, 0] = episodes[1]["state"][:, 0] = 0.5
    assert check(write(tmp_path / "data", episodes), "state_copies_action").status == RuleStatus.PASSED


def test_joint_frozen_until_the_end_is_located(tmp_path):
    episodes = recordings()
    episodes[2]["state"][80:, 1] = episodes[2]["state"][80, 1]
    result = check(write(tmp_path / "data", episodes), "frozen_joint")
    assert [finding.location.episode for finding in result.findings] == ["episode_000002"]
    assert result.findings[0].observed["joints"] == ["elbow"]
    assert result.findings[0].location.sample_index == 80


def test_blocked_gripper_is_reported_only_if_it_never_moves(tmp_path):
    blocked, dead = recordings(), recordings()
    blocked[2]["state"][80:, 2] = blocked[2]["state"][80, 2]
    for episode in dead:
        episode["state"][:, 2] = 0.3
    assert check(write(tmp_path / "blocked", blocked), "frozen_joint").status == RuleStatus.PASSED
    result = check(write(tmp_path / "dead", dead), "frozen_joint")
    assert ["never moves" in finding.message for finding in result.findings] == [True]


def test_unused_joint_and_short_datasets_are_not_reported(tmp_path):
    episodes = recordings()
    for episode in episodes:
        episode["state"][:, 0] = episode["action"][:, 0] = 0.0
    assert check(write(tmp_path / "unused", episodes), "frozen_joint").status == RuleStatus.PASSED
    assert check(write(tmp_path / "short", recordings(2)), "frozen_joint").status == RuleStatus.NOT_RUN


@pytest.mark.parametrize(
    ("factor", "message"), [(0.0, "is zero"), (57.3, "unit"), (1 / 57.3, "unit"), (-1.0, "opposite sign")]
)
def test_wrong_velocities_are_explained(tmp_path, factor, message):
    episodes = recordings()
    episodes[1]["velocity"][:, 1] *= factor
    result = check(write(tmp_path / "data", episodes, names=None), "velocity_consistency")
    assert [finding.location.episode for finding in result.findings] == ["episode_000001"]
    assert message in result.findings[0].message
    assert result.findings[0].observed["dimensions"] == [1]


def test_velocity_columns_inside_state_are_paired_by_name(tmp_path):
    episodes = recordings()
    for episode in episodes:
        episode["state"][:, 1] = episode["velocity"][:, 0]
    names = ["arm_joint_pos.0", "arm_joint_vel.0", "gripper"]
    healthy = write(tmp_path / "healthy", episodes, names=names, velocity=False)
    assert check(healthy, "velocity_consistency").status == RuleStatus.PASSED
    episodes[3]["state"][:, 1] = 0
    result = check(write(tmp_path / "zero", episodes, names=names, velocity=False), "velocity_consistency")
    assert result.findings[0].observed["dimensions"] == [1]


def test_velocity_rule_needs_a_stored_velocity(tmp_path):
    result = check(write(tmp_path / "data", recordings(), velocity=False), "velocity_consistency")
    assert result.status == RuleStatus.NOT_RUN


@pytest.mark.parametrize(
    ("rule", "options"),
    [
        ("state_copies_action", {"min_equal_fraction": "all"}),
        ("frozen_joint", {"min_seconds": -1}),
        ("velocity_consistency", {"max_scale_ratio": 1}),
        ("velocity_consistency", {"pairs": ["observation.velocity"]}),
    ],
)
def test_invalid_options_are_rejected(tmp_path, rule, options):
    dataset = discover(write(tmp_path / "data", recordings()))
    with pytest.raises(ConfigurationError):
        plan_rules(dataset, Config(rules={f"numeric.{rule}": {"options": options}}))


def drop_joint(root: Path, episode: int, split: bool) -> Path:
    """Store one episode with a joint less, in the shared file or with one file per episode."""
    path = root / "data" / "chunk-000" / "file-000.parquet"
    table = pq.read_table(path)
    owners = table["episode_index"].to_pylist()
    for key in ("action", "observation.state", "observation.velocity"):
        rows = [
            row[:-1] if owner == episode else row for row, owner in zip(table[key].to_pylist(), owners, strict=True)
        ]
        table = table.set_column(table.schema.get_field_index(key), key, pa.array(rows, type=pa.list_(pa.float32())))
    pq.write_table(table, path)
    if split:
        records = root / "meta" / "episodes" / "chunk-000" / "file-000.parquet"
        metadata = pq.read_table(records)
        count = metadata.num_rows
        for index in range(count):
            pq.write_table(table.slice(index * LENGTH, LENGTH), path.with_name(f"file-{index:03d}.parquet"))
        column = metadata.schema.get_field_index("data/file_index")
        pq.write_table(metadata.set_column(column, "data/file_index", pa.array(range(count))), records)
    return root


@pytest.mark.parametrize("split", [False, True])
def test_one_recording_with_a_joint_less_does_not_affect_the_others(tmp_path, split):
    episodes = recordings()
    episodes[0]["state"][100, 1] = 9.0
    root = drop_joint(write(tmp_path / "data", episodes), 1, split)
    limits = {"observation.state": {"min": [-2.0] * 3, "max": [2.0] * 3}}
    config = Config(
        rules={
            "numeric.configured_bounds": {"options": {"limits": limits}},
            "numeric.discontinuity": {"options": {"max_delta": {"observation.state": [1.0] * 3}}},
        }
    )
    report = run_validation(discover(root), config)
    assert [result.rule_id for result in report.results if result.status == RuleStatus.ERRORED] == []
    found = {
        result.rule_id: {finding.location.episode for finding in result.findings}
        for result in report.results
        if result.findings
    }
    assert found.pop("manifest.shape_consistency") == {"episode_000001"}
    assert {"numeric.configured_bounds", "numeric.discontinuity", "numeric.outlier_jumps"} <= set(found)
    assert set().union(*found.values()) == {"episode_000000"}


def test_limits_that_never_fit_are_still_an_error(tmp_path):
    limits = {"observation.state": {"min": [-2.0] * 5, "max": [2.0] * 5}}
    config = Config(rules={"numeric.configured_bounds": {"options": {"limits": limits}}})
    assert check(write(tmp_path / "data", recordings()), "configured_bounds", config).status == RuleStatus.ERRORED
