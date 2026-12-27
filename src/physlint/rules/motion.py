"""Checks that recorded motion, commands, and stored velocities describe the same movement."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import numpy as np

from physlint.models.dataset import DatasetView, Stream
from physlint.models.finding import Finding, Location, Severity
from physlint.models.rule import Rule, RuleMetadata, RuleNotApplicable
from physlint.rules.common import finding
from physlint.rules.statistics import _correlation, _float_streams, _load_stream

_STATE, _ACTION = "observation.state", "action"
_VELOCITY_WORDS = {
    "qvel": "qpos",
    "vel": "pos",
    "velocity": "position",
    "velocities": "positions",
}
_GRIPPER = re.compile(r"gripper|finger|jaw|claw", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z]+")


def _names(stream: Stream | None) -> list[str]:
    """Return one name per dimension, or nothing when names are absent or ambiguous."""
    if stream is None or not stream.names:
        return []
    groups = [stream.names] if isinstance(stream.names, list) else list(stream.names.values())
    names = [str(name) for group in groups for name in group]
    width = int(np.prod(stream.shape)) if stream.shape else 1
    return names if len(names) == width and len(set(names)) == width else []


def _stream(dataset: DatasetView, key: str) -> Stream | None:
    return next((item for item in dataset.inventory.streams if item.key == key), None)


@dataclass(frozen=True)
class _Joints:
    """Action and state columns that describe the same joints, per episode."""

    labels: list[Any]
    dimensions: list[int]
    actions: dict[str, np.ndarray]
    states: dict[str, np.ndarray]


def _paired_joints(dataset: DatasetView) -> _Joints:
    """Match action and state joints by name, or by position when both have the same width."""
    actions, states = _load_stream(dataset, _ACTION), _load_stream(dataset, _STATE)
    action_names, state_names = _names(_stream(dataset, _ACTION)), _names(_stream(dataset, _STATE))
    shared = [name for name in state_names if name in action_names]
    action_columns = [action_names.index(name) for name in shared]
    state_columns = [state_names.index(name) for name in shared]
    paired_actions: dict[str, np.ndarray] = {}
    paired_states: dict[str, np.ndarray] = {}
    for identifier, state in states.items():
        action = actions.get(identifier)
        if action is None or len(action) != len(state):
            continue
        if shared:
            if action.shape[1] != len(action_names) or state.shape[1] != len(state_names):
                continue
            action, state = action[:, action_columns], state[:, state_columns]
        elif action.shape != state.shape:
            continue
        paired_actions[identifier], paired_states[identifier] = action, state
    widths = {values.shape[1] for values in paired_states.values()}
    if len(widths) != 1:
        raise RuleNotApplicable("action and state do not describe the same joints")
    width = widths.pop()
    dimensions = state_columns if shared else list(range(width))
    return _Joints(list(shared) or list(dimensions), dimensions, paired_actions, paired_states)


def _continuous(values: np.ndarray) -> np.ndarray:
    """Exclude on/off signals, such as a lamp or a binary gripper command."""
    return np.array([np.unique(values[:, dim]).size > 8 for dim in range(values.shape[1])], dtype=bool)


def _copied(action: np.ndarray, state: np.ndarray, lag: int, tolerance: float, minimum: float) -> bool:
    """Compare only samples where the command moved: a resting joint may match its command exactly."""
    size = len(action) - lag
    moving = np.flatnonzero(np.diff(action[:size]) != 0) + 1
    if moving.size < 10:
        return False
    return bool(np.mean(np.abs(state[moving + lag] - action[moving]) <= tolerance) >= minimum)


class StateCopiesActionRule:
    metadata = RuleMetadata(
        id="numeric.state_copies_action",
        version="1.0.0",
        title="Measured state is not a copy of the command",
        description="State identical to a moving command is not a measurement, so tracking error is lost.",
        severity=Severity.WARNING,
        scope="episode",
        cost="linear",
        required_capabilities=frozenset({"numeric", "episodes"}),
        required_streams=frozenset({_ACTION, _STATE}),
        option_defaults={"min_equal_fraction": 0.98, "max_findings": 50},
        limitations=(
            "Some simulators and grippers without feedback legitimately report the command as state. When most of "
            "the dataset matches one row later, it is treated as the convention that defines action as the next state."
        ),
        remediation="Record state from the robot's sensors instead of the command stream.",
    )

    def run(self, dataset: DatasetView, options: dict[str, Any], severity: Severity) -> list[Finding]:
        joints = _paired_joints(dataset)
        minimum = float(options["min_equal_fraction"])
        everything = np.concatenate(list(joints.actions.values()))
        tolerance = 1e-6 * np.maximum(np.ptp(everything, axis=0), np.abs(everything).max(axis=0))
        continuous = _continuous(everything)
        matches = {
            lag: np.array(
                [
                    [
                        continuous[dim] and _copied(action[:, dim], state[:, dim], lag, tolerance[dim], minimum)
                        for dim in range(action.shape[1])
                    ]
                    for action, state in ((joints.actions[key], joints.states[key]) for key in joints.states)
                ]
            )
            for lag in (0, 1)
        }
        if np.any(continuous) and np.mean(matches[1][:, continuous]) > 0.5:
            matches[1][:] = False
        findings: list[Finding] = []
        for position, identifier in enumerate(joints.states):
            for lag, table in matches.items():
                copied = np.flatnonzero(table[position])
                if not copied.size:
                    continue
                shift = "" if lag == 0 else " one row later"
                findings.append(
                    finding(
                        self.metadata,
                        severity,
                        f"State positions are a copy of the commands{shift} in {identifier}",
                        location=Location(episode=identifier, stream=_STATE),
                        observed={
                            "dimensions": [joints.dimensions[dim] for dim in copied],
                            "joints": [joints.labels[dim] for dim in copied],
                            "lag_rows": lag,
                        },
                        expected="measured state differs from the command while it moves",
                    )
                )
                if len(findings) >= options["max_findings"]:
                    return findings
        return findings


def _still_travel(action: np.ndarray, state: np.ndarray, minimum: int) -> tuple[float, int, int]:
    """Return the largest command travel during one run of constant state, with the run's bounds."""
    still = np.concatenate(([0], (np.diff(state) == 0).astype(int), [0]))
    edges = np.flatnonzero(np.diff(still)).reshape(-1, 2)
    best = (0.0, 0, 0)
    for start, end in edges:
        if end - start >= minimum:
            best = max(best, (float(np.ptp(action[start : end + 1])), int(start), int(end)))
    return best


