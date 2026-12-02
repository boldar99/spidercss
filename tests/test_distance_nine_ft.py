from functools import reduce
from itertools import combinations, combinations_with_replacement
from operator import xor
import random

import numpy as np
import pytest

from experiments.distance_nine_ft import DataErrors, check_sector


def repetition_checks(n):
    eye = np.eye(n, dtype=np.uint8)
    return eye[:-1] ^ eye[1:]


def brute_failure(groups, data, distance):
    columns = data.by_qubit
    minimum = {}
    for w in range(distance):
        for qs in combinations(columns, w):
            minimum.setdefault(reduce(xor, qs, 0), w)
    singles = [(f, x) for f, xs in groups.items() for x in xs]
    for k in range(1, (distance - 1) // 2 + 1):
        for combo in combinations_with_replacement(singles, k):
            flags, values = zip(*combo)
            if reduce(xor, flags):
                continue
            output = reduce(xor, values)
            if not data.nlogicals and minimum.get(output, distance) > k:
                return True
            if any(k + minimum.get(output ^ (diff << data.nchecks), distance) < distance
                   for diff in range(1, 1 << data.nlogicals)):
                return True
    return False


@pytest.mark.parametrize('primary', [False, True])
def test_four_fault_check_matches_full_enumeration(primary):
    h = repetition_checks(12)
    logicals = np.eye(12, dtype=np.uint8)[:int(primary)]
    data = DataErrors(h, logicals)
    rng = random.Random(43)
    for _ in range(12):
        groups = {}
        for f in (0, 1, 2, 4, 7):
            groups[f] = {reduce(xor, rng.sample(data.by_qubit, rng.randrange(1, 5))) for _ in range(2)}
        assert (check_sector(groups, data, 9) is not None) == brute_failure(groups, data, 9)
    safe = {f: set(data.by_qubit[:3]) for f in (0, 1, 2, 4, 7)}
    assert not brute_failure(safe, data, 9)
    assert check_sector(safe, data, 9) is None


def test_four_distinct_flag_masks_can_evade_all_flags():
    data = DataErrors(np.eye(9, dtype=np.uint8), np.empty((0, 9), np.uint8))
    groups = {1: {3}, 2: {4}, 4: {8}, 7: {16}}
    assert check_sector(groups, data, 7) is None
    witness = check_sector(groups, data, 9)
    assert len(witness.faults) == 4
    assert witness.output.bit_count() == 5


def test_two_individually_benign_primary_blocks_can_complete_a_logical():
    data = DataErrors(repetition_checks(12), np.eye(12, dtype=np.uint8)[:1])
    left, right = [reduce(xor, cols) for cols in (data.by_qubit[:3], data.by_qubit[3:6])]
    assert check_sector({0: {left}}, data, 9) is None
    assert check_sector({0: {right}}, data, 9) is None
    witness = check_sector({0: {left, right}}, data, 9)
    assert len(witness.faults) == 2 and witness.logical_difference == 1
    support = data.representative(witness.output ^ (1 << data.nchecks), 6)
    assert support == list(range(6, 12))
