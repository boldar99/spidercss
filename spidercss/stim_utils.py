from __future__ import annotations

from collections import defaultdict
from typing import Literal, TYPE_CHECKING

import pyzx as zx
import stim

from spidercss.utils import flatten


TWO_QUBIT_GATES = {"CX", "CNOT", "CZ", "SWAP", "CY", "XCZ", "YCX"}
Z_MEASUREMENTS = {"MR", "M", "MZ"}
X_MEASUREMENTS = {"MX"}
Z_INITIALIZATIONS = {"MR", "R"}
X_INITIALIZATIONS = {"RX"}
SPECIAL_GATES = {"DETECTOR", "OBSERVABLE_INCLUDE", "SHIFT_COORDS", "QUBIT_COORDS", "TICK"}


def qasm_str_to_stim_circuit(qasm_str: str) -> stim.Circuit:
    # These are optional interoperability dependencies.  Importing them lazily
    # keeps the core Stim scheduling utilities usable without stimcirq/cirq.
    import stimcirq
    from cirq.contrib.qasm_import import circuit_from_qasm

    cirq_circuit = circuit_from_qasm(qasm_str)
    return stimcirq.cirq_circuit_to_stim_circuit(cirq_circuit)


def stim_to_pyzx(stim_circuit: stim.Circuit, n_data: int) -> zx.Graph:
    circ = zx.Circuit(n_data)

    for op, targets, _ in stim_circuit.flattened_operations():
        if op in ("R", "RX"):
            for t in targets:
                if t < n_data:
                    continue
                if op == "R":
                    circ.add_gate("InitAncilla", label=t, state="0")
                elif op == "RX":
                    circ.add_gate("InitAncilla", label=t, state="+")

        elif op == "CX":
            for i in range(0, len(targets), 2):
                c, n = targets[i], targets[i + 1]
                circ.add_gate("CNOT", c, n)

        elif op == "H":
            for t in targets:
                circ.add_gate("H", t)

        elif op in ("M", "MX", "MR"):
            for t in targets:
                if op in ("M", "MR"):
                    circ.add_gate("PostSelect", label=t, state="0")
                elif op == "MX":
                    circ.add_gate("PostSelect", label=t, state="+")

    return circ.to_graph()


def explode_circuit(circuit: stim.Circuit) -> list[stim.CircuitInstruction]:
    """
    Decomposes a circuit into a list of atomic instructions.
    E.g., 'CX 0 1 2 3' becomes ['CX 0 1', 'CX 2 3'].
    This allows injecting faults *between* gates that were originally grouped.
    """
    atomized_ops = []

    for op in circuit.flattened():
        # Handle 2-Qubit Gates (Target pairs)
        if op.name in TWO_QUBIT_GATES:
            targets = op.targets_copy()
            # Iterate in steps of 2
            for k in range(0, len(targets), 2):
                atomized_ops.append(
                    stim.CircuitInstruction(op.name, targets[k:k + 2], op.gate_args_copy())
                )

        # Handle Annotations (Don't split, just keep)
        elif op.name in SPECIAL_GATES:
            atomized_ops.append(op)

        # Handle 1-Qubit Gates & Measurements (Single targets)
        else:
            # e.g. H, X, Z, M, R, MR
            targets = op.targets_copy()
            for t in targets:
                atomized_ops.append(
                    stim.CircuitInstruction(op.name, [t], op.gate_args_copy())
                )

    return atomized_ops


def steane_se_from_stim_state_prep(circ: stim.Circuit, se_basis: Literal["X"] | Literal["Z"], n: int, offset = 0) -> stim.Circuit:
    ret = stim.Circuit()
    for op in circ:
        targets = [stim.GateTarget(t.value + n + offset) for t in op.targets_copy()]
        new_op = stim.CircuitInstruction(op.name, targets, op.gate_args_copy())
        ret.append(new_op)
    if se_basis == "Z":
        ret.append("CX", flatten(zip(range(n + offset, 2 * n + offset), range(n))))
        ret.append("MX", range(n + offset, 2 * n + offset))
    elif se_basis == "X":
        ret.append("CX", flatten(zip(range(n), range(n + offset, 2 * n + offset))))
        ret.append("M", range(n + offset, 2 * n + offset))
    else:
        raise Exception("Unknown se_basis: {}".format(se_basis))

    return ret