class FrozenJointRule:
    metadata = RuleMetadata(
        id="numeric.frozen_joint",
        version="1.0.0",
        title="Joints do not stay frozen while their command moves",
        description="A joint reading that stops changing while its command moves suggests a frozen sensor.",
        severity=Severity.WARNING,
        scope="episode",
        cost="linear",
        required_capabilities=frozenset({"numeric", "episodes"}),
        required_streams=frozenset({_ACTION, _STATE}),
        option_defaults={
            "min_episodes": 3,
            "min_seconds": 0.5,
            "min_command_travel": 0.25,
            "usual_travel_factor": 1.5,
            "max_findings": 50,
        },
        limitations=(
            "Runs only when state usually tracks action, and compares each joint with the other episodes. Grippers "
            "stop when they hold an object, so joints named as grippers are reported only if they never move. "
            "On/off signals and joints whose commands barely move are skipped."
        ),
        remediation="Check the joint's encoder and state transport for the cited samples.",
    )

    def run(self, dataset: DatasetView, options: dict[str, Any], severity: Severity) -> list[Finding]:
        joints = _paired_joints(dataset)
        if len(joints.states) < max(2, int(options["min_episodes"])):
            raise RuleNotApplicable("needs several episodes to compare")
        correlations = np.stack([_correlation(joints.actions[key], joints.states[key]) for key in joints.states])
        varying = np.any(np.isfinite(correlations), axis=0)
        usual = np.full(correlations.shape[1], np.nan)
        if np.any(varying):
            usual[varying] = np.nanmedian(correlations[:, varying], axis=0)
        if not np.any(varying) or np.median(usual[varying]) < 0.7:
            raise RuleNotApplicable("state does not usually track action")
        commands = np.concatenate(list(joints.actions.values()))
        reach = np.ptp(commands, axis=0)
        used = (reach >= 0.05 * reach.max()) & _continuous(commands)
        findings: list[Finding] = []
        identifiers = list(joints.states)
        minimum = max(3, int(np.ceil(float(options["min_seconds"]) * float(dataset.inventory.fps or 30.0))))
        frozen: dict[str, list[tuple[int, float, float, int, int]]] = {}
        for dim in np.flatnonzero(used):
            columns = [joints.states[key][:, dim] for key in identifiers]
            values = np.concatenate(columns)
            if np.ptp(values) == 0:
                findings.append(
                    finding(
                        self.metadata,
                        severity,
                        f"Joint {joints.labels[dim]} never moves in any episode although it is commanded to",
                        location=Location(stream=_STATE),
                        observed={"dimensions": [joints.dimensions[dim]], "command_range": float(reach[dim])},
                        expected="state changes when its command moves",
                    )
                )
                continue
            # A gripper closed on an object stops while its command keeps moving, exactly like a frozen sensor.
            if _GRIPPER.search(str(joints.labels[dim])) or not usual[dim] >= 0.7:
                continue
            runs = [
                _still_travel(joints.actions[key][:, dim], column, minimum)
                for key, column in zip(identifiers, columns, strict=True)
            ]
            travel = np.array([item[0] for item in runs]) / reach[dim]
            for position, identifier in enumerate(identifiers):
                normal = float(np.delete(travel, position).max())
                limit = max(float(options["min_command_travel"]), normal * float(options["usual_travel_factor"]))
                if travel[position] > limit:
                    _, start, end = runs[position]
                    frozen.setdefault(identifier, []).append((int(dim), float(travel[position]), limit, start, end))
        for identifier in identifiers:
            items = frozen.get(identifier)
            if not items:
                continue
            findings.append(
                finding(
                    self.metadata,
                    severity,
                    f"State is frozen while its command moves in {identifier}",
                    location=Location(episode=identifier, stream=_STATE, sample_index=min(item[3] for item in items)),
                    observed={
                        "dimensions": [joints.dimensions[item[0]] for item in items],
                        "joints": [joints.labels[item[0]] for item in items],
                        "command_travel": [round(item[1], 4) for item in items],
                        "samples": [[item[3], item[4]] for item in items],
                    },
                    expected={"command_travel_below": [round(item[2], 4) for item in items]},
                )
            )
        return findings[: int(options["max_findings"])]


