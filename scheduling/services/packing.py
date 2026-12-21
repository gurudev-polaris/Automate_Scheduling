from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable, Sequence

from curriculum.models import Subject, SyllabusNode

TWO_DP = Decimal("0.01")
ZERO = Decimal("0.00")


def q2(value: Decimal | int | str) -> Decimal:
    return Decimal(str(value)).quantize(TWO_DP)


@dataclass(frozen=True)
class TopicDemand:
    syllabus_node: SyllabusNode
    remaining_weight: Decimal


@dataclass(frozen=True)
class SlotCapacity:
    slot_idx: int
    duration_weight: Decimal


@dataclass
class PackedAllocation:
    slot_idx: int
    syllabus_node: SyllabusNode
    allocated_weight: Decimal
    sequence_in_slot: int
    part_index: int = 1
    part_total: int = 1


@dataclass
class PackingResult:
    allocations_by_slot: dict[int, list[PackedAllocation]] = field(default_factory=dict)
    all_allocations: list[PackedAllocation] = field(default_factory=list)
    overflow: list[TopicDemand] = field(default_factory=list)


def build_topic_demands_for_subject(subject: Subject) -> list[TopicDemand]:
    """Return ordered leaf SUB_MODULE TopicDemands preserving module & sub-module order."""
    sub_modules = (
        SyllabusNode.objects.filter(
            subject=subject,
            node_type=SyllabusNode.NodeType.SUB_MODULE,
        )
        .select_related("parent")
        .order_by("parent__sequence_order", "sequence_order", "id")
    )
    return [
        TopicDemand(syllabus_node=node, remaining_weight=q2(node.slot_weight))
        for node in sub_modules
    ]


def extract_demands_from_allocations(allocations: Iterable) -> list[TopicDemand]:
    """Collapse existing SlotTopicAllocation records into ordered FIFO TopicDemands.

    Used by FR-08/FR-09 re-projection: if a topic was previously split into two parts
    (e.g., 1.00 + 0.50), preserving its first-seen position and summing its remaining
    un-delivered weight lets pack_topics_into_slots cleanly re-pack it into future slots.
    """
    ordered_nodes: dict[int, SyllabusNode] = {}
    totals: dict[int, Decimal] = defaultdict(lambda: ZERO)

    for alloc in allocations:
        node = alloc.syllabus_node
        if node.pk not in ordered_nodes:
            ordered_nodes[node.pk] = node
        totals[node.pk] += q2(alloc.allocated_weight)

    return [
        TopicDemand(syllabus_node=node, remaining_weight=totals[node_id])
        for node_id, node in ordered_nodes.items()
        if totals[node_id] > ZERO
    ]


def pack_topics_into_slots(
    demands: Sequence[TopicDemand],
    slot_capacities: Sequence[SlotCapacity],
) -> PackingResult:
    """Greedily pack ordered fractional/integer topic weights into ordered slots.

    Supports:
    - Multiple fractional sub-modules sharing one slot (e.g., 0.50 + 0.50 -> 1.00).
    - A multi-slot sub-module split across slots (e.g., 2.00 -> 1.00 [1/2] + 1.00 [2/2]).
    - Mixed partial splits (e.g., 1.50 -> 1.00 [1/2] + 0.50 [2/2], leaving 0.50 capacity).
    - Non-destructive overflow reporting when slot capacity < total topic weight.
    """
    result = PackingResult(allocations_by_slot={sc.slot_idx: [] for sc in slot_capacities})
    queue = [[d.syllabus_node, q2(d.remaining_weight)] for d in demands if q2(d.remaining_weight) > ZERO]
    if not queue or not slot_capacities:
        result.overflow = [TopicDemand(node, rem) for node, rem in queue if rem > ZERO]
        return result

    q_idx = 0
    for sc in slot_capacities:
        slot_rem = q2(sc.duration_weight)
        seq_in_slot = 1
        while slot_rem > ZERO and q_idx < len(queue):
            node, topic_rem = queue[q_idx]
            take = slot_rem if slot_rem <= topic_rem else topic_rem
            if take > ZERO:
                alloc = PackedAllocation(
                    slot_idx=sc.slot_idx,
                    syllabus_node=node,
                    allocated_weight=take,
                    sequence_in_slot=seq_in_slot,
                )
                result.allocations_by_slot[sc.slot_idx].append(alloc)
                result.all_allocations.append(alloc)
                seq_in_slot += 1
                slot_rem -= take
                topic_rem -= take
                queue[q_idx][1] = topic_rem
            if topic_rem <= ZERO:
                q_idx += 1

    # Compute accurate part_index / part_total per syllabus node.
    by_node: dict[int, list[PackedAllocation]] = defaultdict(list)
    for alloc in result.all_allocations:
        by_node[alloc.syllabus_node.pk].append(alloc)
    for allocs in by_node.values():
        total_parts = len(allocs)
        for idx, alloc in enumerate(allocs, start=1):
            alloc.part_index = idx
            alloc.part_total = total_parts

    result.overflow = [
        TopicDemand(syllabus_node=node, remaining_weight=rem)
        for node, rem in queue[q_idx:]
        if rem > ZERO
    ]
    return result
