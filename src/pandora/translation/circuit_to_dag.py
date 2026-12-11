from typing import Iterator, Union, Iterable

import cirq
import qiskit

from pandora.exceptions.exceptions import (
    WindowSizeError,
    WrongPandoraBuilderInput,
)
from pandora.translation.cirq_translator import CirqToPandoraTranslator
from pandora.translation.qiskit_translator import QiskitToPandoraTranslator

from pandora.translation.translator import (
    PandoraGateTranslator,
    MAX_QUBITS_PER_GATE,
)

from pandora.translation.gates import PandoraGate
from pandora.translation.link import LinkID


class PandoraWindowedBuilder:
    """
    Single builder that supports:
        - full circuits
        - op lists
        - streaming batches

    It maintains state across calls and can emit gates in windows.

    A gate is emitted exactly once, when it is complete: every one of its
    outgoing ports (one per qubit) has its next link set. Emitted gates are
    dropped from memory, so the builder only holds gates that are still the
    latest gate on some qubit; its memory does not grow with circuit size.
    """

    def __init__(
        self,
        label=None,
        window_size: int = 1000,
        id_start: int = 0,
        id_step: int = 1,
    ):
        if window_size <= 1:
            raise WindowSizeError
        if id_start < 0 or id_step < 1:
            raise ValueError("id_start must be nonnegative and id_step must be positive")

        self.label = label
        self.window_size = window_size

        # Parallel builders use disjoint residue classes to avoid primary-key
        # collisions while retaining the existing gate/link representation.
        self.last_id = id_start
        self.id_step = id_step
        # Gates whose outgoing links are not all set yet, and how many are open.
        self.gates: dict[int, PandoraGate] = {}
        self.open_ports: dict[int, int] = {}
        self.latest = {}

        self.buffer: list[PandoraGate] = []

        self.meas_key_dict = {}
        self.translator = None

    def consume(
        self,
        data: Union[qiskit.QuantumCircuit, cirq.Circuit, Iterable],
    ) -> Iterator[list[PandoraGate]]:
        ops = self._normalize_input(data)

        for op in ops:
            self._process(op)

            if len(self.buffer) >= self.window_size:
                yield self._flush()

    def finalize(self) -> list[PandoraGate]:
        self._append_out_gates()
        return self._flush()

    def _normalize_input(
        self,
        data: Union[qiskit.QuantumCircuit, cirq.Circuit, Iterable],
    ) -> Iterable:
        if isinstance(data, cirq.Circuit):
            self.translator = CirqToPandoraTranslator()
            return data.all_operations()

        if isinstance(data, qiskit.QuantumCircuit):
            self.translator = QiskitToPandoraTranslator()
            return data.data

        if isinstance(data, Iterable):
            self.translator = CirqToPandoraTranslator()
            return data

        raise WrongPandoraBuilderInput

    @staticmethod
    def _get_qubits(op) -> tuple:
        return tuple(op.qubits)  # same for cirq and qiskit

    def _process(self, op) -> None:
        self._ensure_inputs(op)
        gate = self.translator.translate(op, label=self.label)

        gate_id = self._new_id()
        gate.id = gate_id

        self._set_prev(gate, op)
        self._set_next(gate, op, gate_id)

        n_ports = len(self._get_qubits(op))
        if n_ports == 0:
            # Gates without qubits (e.g. a global phase) never get links and,
            # as before, are not emitted.
            return
        self.gates[gate_id] = gate
        self.open_ports[gate_id] = n_ports

    def _ensure_inputs(self, op) -> None:
        for q in self._get_qubits(op):
            if q in self.latest:
                continue

            gid = self._new_id()
            in_type = PandoraGateTranslator.In.value

            self.gates[gid] = PandoraGate(
                gate_id=gid,
                gate_code=in_type,
                label=self.label,
            )
            self.open_ports[gid] = 1

            self.latest[q] = LinkID.encode(gid, 0, in_type)

    def _link_next(self, prev_link, new_link) -> None:
        """Set one outgoing link of the gate behind prev_link.

        When that was its last open port, the gate is complete: emit it and
        forget it (nothing can look it up again, because it is no longer the
        latest gate on any qubit).
        """
        prev_id = LinkID.gate_id(prev_link)
        prev_port = LinkID.port(prev_link)
        prev_gate = self.gates[prev_id]
        setattr(prev_gate, f"next_q{prev_port + 1}", new_link)

        self.open_ports[prev_id] -= 1
        if self.open_ports[prev_id] == 0:
            del self.open_ports[prev_id]
            del self.gates[prev_id]
            self.buffer.append(prev_gate)

    def _set_prev(self, gate: PandoraGate, op) -> None:
        prev = [self.latest[q] for q in self._get_qubits(op)]

        while len(prev) < MAX_QUBITS_PER_GATE:
            prev.append(None)

        gate.prev_q1, gate.prev_q2, gate.prev_q3 = prev

    def _set_next(self, gate: PandoraGate, op, gate_id: int) -> None:
        for idx, q in enumerate(self._get_qubits(op)):
            self._link_next(self.latest[q], LinkID.encode(gate_id, idx, gate.type))
            self.latest[q] = LinkID.encode(gate_id, idx, gate.type)

    def _append_out_gates(self) -> None:
        for _, last_link in self.latest.items():
            gid = self._new_id()
            out_type = PandoraGateTranslator.Out.value

            out_gate = PandoraGate(
                gate_id=gid,
                gate_code=out_type,
                label=self.label,
            )

            self._link_next(last_link, LinkID.encode(gid, 0, out_type))

            # Out gates have no outgoing ports: complete as soon as linked.
            out_gate.prev_q1 = last_link
            self.buffer.append(out_gate)

        self.latest = {}

    def _flush(self) -> list[PandoraGate]:
        out = self.buffer
        self.buffer = []
        return out

    def _new_id(self) -> int:
        gid = self.last_id
        self.last_id += self.id_step
        return gid