def _position_name(name: str) -> str | None:
    """Turn ``joint_vel.0`` into ``joint_pos.0``; return nothing when the name is not a velocity."""
    renamed = _WORD.sub(lambda match: _VELOCITY_WORDS.get(match.group().lower(), match.group()), name)
    return renamed if renamed != name else None


@dataclass(frozen=True)
class _VelocityPair:
    velocity: str
    position: str
    velocity_columns: list[int]
    position_columns: list[int]


def _velocity_pairs(dataset: DatasetView, options: dict[str, Any]) -> Iterator[_VelocityPair]:
    streams = {key: _stream(dataset, key) for key in _float_streams(dataset, {"streams": []})}
    widths = {key: int(np.prod(item.shape)) if item and item.shape else 1 for key, item in streams.items()}
    configured: dict[str, str] = options["pairs"]
    for key, item in streams.items():
        renamed = _position_name(key)
        target = configured.get(key) or (renamed if renamed in streams else None)
        if target is None and renamed is not None and key.startswith("observation.") and _STATE in streams:
            target = _STATE
        if target in widths and widths[target] == widths[key]:
            columns = list(range(widths[key]))
            yield _VelocityPair(key, target, columns, columns)
            continue
        if key == _ACTION:
            continue
        names = _names(item)
        matched = [
            (column, names.index(position))
            for column, name in enumerate(names)
            if (position := _position_name(name)) in names
        ]
        if matched:
            yield _VelocityPair(key, key, [pair[0] for pair in matched], [pair[1] for pair in matched])


def _smooth(values: np.ndarray) -> np.ndarray:
    kernel = np.ones(5) / 5
    return np.stack([np.convolve(values[:, dim], kernel, mode="valid") for dim in range(values.shape[1])], axis=1)