def _get_target_values(targets: list[stim.GateTarget]) -> list[int]:
    """Safely extracts integer indices from Stim GateTargets, ignoring records."""
    return [t.value for t in targets if t.is_qubit_target]


def _expand_stim_operation_list(operations: list[tuple[str, list[stim.GateTarget | int]]]):
    stim_operations = []
    for op_name, targets in operations:
        if isinstance(targets, stim.GateTarget):
            t_vals = _get_target_values(targets)
        else:
            t_vals = targets
        if not targets:
            continue

        if op_name in TWO_QUBIT_GATES:
            for i in range(0, len(t_vals), 2):
                stim_operations.append((op_name, [t_vals[i], t_vals[i + 1]]))
        elif op_name in SPECIAL_GATES:
            stim_operations.append((op_name, t_vals))
        else:
            for t in t_vals:
                stim_operations.append((op_name, [t]))
    return stim_operations


def _layer_circuit_ops(operations: list[tuple[str, list[int]]], num_qubits: int, one_cnot_per_layer: bool = False):
    all_qubits = range(num_qubits)
    next_free_layer = {q: 0 for q in all_qubits}
    asap_layers = defaultdict(list)
    meas_id = 0
    cx_layers = set()

    # --- PASS 1: ASAP Forward Layering ---
    for op_name, targets in operations:
        last_layer = max((next_free_layer[i] for i in targets), default=0)

        if one_cnot_per_layer and op_name in TWO_QUBIT_GATES:
            while last_layer in cx_layers:
                last_layer += 1
            cx_layers.add(last_layer)

        if op_name in ("M", "MX"):
            asap_layers[last_layer].append(((op_name, meas_id), targets))
            meas_id += 1
        else:
            asap_layers[last_layer].append((op_name, targets))

        for i in targets:
            next_free_layer[i] = last_layer + 1

    max_layer = max(asap_layers.keys(), default=-1)
    if max_layer == -1:
        return []

    layers = [asap_layers[i] for i in range(max_layer + 1)]

    # --- PASS 2: ALAP Backward Reset Shifting ---
    next_required = {q: len(layers) for q in all_qubits}

    for i in range(len(layers) - 1, -1, -1):
        current_layer_ops = layers[i]
        kept_ops = []

        for item in current_layer_ops:
            # Handle tuple unpacking for tagged measurements
            is_tagged_meas = isinstance(item[0], tuple)
            op_name = item[0][0] if is_tagged_meas else item[0]
            targets = item[1]

            if op_name in {"R", "RX"}:
                for t in targets:
                    target_layer = next_required[t] - 1
                    if target_layer > i:
                        layers[target_layer].append((op_name, [t]))
                    else:
                        kept_ops.append((op_name, [t]))
            else:
                kept_ops.append(item)
                for t in targets:
                    next_required[t] = i

        layers[i] = kept_ops

    return [layer for layer in layers if layer]


