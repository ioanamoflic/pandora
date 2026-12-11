import copy

import cirq

from pandora.translation.circuit_to_dag import PandoraWindowedBuilder
from pandora.translation.dag_to_circuit import pandora_to_circuit
from pandora.translation.link import LinkID
from pandora.translation.translator import PandoraGateTranslator
from pandora.util.circuit_util import remove_io_gates


def test_parallel_builders_preserve_circuits_and_use_disjoint_gate_ids():
    q0, q1 = cirq.LineQubit.range(2)
    circuit = cirq.Circuit(cirq.H(q0), cirq.CNOT(q0, q1), cirq.T(q1), cirq.X(q0))
    all_ids = set()
    workers = 12
    for worker in range(workers):
        builder = PandoraWindowedBuilder(
            label=str(worker), window_size=2, id_start=worker, id_step=workers,
        )
        gates = [gate for batch in builder.consume(circuit) for gate in batch]
        gates.extend(builder.finalize())
        ids = {gate.id for gate in gates}
        assert len(ids) == len(gates)
        assert not all_ids.intersection(ids)
        all_ids.update(ids)
        assert all(gate.label == str(worker) for gate in gates)
        for gate in gates:
            for link in (gate.prev_q1, gate.prev_q2, gate.prev_q3,
                         gate.next_q1, gate.next_q2, gate.next_q3):
                if link is not None:
                    assert LinkID.gate_id(link) in ids
        reconstructed = remove_io_gates(pandora_to_circuit(gates))
        # Round trips rename qubits; restore the original line-qubit names.
        reconstructed = reconstructed.transform_qubits(
            dict(zip(sorted(reconstructed.all_qubits()), (q0, q1)))
        )
        cirq.testing.assert_same_circuits(circuit, reconstructed)


def _emitted_copies(builder, circuit):
    """Copy every gate the moment it is emitted, as the database COPY does."""
    gates = []
    for batch in builder.consume(circuit):
        gates.extend(copy.copy(gate) for gate in batch)
    gates.extend(copy.copy(gate) for gate in builder.finalize())
    return gates


def test_gates_are_complete_when_emitted_including_three_qubit_gates():
    q = cirq.LineQubit.range(4)
    circuit = cirq.Circuit(
        cirq.H(q[0]),
        cirq.CCX(q[0], q[1], q[2]),
        cirq.T(q[3]),
        cirq.CSWAP(q[3], q[0], q[1]),
        cirq.CX(q[2], q[3]),
        cirq.X(q[1]),
        cirq.CCX(q[1], q[2], q[3]),
        cirq.H(q[2]),
    )
    builder = PandoraWindowedBuilder(label="0", window_size=2)
    gates = _emitted_copies(builder, circuit)

    by_id = {gate.id: gate for gate in gates}
    assert len(by_id) == len(gates)
    out_type = PandoraGateTranslator.Out.value
    for gate in gates:
        prevs = [gate.prev_q1, gate.prev_q2, gate.prev_q3]
        nexts = [gate.next_q1, gate.next_q2, gate.next_q3]
        if gate.type == out_type:
            continue
        # As written: one outgoing link per qubit (In gates have one qubit) ...
        ports = max(1, sum(link is not None for link in prevs))
        assert all(link is not None for link in nexts[:ports]), gate.to_tuple()
        # ... and each neighbour links back to this gate and port.
        for port, link in enumerate(nexts[:ports]):
            neighbour = by_id[LinkID.gate_id(link)]
            back = getattr(neighbour, f"prev_q{LinkID.port(link) + 1}")
            assert back == LinkID.encode(gate.id, port, gate.type)
    assert builder.gates == {} and builder.open_ports == {}


def test_builder_memory_does_not_grow_with_circuit_length():
    q = cirq.LineQubit.range(3)
    layer = [cirq.H(q[0]), cirq.CCX(q[0], q[1], q[2]), cirq.CX(q[2], q[0]), cirq.T(q[1])]
    builder = PandoraWindowedBuilder(label="0", window_size=16)
    held = []
    emitted = 0
    for _ in range(500):
        for batch in builder.consume(layer):
            emitted += len(batch)
        held.append(len(builder.gates))
    emitted += len(builder.finalize())
    # Only the latest gate per qubit is kept, never the history.
    assert max(held) <= len(q)
    assert emitted == 500 * len(layer) + 2 * len(q)  # + one In and one Out per qubit