class VelocityConsistencyRule:
    metadata = RuleMetadata(
        id="numeric.velocity_consistency",
        version="1.0.0",
        title="Stored velocities match the change in position",
        description="Velocities that are zero, reversed, or in another unit contradict the recorded movement.",
        severity=Severity.WARNING,
        scope="episode",
        cost="linear",
        required_capabilities=frozenset({"numeric", "timestamps", "episodes"}),
        option_defaults={
            "pairs": {},
            "min_correlation": 0.8,
            "max_scale_ratio": 3.0,
            "min_travel_fraction": 0.1,
            "max_findings": 50,
        },
        limitations=(
            "Finds velocities by name, such as observation.velocity or joint_vel beside joint_pos; set pairs to map "
            "other streams. Noisy velocities that do not correlate with the movement are not reported."
        ),
        remediation="Store velocities in position units per second, with the same joint order and sign.",
    )

    def run(self, dataset: DatasetView, options: dict[str, Any], severity: Severity) -> list[Finding]:
        fps = dataset.inventory.fps
        if fps is None or fps <= 0:
            raise RuleNotApplicable("source does not declare a positive FPS")
        pairs = list(_velocity_pairs(dataset, options))
        if not pairs:
            raise RuleNotApplicable("no stored velocity has a matching position")
        findings: list[Finding] = []
        for pair in pairs:
            velocities, positions = _load_stream(dataset, pair.velocity), _load_stream(dataset, pair.position)
            shared = [
                key
                for key in velocities
                if key in positions and len(positions[key]) == len(velocities[key]) and len(velocities[key]) >= 20
            ]
            if not shared:
                continue
            reach = np.ptp(np.concatenate([positions[key][:, pair.position_columns] for key in shared]), axis=0)
            for identifier in shared:
                position = positions[identifier][:, pair.position_columns]
                stored = velocities[identifier][:, pair.velocity_columns]
                moved = np.ptp(position, axis=0) >= np.maximum(reach * float(options["min_travel_fraction"]), 1e-6)
                problems = self._compare(position, stored, moved, float(fps), options)
                for problem, items in problems.items():
                    findings.append(
                        finding(
                            self.metadata,
                            severity,
                            f"Stored velocity {problem} in {identifier}",
                            location=Location(episode=identifier, stream=pair.velocity),
                            observed={
                                "dimensions": [pair.velocity_columns[dim] for dim, _ in items],
                                "scale": [round(scale, 4) for _, scale in items],
                            },
                            expected={"scale": 1.0, "position_stream": pair.position},
                        )
                    )
                    if len(findings) >= options["max_findings"]:
                        return findings
        return findings

    @staticmethod
    def _compare(
        position: np.ndarray, stored: np.ndarray, moved: np.ndarray, fps: float, options: dict[str, Any]
    ) -> dict[str, list[tuple[int, float]]]:
        measured = _smooth((position[2:] - position[:-2]) * fps / 2.0)
        recorded = _smooth(stored[1:-1])
        limit = float(options["max_scale_ratio"])
        problems: dict[str, list[tuple[int, float]]] = {}
        for dim in np.flatnonzero(moved):
            if not np.any(stored[:, dim]):
                problems.setdefault("is zero although the joint moves", []).append((int(dim), 0.0))
                continue
            speed = np.abs(measured[:, dim])
            keep = speed <= np.percentile(speed, 99)  # An angle wrapping by a full turn is not a velocity.
            first, second = measured[keep, dim], recorded[keep, dim]
            correlation = float(_correlation(first[:, None], second[:, None])[0])
            energy = float(np.dot(first, first))
            if not np.isfinite(correlation) or abs(correlation) < float(options["min_correlation"]) or energy == 0:
                continue
            scale = float(np.dot(first, second)) / energy
            if correlation < 0:
                problems.setdefault("has the opposite sign to the movement", []).append((int(dim), scale))
            elif scale > limit or scale < 1.0 / limit:
                problems.setdefault("does not match the unit of the movement", []).append((int(dim), scale))
        return problems


MOTION_RULES: list[Rule] = [StateCopiesActionRule(), FrozenJointRule(), VelocityConsistencyRule()]