def layered_ops_to_noisy_stim_circuit(
    layered_ops: list[list[tuple]],
    num_qubits: int,
    p_1: float,
    p_2: float,
    p_init: float,
    p_meas: float,
    p_mem: float
) -> tuple[stim.Circuit, dict[int, int]]:
    
    measurement_mapping = {}
    meas_id = 0
    circuit_str_lines = []

    def append_gate(name, t_list, p=0.0):
        if not t_list: return
        t_str = " ".join(map(str, t_list))
        if p > 0:
            circuit_str_lines.append(f"{name}({p}) {t_str}")
        else:
            circuit_str_lines.append(f"{name} {t_str}")

    for i, ops in enumerate(layered_ops):
        used_qubits = set()

        for item in ops:
            is_tagged_meas = isinstance(item[0], tuple)
            op_name = item[0][0] if is_tagged_meas else item[0]
            targets = item[1]

            used_qubits.update(targets)

            if is_tagged_meas:
                _, og_meas_id = item[0]
                measurement_mapping[meas_id] = og_meas_id
                meas_id += 1

            if op_name in Z_MEASUREMENTS and p_meas > 0:
                append_gate("X_ERROR", targets, p_meas)
            elif op_name in X_MEASUREMENTS and p_meas > 0:
                append_gate("Z_ERROR", targets, p_meas)

            append_gate(op_name, targets)

            if (op_name in X_INITIALIZATIONS or op_name in Z_INITIALIZATIONS) and p_init > 0:
                append_gate("DEPOLARIZE1", targets, p_init)
            elif op_name in TWO_QUBIT_GATES and p_2 > 0:
                append_gate("DEPOLARIZE2", targets, p_2)
            elif op_name not in SPECIAL_GATES and p_1 > 0:
                append_gate("DEPOLARIZE1", targets, p_1)

        if i != len(layered_ops) - 1 and p_mem > 0:
            unused_qubits = [q for q in range(num_qubits) if q not in used_qubits]
            if unused_qubits:
                append_gate("DEPOLARIZE1", unused_qubits, p_mem)

        circuit_str_lines.append("TICK")

    circuit_str = "\n".join(circuit_str_lines)
    return stim.Circuit(circuit_str), measurement_mapping


def make_stim_circ_noisy(circ: stim.Circuit, p: float, one_cnot_per_layer: bool=False, *,
                         p_mem: float | None = None) -> tuple[stim.Circuit, dict[int, int]]:
    """Apply operation noise at p and idle noise at p_mem (paper default p/100)."""
    if p_mem is None:
        p_mem = p / 100
    if not (0 <= p <= 1 and 0 <= p_mem <= 1):
        raise ValueError("Noise probabilities must be in [0, 1].")
    operations = [(op, targets) for (op, targets, _) in circ.flattened_operations() if op != "DETECTOR"]

    expanded_ops = _expand_stim_operation_list(operations)
    layered_ops = _layer_circuit_ops(expanded_ops, circ.num_qubits, one_cnot_per_layer=one_cnot_per_layer)

    noisy_circ, mm = layered_ops_to_noisy_stim_circuit(
        layered_ops=layered_ops,
        num_qubits=circ.num_qubits,
        p_1=p,
        p_2=p,
        p_init=p,
        p_meas=p,
        p_mem=p_mem
    )
    return noisy_circ, mm



def get_circuit_depth(circ: stim.Circuit) -> int:
    """Returns the strict ASAP depth of the circuit."""
    operations = [(op, targets) for (op, targets, _) in circ.flattened_operations() if op not in SPECIAL_GATES]
    expanded_ops = _expand_stim_operation_list(operations)
    layered_ops = _layer_circuit_ops(expanded_ops, circ.num_qubits)
    return len(layered_ops)


def get_cnot_depth(circ: stim.Circuit) -> int:
    """Returns ASAP two-qubit depth while preserving the circuit's CNOT order."""
    next_free_layer: dict[int, int] = {}
    max_layer = -1
    for operation in circ.flattened():
        if operation.name not in TWO_QUBIT_GATES:
            continue
        targets = operation.targets_copy()
        for index in range(0, len(targets), 2):
            pair = targets[index:index + 2]
            # Classical feedback such as CX rec[-1] q is not a physical
            # two-qubit gate and does not occupy a CNOT layer.
            if len(pair) != 2 or not all(target.is_qubit_target for target in pair):
                continue
            q1, q2 = pair[0].value, pair[1].value
            layer = max(next_free_layer.get(q1, 0), next_free_layer.get(q2, 0))
            next_free_layer[q1] = layer + 1
            next_free_layer[q2] = layer + 1
            max_layer = max(max_layer, layer)
    return max_layer + 1

