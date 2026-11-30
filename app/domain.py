"""Domain rules for scores, nested repeats, and stable occurrence identities.

A score is a linear list of measures plus a set of numbered repeat sections.
An *occurrence* is one visit to a measure in the expanded performance order.
Its identity is the measure id plus the (section number, pass) chain that led
to it -- deliberately independent of its ordinal position in the order.  That
is what lets an annotation survive a pass-count edit that moves the occurrence
somewhere else.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable


class ScoreValidationError(ValueError):
    """Raised when a score definition violates the structural rules."""

    def __init__(self, errors: list[dict[str, str]]):
        self.errors = errors
        super().__init__("invalid score definition")


@dataclass(frozen=True)
class Measure:
    id: str
    label: str | None = None


@dataclass(frozen=True)
class Section:
    number: int
    start_index: int
    end_index: int
    start_measure: str
    end_measure: str
    passes: int
    label: str | None = None
    depth: int = 1


@dataclass(frozen=True)
class NormalizedScore:
    title: str
    measures: tuple[Measure, ...]
    sections: tuple[Section, ...]

    def definition(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "measures": [
                {"id": m.id, "label": m.label} for m in self.measures
            ],
            "sections": [
                {
                    "number": s.number,
                    "start_measure": s.start_measure,
                    "end_measure": s.end_measure,
                    "passes": s.passes,
                    "label": s.label,
                }
                for s in self.sections
            ],
        }

    def public_sections(self) -> list[dict[str, Any]]:
        return [
            {
                "number": s.number,
                "start_measure": s.start_measure,
                "end_measure": s.end_measure,
                "start_index": s.start_index,
                "end_index": s.end_index,
                "passes": s.passes,
                "label": s.label,
                "depth": s.depth,
            }
            for s in self.sections
        ]


def canonical_json(value: Any, *, sort_keys: bool = False) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=sort_keys,
    )


def occurrence_id(measure_id: str, chain: Iterable[tuple[int, int]]) -> str:
    """Stable identity of one pass through a measure.

    The chain is ordered outermost section first.  It intentionally contains
    no ordinal position, so moving the occurrence does not change its id.
    """

    return canonical_json([measure_id, [[n, p] for n, p in chain]])


def _error(field: str, msg: str) -> dict[str, str]:
    return {"loc": field, "msg": msg}


def normalize_score(
    title: str,
    measures: list[dict[str, Any]],
    sections: list[dict[str, Any]],
) -> NormalizedScore:
    errors: list[dict[str, str]] = []

    title = (title or "").strip()
    if not title:
        errors.append(_error("title", "标题不能为空"))

    normalized_measures: list[Measure] = []
    measure_index: dict[str, int] = {}
    if not measures:
        errors.append(_error("measures", "至少需要一个小节"))
    for i, raw in enumerate(measures):
        mid = str(raw.get("id", "")).strip()
        label = raw.get("label")
        if not mid:
            errors.append(_error(f"measures[{i}].id", "小节 id 不能为空"))
            continue
        if mid in measure_index:
            errors.append(
                _error(f"measures[{i}].id", f"小节 id '{mid}' 重复")
            )
            continue
        measure_index[mid] = len(normalized_measures)
        normalized_measures.append(Measure(id=mid, label=label))

    normalized_sections: list[Section] = []
    seen_numbers: dict[int, int] = {}
    for i, raw in enumerate(sections):
        number = raw.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            errors.append(_error(f"sections[{i}].number", "段编号必须是整数"))
            continue
        if number in seen_numbers:
            errors.append(
                _error(
                    f"sections[{i}].number",
                    f"段编号 {number} 重复（已出现在 sections[{seen_numbers[number]}]）",
                )
            )
            continue
        seen_numbers[number] = i

        passes = raw.get("passes", 2)
        if not isinstance(passes, int) or isinstance(passes, bool) or not 1 <= passes <= 4:
            errors.append(
                _error(f"sections[{i}].passes", "每段遍数必须是 1～4 的整数")
            )

        start_measure = str(raw.get("start_measure", "")).strip()
        end_measure = str(raw.get("end_measure", "")).strip()
        if start_measure not in measure_index:
            errors.append(
                _error(
                    f"sections[{i}].start_measure",
                    f"起始小节 '{start_measure}' 不在小节清单中",
                )
            )
        if end_measure not in measure_index:
            errors.append(
                _error(
                    f"sections[{i}].end_measure",
                    f"结束小节 '{end_measure}' 不在小节清单中",
                )
            )
        if start_measure not in measure_index or end_measure not in measure_index:
            continue

        start_index = measure_index[start_measure]
        end_index = measure_index[end_measure]
        if start_index > end_index:
            errors.append(
                _error(
                    f"sections[{i}]",
                    "起始小节必须位于结束小节之前（含同一小节）",
                )
            )
            continue

        normalized_sections.append(
            Section(
                number=number,
                start_index=start_index,
                end_index=end_index,
                start_measure=start_measure,
                end_measure=end_measure,
                passes=passes if isinstance(passes, int) else 2,
                label=raw.get("label"),
                depth=1,
            )
        )

    if errors:
        raise ScoreValidationError(errors)

    # Pairwise interval rules: disjoint or contained (equal boundaries are
    # allowed), never crossing and never identical.
    for a_idx in range(len(normalized_sections)):
        a = normalized_sections[a_idx]
        for b_idx in range(a_idx + 1, len(normalized_sections)):
            b = normalized_sections[b_idx]
            if a.start_index == b.start_index and a.end_index == b.end_index:
                errors.append(
                    _error(
                        f"sections[{a_idx}]/sections[{b_idx}]",
                        f"段 {a.number} 与段 {b.number} 区间相同，不允许",
                    )
                )
                continue
            a_contains_b = (
                a.start_index <= b.start_index and b.end_index <= a.end_index
            )
            b_contains_a = (
                b.start_index <= a.start_index and a.end_index <= b.end_index
            )
            disjoint = a.end_index < b.start_index or b.end_index < a.start_index
            if not (a_contains_b or b_contains_a or disjoint):
                errors.append(
                    _error(
                        f"sections[{a_idx}]/sections[{b_idx}]",
                        f"段 {a.number} 与段 {b.number} 区间交叉，不允许",
                    )
                )

    if errors:
        raise ScoreValidationError(errors)

    def contains(outer: Section, inner: Section) -> bool:
        if outer.number == inner.number:
            return False
        if outer.start_index == inner.start_index and outer.end_index == inner.end_index:
            return False
        return (
            outer.start_index <= inner.start_index
            and inner.end_index <= outer.end_index
        )

    # Build the nesting forest and enforce at most two levels of nesting.
    parents: dict[int, Section | None] = {}
    for sec in normalized_sections:
        containers = [t for t in normalized_sections if contains(t, sec)]
        parents[sec.number] = (
            min(containers, key=lambda t: (t.end_index - t.start_index, t.start_index))
            if containers
            else None
        )

    depth_memo: dict[int, int] = {}

    def depth_of(sec: Section) -> int:
        if sec.number in depth_memo:
            return depth_memo[sec.number]
        parent = parents[sec.number]
        depth = 1 if parent is None else depth_of(parent) + 1
        depth_memo[sec.number] = depth
        return depth

    final_sections: list[Section] = []
    for idx, sec in enumerate(normalized_sections):
        depth = depth_of(sec)
        if depth > 2:
            errors.append(
                _error(
                    f"sections[{idx}]",
                    f"段 {sec.number} 位于第 {depth} 层，最多允许两层嵌套",
                )
            )
        final_sections.append(
            Section(
                number=sec.number,
                start_index=sec.start_index,
                end_index=sec.end_index,
                start_measure=sec.start_measure,
                end_measure=sec.end_measure,
                passes=sec.passes,
                label=sec.label,
                depth=depth,
            )
        )

    if errors:
        raise ScoreValidationError(errors)

    final_sections.sort(
        key=lambda s: (s.start_index, -s.end_index, s.number)
    )
    return NormalizedScore(
        title=title,
        measures=tuple(normalized_measures),
        sections=tuple(final_sections),
    )


def normalize_definition(definition: dict[str, Any]) -> NormalizedScore:
    return normalize_score(
        title=definition.get("title", ""),
        measures=list(definition.get("measures", [])),
        sections=list(definition.get("sections", [])),
    )


def _children_map(
    score: NormalizedScore,
) -> dict[int | None, list[Section]]:
    """Map a parent section number (None = root) to direct children."""

    # Recompute parents from intervals; normalize_score has already validated
    # that all overlaps are proper containment.
    def contains(outer: Section, inner: Section) -> bool:
        return (
            outer.number != inner.number
            and outer.start_index <= inner.start_index
            and inner.end_index <= outer.end_index
            and not (
                outer.start_index == inner.start_index
                and outer.end_index == inner.end_index
            )
        )

    result: dict[int | None, list[Section]] = {}
    for sec in score.sections:
        containers = [
            t for t in score.sections if contains(t, sec)
        ]
        parent = (
            min(containers, key=lambda t: (t.end_index - t.start_index, t.start_index)).number
            if containers
            else None
        )
        result.setdefault(parent, []).append(sec)
    for children in result.values():
        children.sort(key=lambda s: (s.start_index, -s.end_index, s.number))
    return result


def iter_occurrences(score: NormalizedScore) -> Iterable[tuple[int, tuple[tuple[int, int], ...]]]:
    """Yield (measure index, section pass chain) in performance order."""

    children = _children_map(score)
    measures = score.measures
    emitted: list[tuple[int, tuple[tuple[int, int], ...]]] = []

    def emit(index: int, chain: tuple[tuple[int, int], ...]) -> None:
        emitted.append((index, chain))

    def render(
        lo: int,
        hi: int,
        chain: tuple[tuple[int, int], ...],
        parent: int | None,
    ) -> None:
        i = lo
        for child in children.get(parent, []):
            while i < child.start_index:
                emit(i, chain)
                i += 1
            for pass_no in range(1, child.passes + 1):
                render(
                    child.start_index,
                    child.end_index,
                    chain + ((child.number, pass_no),),
                    child.number,
                )
            i = child.end_index + 1
        while i <= hi:
            emit(i, chain)
            i += 1

    render(0, len(measures) - 1, (), None)
    return emitted


def occurrence_payload(
    measure_id: str, chain: tuple[tuple[int, int], ...]
) -> dict[str, Any]:
    return {
        "measure_id": measure_id,
        "passes": [
            {"number": section_number, "pass": pass_no}
            for section_number, pass_no in chain
        ],
    }


def occurrence_map(score: NormalizedScore) -> dict[str, dict[str, Any]]:
    """Map occurrence id -> structured occurrence payload for the whole score."""

    result: dict[str, dict[str, Any]] = {}
    for index, chain in iter_occurrences(score):
        measure_id = score.measures[index].id
        oid = occurrence_id(measure_id, chain)
        result[oid] = occurrence_payload(measure_id, chain)
    return result


def find_contiguous_sublist(
    haystack: list[str], needle: list[str]
) -> int | None:
    """Return the start index of ``needle`` as one contiguous slice of
    ``haystack`` (indices into the haystack), or ``None`` when it does not
    appear without gaps.

    Used to decide whether one practice run really covered a whole circled
    segment in order: every step of the segment must appear as a consecutive
    part of what that single run played.  Two separate runs can never be
    stitched together because this only looks inside one run's step list.
    """

    if not needle:
        return None
    span = len(needle)
    if span > len(haystack):
        return None
    for start in range(0, len(haystack) - span + 1):
        if haystack[start : start + span] == needle:
            return start
    return None


def build_performance(
    score: NormalizedScore,
    *,
    score_id: str,
    revision: int,
    is_current: bool,
    annotations_by_occurrence: dict[str, list[dict[str, Any]]] | None = None,
    include_annotations: bool = False,
) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    for index, chain in iter_occurrences(score):
        measure = score.measures[index]
        oid = occurrence_id(measure.id, chain)
        step: dict[str, Any] = {
            "index": len(steps) + 1,
            "measure_id": measure.id,
            "measure_label": measure.label,
            "occurrence_id": oid,
            "passes": [
                {"number": n, "pass": p} for n, p in chain
            ],
        }
        if include_annotations:
            step["annotations"] = (
                annotations_by_occurrence or {}
            ).get(oid, [])
        steps.append(step)

    return {
        "score_id": score_id,
        "revision": revision,
        "is_current": is_current,
        "total_steps": len(steps),
        "steps": steps,
    }