def get_circuit_width_per_timestep(circ: stim.Circuit) -> list[int]:
    """Returns the strict ASAP depth of the circuit."""
    operations = [(op, targets) for (op, targets, _) in circ.flattened_operations() if op not in SPECIAL_GATES]
    expanded_ops = _expand_stim_operation_list(operations)
    layered_ops = _layer_circuit_ops(expanded_ops, circ.num_qubits)
    return [len(ops) for ops in layered_ops]


def get_num_cnots(circ: stim.Circuit) -> int:
    raw_cnots = [l for (name, l, _) in circ.flattened_operations() if name in ("CX", "CNOT")]
    cnots = [(ops[i], ops[i + 1]) for ops in raw_cnots for i in range(0, len(ops), 2)]
    return len(cnots)


def get_num_measurements(circ: stim.Circuit) -> int:
    return sum(
        len(l) for (name, l, _) in circ.flattened_operations() if name in Z_MEASUREMENTS or name in X_MEASUREMENTS
    )


def get_spacetime_volume(circ: stim.Circuit) -> int:
    """Calculates the sum of active ticks for all qubits across the circuit."""
    return get_circuit_depth(circ) * circ.num_qubits

def remove_FAO_data_measurements(circ: stim.Circuit, n: int) -> stim.Circuit:
    ops = explode_circuit(circ)
    stim_str = ""
    for o in ops:
        targets = [t.value for t in o.targets_copy()]
        is_meas = o.name == "M"
        is_data = len(targets) == 1 and targets[0] >= circ.num_qubits - n
        if not (is_meas and is_data) and o.name != "QUBIT_COORDS":
            stim_str += str(o) + "\n"
    return stim.Circuit(stim_str)

def permute_qubits(circ, qubit_to_qubit_mapping: dict[int, int]) -> stim.Circuit:
    new_circ = stim.Circuit()
    for op in circ:
        new_targets = []
        for t in op.targets_copy():
            if t.is_qubit_target:
                new_targets.append(qubit_to_qubit_mapping.get(t.value, t.value))
            else:
                new_targets.append(t)
        new_circ.append(op.name, new_targets, op.gate_args_copy())
    return new_circ
import stim

def fix_FAO_flags(circ: stim.Circuit, num_ancillas: int) -> stim.Circuit:
    first_cx_control = {}
    
    # 1. Identify Z-type ancillas
    for inst in circ:
        if inst.name == 'CX':
            targets = [t.value for t in inst.targets_copy() if t.is_qubit_target]
            for i in range(0, len(targets), 2):
                c_q = targets[i]
                t_q = targets[i+1]
                if c_q < num_ancillas and c_q not in first_cx_control:
                    first_cx_control[c_q] = True
                if t_q < num_ancillas and t_q not in first_cx_control:
                    first_cx_control[t_q] = False
                    
    z_ancillas = set(q for q, is_ctrl in first_cx_control.items() if not is_ctrl)
    
    # 2. Rebuild circuit, stripping H gates from Z-type ancillas if they are right before an M gate
    fixed_circ = stim.Circuit()
    insts = list(circ)
    
    for i, inst in enumerate(insts):
        if inst.name == 'H':
            new_targets = []
            for t in inst.targets_copy():
                if not t.is_qubit_target:
                    continue
                q = t.value
                
                if q in z_ancillas:
                    # Check if the next instruction involving this qubit is M
                    is_right_before_m = False
                    for j in range(i+1, len(insts)):
                        next_inst = insts[j]
                        if any(nt.is_qubit_target and nt.value == q for nt in next_inst.targets_copy()):
                            if next_inst.name in ('M', 'MZ', 'MX'):
                                is_right_before_m = True
                            break
                    if is_right_before_m:
                        continue # Skip appending this target, i.e., remove H gate
                
                new_targets.append(t)
                
            if new_targets:
                fixed_circ.append('H', new_targets)
                
        else:
            fixed_circ.append(inst.name, inst.targets_copy(), inst.gate_args_copy())
            
    return fixed_circ
