"""Build this campaign's matrix.

Writes `targeted_screen.csv` (see `build_targeted_screen`) and
`hardware_runs.csv`, the ibm_phoenix repeats of its fake_berlin rows (see
`build_hardware_runs`), and can generate a stage-3 QESEM refinement
arm on demand for any converged run from it.

Everything in this file is a choice this campaign made -- its molecules,
axes, shots, optimizer settings and budget multiplier. The reusable
machinery it builds on lives in utils/: circuit naming and building
(_ansatz_builders), tn-vqe's optimizer cost model (_optimizer_budget) and
CSV helpers (_matrix_io).

Requires: nothing beyond the standard library.  (`importlib.metadata`
reads the installed Qiskit *distribution metadata* for the
`Qiskit_Version` column without importing Qiskit itself.)  An
ExcitationSolve row whose frequency sets are not yet in
`excitationsolve_frequencies.json` needs Qiskit to measure them, and a
TN-VQE one tn-vqe importable as well (`PYTHONPATH=src:../cebule-tn_vqe/src`).

An earlier revision of this campaign ran a full factorial (`stage 0`),
screened a subset of it on hardware (`stage 1`) and swept the survivors
deeper (`stage 2`) before this file existed; those stages, their CSVs
and the plain (non-spin-block) `mol_map` data they used have been
retired along with the code that generated them. Stage 3 (QESEM
refinement) survives because it refines whatever converged run it is
pointed at, not specifically a stage-2 one.

Run:
    PYTHONPATH=src python campaigns/ibm_tn-vqe_qesem/build_matrix.py --stage targeted
    PYTHONPATH=src python campaigns/ibm_tn-vqe_qesem/build_matrix.py --stage hardware
    PYTHONPATH=src python campaigns/ibm_tn-vqe_qesem/build_matrix.py --stage 3 \\
        --from campaigns/ibm_tn-vqe_qesem/targeted_screen.csv \\
        --refine 17=results/converged/case_17.json --precision 0.0016
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "utils"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

# _ansatz_builders defers every quantum-SDK import into the function that
# needs one, so naming a circuit costs this module no dependency it did
# not already have.
import campaign
from _ansatz_builders import SUPPLIED_ANSATZE, qasm_stem
from _ansatz_builders import circuit_parameter_count as built_parameter_count
from _excitationsolve_frequencies import opt_options as excitationsolve_options
from _excitationsolve_frequencies import sweep_evals as excitationsolve_sweep_evals
from _matrix_io import (
    assign_case_ids,
    dedupe_rows,
    pinned_circuit,
    pinned_parameter_count,
    qiskit_version,
)
from _matrix_io import write_csv as _write_csv
from _optimizer_budget import (
    evals_per_iteration,
    evaluation_budget,
    fixed_evals,
    iteration_budget,
)

from qpubench.hamiltonian_sources.mol_map import count_qubits, is_confirmed
from qpubench.schemas.mirrors.mqsdk_cebule import TNAnsatz, tn_theta_parameter_count

_CAMPAIGN_DIR = campaign.DIR
_REPO_ROOT = _CAMPAIGN_DIR.parents[1]
_TARGETED_PATH = campaign.CSV
_STAGE3_PATH = _CAMPAIGN_DIR / "stage3_qesem_refinement.csv"
_HARDWARE_PATH = campaign.HARDWARE_CSV
_QASM_DIR = campaign.QASM_DIR
SIMULATION_INFEASIBLE = campaign.SIMULATION_INFEASIBLE


# --- Molecules ------------------------------------------------------------
#
# All three are neutral closed-shell singlets, so n_alpha = n_beta =
# num_electrons / 2 throughout.

class Molecule:
    def __init__(self, name: str, num_electrons: int, core_orbitals: int,
                 valence_cas: tuple[int, int] | None, geometry: str) -> None:
        self.name = name
        self.num_electrons = num_electrons
        self.core_orbitals = core_orbitals      # frozen in `valence_cas`
        # (active electrons, active orbitals), or None for a molecule whose
        # stage-1 rows carry NO active-space restriction at all.
        self.valence_cas = valence_cas
        # Experimental equilibrium geometry, in Angstrom, written into
        # every row so a reader never has to guess which one was meant.
        self.geometry = geometry


# Experimental equilibrium geometries, in Angstrom.  Stage 1 screens
# discrete factors at a single fixed geometry, so the value matters less
# than its being stated: an energy is only comparable against a classical
# reference computed at the same nuclear positions.
#
#   H2   r_e = 0.74144            Huber & Herzberg, via NIST CCCBDB
#   H2O  r_e = 0.9572, 104.52 deg Benedict, Gailar & Plyler (1956)
#
# H2O's hydrogens sit in the yz-plane with the oxygen at the origin, so
# y = r sin(theta/2) and z = r cos(theta/2) reproduce that bond length
# and angle exactly.
GEOMETRIES = {
    "H2":  "H 0 0 0; H 0 0 0.74144",
    "H2O": "O 0 0 0; H 0 0.75695 0.58588; H 0 -0.75695 0.58588",
}

MOLECULES = [
    # H2 runs UNRESTRICTED: 2 electrons in every orbital the basis
    # provides.  There is no core to freeze and no correlation to leave
    # out, so a restriction here would only be a cost dodge -- and it was
    # a screen-destroying one, because a fixed CAS(2,2) is the same two
    # orbitals in every basis, which is precisely the factor stage 1 is
    # screening.  The price is that H2's qubit count follows the basis.
    Molecule("H2",  num_electrons=2,  core_orbitals=0, valence_cas=None,
             geometry=GEOMETRIES["H2"]),
    # H2O: freeze O 1s and take CAS(4,4).  The standard water valence
    # space is CAS(8,6), and that is what an earlier revision screened,
    # but measurement cost grows as roughly the cube of the qubit count:
    # CAS(4,4) is 8 Jordan-Wigner qubits against CAS(8,6)'s 12, which is
    # what makes the row affordable.  It is a screening space, not a
    # converged-chemistry one, and it remains PROVISIONAL -- how far to
    # restrict this molecule is an open campaign decision awaiting expert
    # input.  Only H2's answer is settled.
    Molecule("H2O", num_electrons=10, core_orbitals=1, valence_cas=(4, 4),
             geometry=GEOMETRIES["H2O"]),
]

# Li2 is not screened.  At any fixed valence CAS it is the same small
# active space in every basis, so its rows repeated one Hamiltonian seven
# times and told the basis-set screen nothing; H2, which carries no
# restriction, is where a basis difference is actually visible.  Dropping
# it also removes the molecule whose active space would have needed its
# own decision.

# Spatial orbital count per (molecule, basis) -- i.e. half the
# Jordan-Wigner qubit count of the full space.  Cross-checked against
# real `pyscf.gto.M(...).nao` values; see tests/test_basis_sets.py and
# tests/test_qvszp.py.
N_SPATIAL_ORBITALS = {
    "H2":  {"sto-3g": 2,  "6-31g": 4,  "cc-pvdz": 10, "cc-pvtz": 28,
            "def2-svp": 10, "def2-tzvp": 12, "qvSZP": 8},
    "H2O": {"sto-3g": 7,  "6-31g": 13, "cc-pvdz": 24, "cc-pvtz": 58,
            "def2-svp": 24, "def2-tzvp": 43, "qvSZP": 17},
}

# targeted_screen.csv only ever runs 6-31g; the rest of this list stays
# only to feed BASIS_SOURCE below.
#
# Why 6-31g and qvSZP, historically, were the two this campaign screened.
# They are the two ENDS of the basis axis, not two points
# along it: 6-31g is a fixed Pople split-valence set, qvSZP is Grimme's
# charge-adaptive one whose exponents depend on the molecular environment,
# and it is the campaign's only non-Basis-Set-Exchange basis.  A
# difference between them is the largest difference the axis can show, so
# two points buy most of what four would.
#
# def2-SVP is deliberately absent: it gives the same orbital count as
# cc-pVDZ for both molecules (10 and 24 above), so it would have screened
# at the same width, the same E and the same iteration budget, buying a
# second point where the campaign already has one.
#
# sto-3g is absent too, on information rather than cost: 2 measurement
# bases under mol_map and 5 under Jordan-Wigner, which is small enough
# that neither the mapper nor the method comparison has room to show a
# difference.
BASES = ["6-31g", "cc-pvdz", "def2-tzvp", "qvSZP"]
BASIS_SOURCE = {b: "basis_set_exchange" for b in BASES} | {"qvSZP": "grimme_qvszp"}

# `MolMap_sb`'s own measurement method is extended onto this at
# the one remaining call site (`build_targeted_screen`, local to that
# file) rather than here, so this dict stays exactly what it always
# named: which measurement method each of Cebule's two real mappers
# wants.
STAGE1_MEASUREMENT = {"JW": "pauli", "mol_map": "grouped"}

# The device every row runs on -- one named device, not a family and not
# a least-busy selection.  Both sides of the comparison name it, so a VQE
# row and a TN-VQE row differ in method rather than in hardware, and the
# per-row cost estimate transpiles against that device's own calibration,
# which a run-time device choice would leave describing a machine the row
# did not use.
#
# ibm_phoenix: this campaign's QPU time is bought in IBM's us-east data
# centre.  qiskit-ibm-runtime ships no snapshot of it, so the noisy runs
# that precede hardware use `fake_berlin`, the snapshot of ibm_berlin, a
# Nighthawk r1 against Phoenix's r2 and the closest device that has one.
#
# It reaches the two stacks by different routes: TNQCOptInput.backend on
# TN rows, IBMAdapter(backend_name=...) on VQE rows.
BACKEND_PLATFORM_TN = "ibm_phoenix"    # TNQCOptInput.backend
BACKEND_PLATFORM_VQE = "ibm_phoenix"   # IBMAdapter(backend_name=...)
# Its stand-in snapshot, for the noisy-simulator rows that precede hardware.
NOISY_SIMULATOR = "fake_berlin"
# ibm_aachen's snapshot: the alternative device, whose 250 us rep_delay makes
# a shot about sixteen times cheaper than on Berlin.
NOISY_SIMULATOR_AACHEN = "fake_aachen"
NOISY_SIMULATORS = (NOISY_SIMULATOR, NOISY_SIMULATOR_AACHEN)
# ExcitationSolve sweeps on a noisy-simulator row. ExcitationSolve stops
# improving by its third sweep, and a noisy evaluation costs far more than
# a noiseless one, so these rows stop at twice that rather than spending
# the full budget; Quantum_Eval_Budget records what the cap spends.
NOISY_EXCITATIONSOLVE_SWEEPS = 6

# The single TN-VQE point stage 1 runs, mid-range in both directions --
# enough to tell whether TN-VQE helps for a given basis without paying
# for the full 28-point sweep.
#
# The family is `givens`, not the old `full` (= rotation_3param).  Both
# rotation_* families are NON-ENTANGLING: a network built from either
# factorises across the two wires of every M gate, so U(theta) only
# rotates each qubit's local basis.  Screening on one of those would
# never exercise the case the method exists for.  `givens` entangles,
# conserves particle number, and is the only family with a fast path in
# the implementation (_orbital_pauli_terms routes it through
# OrbitalRotationHamiltonian at O(N^5) instead of contracting the network
# at 2^n cost), so it is also the family whose stage-1 timings resemble
# stage 2's.  Switching costs nothing: the family changes U(theta), not
# the circuit, so every per-row QPU estimate is unaffected.
STAGE1_TN_REFERENCE = {
    "layers_network": 2, "ansatz_reps": 2, "tn_ansatz": TNAnsatz.GIVENS,
}

# Stage 2's full sweep, matching the reference paper (arXiv:2402.12105).
# The circuit side of that sweep is a repetition count of the row's own
# ansatz, so it is recorded in Ansatz_Reps -- the column every method
# has -- rather than in a TN-only column.  There is no separate
# TN_Layers_Circuit: the circuit is the pinned QASM file, and its
# repetitions are a property of that file rather than of the method
# running it.  A column populated only on TN-VQE rows read as though the
# two methods ran different circuits, which is exactly what this campaign
# is built not to do.
TN_LAYERS_NETWORK = [0, 1, 2, 3]
CIRCUIT_REPS = [1, 2, 3, 4]

OPTIMIZER = "COBYLA"

# --- The optimizer axis (stage 0) -----------------------------------------
#
# Three optimizers, all reached through TNQCOptInput.opt_method.  Stage 1
# runs COBYLA alone, because the optimizer is a question about the
# classical half of the loop and a simulator answers it for nothing.
#
#   COBYLA          derivative-free trust region, scipy.  The campaign's
#                   incumbent and the value every committed cost estimate
#                   was made under.
#   SPSA            stochastic two-point gradient estimate: two
#                   evaluations per step whatever n is, which is the
#                   property that matters here -- its per-step cost does
#                   NOT grow with the parameter count, so it is the one
#                   candidate whose QPU cost per step is flat across the
#                   width axis the campaign varies.
#   ExcitationSolve reconstructs the energy's exact dependence on one
#                   parameter (a low-order trigonometric polynomial, for
#                   the Pauli-rotation and excitation gates all four
#                   ansaetze are built from) and jumps to that
#                   parameter's global minimum, rather than stepping
#                   toward it.  Its evaluations therefore buy exact
#                   coordinate minima instead of descent steps.
#
# All three are given THE SAME EVALUATION BUDGET, not a budget tuned per
# optimizer.  The budget is what the QPU is billed for -- E measurement
# circuits per evaluation, at 11.0 + 1.125E seconds -- so holding it fixed
# is what makes the axis a fair comparison: the observable is descent per
# evaluation, which is descent per QPU-second, which is the thing the
# campaign is choosing between.  A per-optimizer budget would compare
# three different purchases.
#
# The consequence is that each optimizer spends the same budget its own
# way, and that is a recorded property rather than a defect:
#
#   COBYLA           n+1 simplex points, then descent steps.
#   SPSA             floor(budget/2) steps, at two evaluations each.
#   ExcitationSolve  reconstruction costs a fixed number of evaluations
#                    per parameter, so a budget of ~1.3n does not complete
#                    one full sweep over n parameters.  Stage 0 is where
#                    that is measured rather than assumed; if it turns out
#                    to need a full sweep to say anything, the finding is
#                    that ExcitationSolve is not affordable at stage 1's
#                    multiplier, which is itself a result.
#
# All three names are confirmed against Cebule's dispatch.  COBYLA is
# scipy's; SPSA and ExcitationSolve are Cebule's own additions and do not
# go through scipy.optimize.minimize.  ExcitationSolve's match is
# agnostic to capitalisation and to an underscore between the words, so
# "excitation_solve" would serve equally; the spelling here is the one
# that reads as a name.
OPTIMIZERS = ["COBYLA", "SPSA", "ExcitationSolve"]

# Only COBYLA has an upstream budget check (_check_iteration_budget
# rejects n_iterations < varied + 2 for opt_method="COBYLA"), so only
# COBYLA rows are constrained by it; the proportional rule clears it
# everywhere anyway.  See _optimizer_budget.evaluation_budget.
STAGE1_OPTIMIZER = "COBYLA"

# Recorded, not assumed: opt_options goes straight to
# scipy.optimize.minimize's `options`.  Empty is a defensible choice, but
# it has to be a visible one -- for COBYLA, rhobeg changes both
# convergence and the number of cost-function evaluations, i.e. the QPU
# cost of the row.
OPT_OPTIONS = "{}"

# --- ExcitationSolve + UCCSD: a workaround for a bug in tn-vqe ------------
#

# --- SPSA: a smaller step for a steep landscape at a sharp start ---------
#
# tn-vqe's SPSA defaults to target_step=0.1. On UCCSD that step overshoots:
# the perturbed evaluations land far enough from the current point that the
# first step is already worse than the start, and the run never recovers --
# confirmed directly on H2/6-31g/JW (cases 31 and 67, both measurement
# methods): vqe_energy sits close to the FIRST cost_history entry while the
# run's own later evaluations collapse to roughly -0.6, well below the
# reported value.
#
# `c` sets the perturbation used to estimate the gradient. Wide probes
# straddle enough curvature to bias the step; narrow ones let shot noise
# swamp the difference they measure. It is sized for the noise at SHOTS,
# so retune it if SHOTS changes.
#
# Extended to RealAmplitudes and rzryrz (SPSA_TUNED_ANSATZE)
# once the same failure mode showed up on RealAmplitudes/SPSA real results
# (case 25: first cost_history entry already 0.25 Ha above HF, diverges
# from there, never recovers -- unlike UCCSD/SPSA at the same cell, which
# also starts rough but does recover once tuned). The mechanism generalises:
# COBYLA's own early per-parameter simplex probes on these same cells jump
# 0.1-1.4 Ha within 1-2 evaluations regardless of ansatz, so the landscape
# near a SHARP starting configuration -- hf-approx's exact 0/pi rotations
# for the hardware-efficient families, UCCSD's and tUPS's exact reference
# determinant (zero amplitudes) -- is steep rather than flat. tUPS is
# included on that same reasoning, ahead of a real tUPS/SPSA result to
# check it against: PHI_INIT_ZEROS_ANSATZE names UCCSD and tUPS as sharing
# exactly this starting-point shape. Reusing UCCSD's own found values is
# the same starting hypothesis for a mechanistically similar family, not
# an independently tuned one. Re-run the affected rows and re-tune per
# family if they still misbehave.
SPSA_TARGET_STEP = 0.01
SPSA_C = 0.05
SPSA_TUNED_ANSATZE = {"UCCSD", "RealAmplitudes", "rzryrz", "tUPS"}


# ExcitationSolve's frequency set for each circuit parameter, given to
# tn-vqe in Opt_Options rather than measured by it at run time. Measured on
# a noiseless statevector at the row's own start (_excitationsolve_
# frequencies.py) and cached here, keyed by circuit, Hamiltonian and start;
# a changed circuit hash re-measures it.
EXCITATIONSOLVE_FREQUENCIES_FILE = campaign.DIR / "excitationsolve_frequencies.json"


def excitationsolve_phi_sets(run: dict[str, str]) -> list[list[float]]:
    """The circuit parameters' frequency sets for one row, from the cache or
    measured into it."""
    hamiltonian_file = campaign.hamiltonian_file(run)
    key = f"{pathlib.Path(run['Qasm_Ansatz_File']).stem}|{hamiltonian_file.name}|{run['Phi_Init']}"
    path = EXCITATIONSOLVE_FREQUENCIES_FILE
    cache = json.loads(path.read_text()) if path.exists() else {}
    entry = cache.get(key)
    if entry is None or entry["sha256"] != run["Qasm_Ansatz_SHA256"]:
        import _campaign_runner as runner
        from _excitationsolve_frequencies import frequency_sets, statevector_energy_fn

        h = json.loads(hamiltonian_file.read_text())
        energy = statevector_energy_fn(
            runner.verified_qasm(run), h["h_operators"], h["h_coeff_values"],
        )
        sets = frequency_sets(energy, runner.phi_init(run, campaign))
        entry = {"sha256": run["Qasm_Ansatz_SHA256"], "sets": [list(s) for s in sets]}
        cache[key] = entry
        path.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    return entry["sets"]


# The network parameters' sets where a row names one shared circuit set: tn-vqe
# then takes theta's from the Givens gate rather than measuring them. On a
# mol_map register one angle rotates the alpha and beta orbitals together.
GIVENS_THETA_FREQUENCIES = {"JW": [1.0, 2.0], "MolMap_sb": [1.0, 2.0, 3.0, 4.0]}


def excitationsolve_theta_sets(run: dict[str, str], phi_sets: list[list[float]]) -> list[list[float]]:
    """The network parameters' frequency sets tn-vqe sweeps a TN-VQE row with:
    the gate's where the row names one shared circuit set, otherwise measured
    on a noiseless statevector at the start point with tn-vqe's own scan,
    from the cache or into it."""
    n_theta = int(run["Num_Opt_Params_Theta"])
    if phi_sets and phi_sets[0] and all(s == phi_sets[0] for s in phi_sets):
        return [GIVENS_THETA_FREQUENCIES[run["Mapper"]]] * n_theta

    hamiltonian_file = campaign.hamiltonian_file(run)
    key = (f"theta|{pathlib.Path(run['Qasm_Ansatz_File']).stem}|{hamiltonian_file.name}"
           f"|{run['Phi_Init']}|{run['TN_Ansatz']}|{run['TN_Layers_Network']}")
    path = EXCITATIONSOLVE_FREQUENCIES_FILE
    cache = json.loads(path.read_text()) if path.exists() else {}
    entry = cache.get(key)
    if entry is None or entry["sha256"] != run["Qasm_Ansatz_SHA256"]:
        import _campaign_runner as runner
        import numpy as np
        from _statevector_energy import cebule_operator
        from qiskit import qasm3
        from qiskit.quantum_info import Statevector
        from sweep_energies import _transform
        from tn_vqe.frequency_probe import _verified_frequencies

        circuit = qasm3.loads(runner.verified_qasm(run))
        state = Statevector(circuit.assign_parameters(runner.phi_init(run, campaign)))
        transform = _transform(run, campaign)

        def energy(theta: np.ndarray) -> float:
            labels, coefficients = transform(theta)
            op = cebule_operator(labels, coefficients, circuit.num_qubits)
            return float(state.expectation_value(op).real)

        # tn-vqe's own scan, so the sets are the ones its run will find.
        start = runner.theta_init(run)
        start = np.zeros(n_theta) if start is None else np.asarray(start, dtype=float)
        sets = [_verified_frequencies(energy, start, index, 12, 2)[0]
                for index in range(n_theta)]
        entry = {"sha256": run["Qasm_Ansatz_SHA256"], "sets": [list(s) for s in sets]}
        cache[key] = entry
        path.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    return entry["sets"]


def phi_sweep_evals(optimizer: str, opt_options: str, num_phi: int) -> int | None:
    """An ExcitationSolve row's quantum evaluations per sweep, from the
    frequency sets its Opt_Options name; None for any other optimizer and
    for a row with no phi to sweep."""
    if optimizer != "ExcitationSolve" or not num_phi:
        return None
    return excitationsolve_sweep_evals(opt_options, num_phi)


def _device_shots(ansatz: str) -> int:
    """A hardware row's shots, from DEVICE_SHOTS; fatal for an ansatz never
    measured under device noise, rather than a guess."""
    if ansatz not in DEVICE_SHOTS:
        raise KeyError(f"no device shot count for {ansatz}; add it to DEVICE_SHOTS")
    return DEVICE_SHOTS[ansatz]


def opt_options_for(
    optimizer: str, ansatz: str, num_phi: int, num_theta: int,
    phi_sets: list[list[float]] | None = None, samples: int | None = None,
) -> str:
    """`Opt_Options` for one row: `{}` except for SPSA's tuning and
    ExcitationSolve's frequency sets (`phi_sets`, one per circuit parameter).

    A `network` row has no phi to sweep, so ExcitationSolve takes nothing
    there and tn-vqe derives theta's sets from its own gates.
    """
    if optimizer == "ExcitationSolve" and num_phi and phi_sets is not None:
        return json.dumps(excitationsolve_options(phi_sets, num_theta, samples))
    if optimizer == "SPSA" and ansatz in SPSA_TUNED_ANSATZE and num_phi:
        return json.dumps({
            "target_step": SPSA_TARGET_STEP,
            "c": SPSA_C,
        })
    return OPT_OPTIONS


# Passed as TNQCOptInput.n_shots. Sized so one evaluation's shot noise is
# about 1 mHa on H2 -- below chemical accuracy and the differences between
# methods this campaign compares; it falls as 1/sqrt(shots).
SHOTS = 50_000
# Shots on the hardware device, per ansatz. Under device noise fewer shots
# found the same parameters on RealAmplitudes, while on tUPS anything below
# SHOTS lost TN-VQE's gain entirely.
DEVICE_SHOTS = {"RealAmplitudes": 12_500, "tUPS": SHOTS}

# --- The optimizer budget, per row ----------------------------------------
#
# Proportional to the row's own free-parameter count (see
# _optimizer_budget.evaluation_budget for why proportional), then converted
# into each optimizer's own iterations so every optimizer on a row spends
# the same budget.
#
# 200 rows rather than a factorial's thousands, so each run can be given
# enough to reach its optimum rather than be cut off. Sized for the
# slowest case seen, SPSA on tUPS from its HF start, which needs about
# four times what UCCSD does; COBYLA stops on its own tolerance well
# inside it.
TARGETED_EVALS_PER_PARAM = 120.0
# Network-only rows (Method TN) contract the frozen circuit classically, so
# an evaluation is exact and costs no circuits; they get a budget no run
# should reach, and stop on the optimizer's own tolerance.
NETWORK_EVALS_PER_PARAM = 1000.0

# --- phi_init, per circuit family -----------------------------------------
#
# phi is the CIRCUIT's parameter vector, so every row has one: a plain
# VQE row has circuit parameters exactly as a TN-VQE row does, and a
# `network` row has them frozen rather than absent.  The initialisation
# is therefore a property of the CIRCUIT FAMILY, not of the method and
# not of the optimization mode.  Keying it that way is what makes the
# comparison a comparison: two rows that share (ansatz, qubits, reps)
# start from the same state whatever else differs between them, so a
# difference in the result is attributable to the method.
#
# Upstream randomises phi (2*pi*random, run_TNQCOpt) whenever phi_init is
# None, and does so unseeded -- so an unpinned run has an initialisation
# nobody can reproduce.  That is the defect the pin fixes; the value is
# then chosen per family:
#
#   Hardware-efficient families (EfficientSU2, RealAmplitudes, ...) take
#   a SEEDED RANDOM DRAW.  All-zero rotations
#   make these circuits the identity, so the initial state is the
#   reference determinant and the gradient with respect to many phi
#   parameters vanishes there -- a well-known bad start.  Seeding keeps
#   reproducibility without changing the character of the
#   initialisation, and it matches upstream's own default.
#
#   UCCSD takes ZEROS, because zero amplitudes ARE the Hartree-Fock
#   reference: t=0 is the standard, and the only defensible, start for a
#   coupled-cluster ansatz, and randomising it would be an experimental
#   choice rather than a reproducibility fix.
#
# The seed is the date the convention was settled.  The campaign draws
# 2*pi*U(0,1) from numpy's default_rng(seed) -- upstream's distribution --
# and passes the vector explicitly through phi_init, because upstream
# exposes no seed of its own.
PHI_INIT_SEED = 20260811
PHI_INIT_ZEROS = "zeros"
PHI_INIT_RANDOM = f"random(seed={PHI_INIT_SEED})"
# Families for which zero is the reference state rather than a barren one.
# tUPS is number-conserving and HF-initialized the same way UCCSD is
# (supplied pinned, zero amplitudes = HF exactly), so it takes this branch
# too.
PHI_INIT_ZEROS_ANSATZE = {"UCCSD", "tUPS"}
# The hardware-efficient families' own reference state approximates HF
# instead of starting from an arbitrary random point -- see
# _ansatz_builders.hf_approx_phi_init. `_row()`'s `phi_init_tag` argument
# names this explicitly per call rather than keying it off `ansatz` the
# way PHI_INIT_ZEROS_ANSATZE does, because unlike UCCSD's zero-init this
# needs occupied-qubit information (mapper, molecule, basis, electrons)
# that only the caller building a specific row has to hand.
PHI_INIT_HF_APPROX = "hf-approx"
# hf-approx is a local minimum for RealAmplitudes and rzryrz: gradient
# zero, no downhill direction, and kicks up to ~0.3 rad fall back to it.
# A ~1 rad kick can escape, so the start-point rows add one. Seeded, so
# every row with the same circuit starts from the same vector.
PHI_INIT_KICK_SCALE = 1.0
PHI_INIT_HF_APPROX_KICK = (
    f"{PHI_INIT_HF_APPROX}+kick(scale={PHI_INIT_KICK_SCALE},seed={PHI_INIT_SEED})"
)

# --- Measurement circuits per cost-function evaluation -------------------
#
# Evaluating <H> costs one circuit per measurement basis, not one circuit
# per evaluation, and that count is a property of the Hamiltonian.  It is
# recorded per row in Num_ExpVals_Per_Iter, with its provenance in
# Num_ExpVals_Source, because the campaign's QPU cost is proportional to
# it.
#
#   measured_run    counted on a real ibm_aachen Estimator job of the same
#                   active space (see docs/integrations/ibm_cost_estimator.md)
#   qwc_grouping    computed offline by qubit-wise-commuting grouping of the
#                   row's own Hamiltonian, utils/count_measurement_bases.py.
#                   Greedy and order-dependent, so an upper bound: the one
#                   class where both numbers exist reads 34 measured against
#                   46 computed
#   hamiltonian_file  counted on the committed operator the run actually
#                   optimises (hamiltonian_data/), by
#                   qubit-wise-commuting grouping.  Greedy, so an upper
#                   bound on what the runtime's own grouping achieves.
#
# There is no longer an `assumed` class.  Every screened combination has a
# committed Hamiltonian, and the assumption it replaced was wrong by up to
# 36x: mol_map H2/cc-pVDZ was carried at 37 and counts 1,322, because the
# constraint encoding trades qubits for density -- 10,069 Pauli terms on 7
# qubits.  That single correction is why the campaign was rescoped.
#
# Where both a measurement and a count exist they disagree by about 2x
# (H2/6-31g JW: 34 billed against 68 counted), the runtime grouping being
# better than greedy.  The measured value is used where there is one, and
# the counted value is an upper bound everywhere else -- which is what
# stage 0 exists to replace with measurement.
#
# Keyed on (mapper, molecule, qubits) rather than on the basis, because
# the basis does not move the count where both are screened: water's
# committed Hamiltonians at CAS(4,4) are 105 Pauli strings under JW and
# 1,328 under mol_map in EVERY basis, the same structure with different
# coefficients, so its two bases group identically.  H2 is unrestricted,
# so its two bases land at different widths and are keyed apart by the
# qubit count already.
EXPVALS_PER_ITER = {
    ("JW", "H2", 8): (34, "measured_run"),
    # H2/qvSZP unrestricted: 8 spatial orbitals, 16 JW qubits, 1,177 Pauli
    # strings.  538 bases is ~10 minutes of billed QPU time per EVALUATION,
    # so this cell is simulator-only by a wide margin.
    ("JW", "H2", 16): (538, "hamiltonian_file"),
    ("JW", "H2O", 8): (25, "hamiltonian_file"),
    ("mol_map", "H2", 4): (37, "measured_run"),
    ("mol_map", "H2", 6): (364, "hamiltonian_file"),
    ("mol_map", "H2", 7): (1322, "hamiltonian_file"),
    ("mol_map", "H2O", 6): (233, "hamiltonian_file"),
    # targeted_screen.csv only: the spin-block reordering's own Pauli-term
    # count, from regenerate_spinblock_mol_map.py -- down from 120 and
    # 1304 respectively under the old mol_map ordering.
    ("MolMap_sb", "H2", 4): (52, "hamiltonian_file"),
    ("MolMap_sb", "H2O", 6): (392, "hamiltonian_file"),
}

NETWORK_NO_MEASUREMENT = "n/a (network mode)"

NOT_TN = "n/a (not TN-VQE)"

# Method used to share the row with a separate Optimization_Mode column;
# now Method alone names what TNQCOptInput.optimization_mode is actually
# submitted as, so it says what runs rather than requiring the two to be
# read together. TN_Ansatz still keeps NOT_TN on a "VQE" row, because
# there a row really does name no tensor-network family.
COMBINED_METHOD = {"circuit": "VQE", "both": "TN-VQE", "network": "TN"}
NETWORK_MODE = "n/a (network mode)"

# --- The QESEM refinement arm (stage 3) -----------------------------------
#
# Additive by construction: `none` is a real value, so every row that
# exists today keeps its meaning and no committed number moves.
MITIGATION_NONE = "none"
MITIGATION_QESEM = "qesem"
# tn-vqe's tensored readout correction (TNQCOptInput.readout_mitigation).
MITIGATION_READOUT = "readout_tensored"
NOT_QESEM = "n/a (not QESEM)"
SHOT_BASED = "n/a (shot-based)"
# QESEM decides its own sampling from a precision target, so a shot count
# on one of its rows would be a number nothing reads -- the same
# distinction M1 drew between "0 shots" and "shots do not apply".
QESEM_SHOTS = "n/a (QESEM: precision-driven)"
# QESEM takes an observable and returns a mitigated expectation value with
# an error bar. It never exposes the raw bitstring distribution a
# basis-state grouping scheme needs to reconstruct expectation values
# from, so the pauli/grouped dimension COLLAPSES on these rows -- it is
# not a choice made in favour of `pauli`. This is a property of the
# service, not of Cebule's integration with it: the grouping would have
# to happen inside the mitigation, which the interface does not expose.
QESEM_NO_GROUPING = "n/a (QESEM: no bitstring distribution)"

FIELDNAMES = [
    "Case_ID", "Stage", "Molecule", "Geometry", "Charge", "Multiplicity",
    "Num_Electrons",
    "Basis", "Basis_Source", "Active_Space", "Active_Electrons", "Active_Orbitals",
    "Mapper", "N_Qubit", "N_Qubit_Source", "Method", "Ansatz", "Ansatz_Reps",
    "Entanglement",
    "Backend_Platform", "Optimizer", "Opt_Options",
    "Quantum_Eval_Budget", "Quantum_Evals_Per_Iteration",
    "Cost_Evals_Per_Iteration", "Iterations", "Shots",
    "Qiskit_Version", "TN_Layers_Network", "TN_Ansatz",
    "Measurement_Method", "Reduce_Job_Submissions", "Qasm_Ansatz_File",
    "Qasm_Ansatz_SHA256", "Num_Opt_Params_Phi", "Phi_Init",
    "Num_Opt_Params_Theta", "Num_ExpVals_Per_Iter", "Num_ExpVals_Source",
    "Error_Mitigation", "Precision", "QESEM_Execution_Mode",
    "Converged_Params_File", "Converged_Params_SHA256", "Notes",
]


# MolMap_sb's qubit count is data (regenerate_spinblock_mol_map.py's
# own printed D'.shape), not a formula -- count_qubits/is_confirmed know
# only the OLD mol_map ordering. Keyed on (electrons, orbitals) rather than
# (molecule, basis) to match qubit_count's own signature; the 2 cells this
# campaign uses don't collide.
MOL_MAP_SPINBLOCK_QUBITS: dict[tuple[int, int], int] = {
    (2, 4): 4,   # H2/6-31g
    (4, 4): 6,   # H2O/6-31g CAS(4,4)
}


def qubit_count(mapper: str, active_electrons: int, active_orbitals: int) -> tuple[int, str]:
    """(qubits, provenance) for one active space under one mapper."""
    if mapper == "JW":
        return 2 * active_orbitals, "jw_exact"
    if mapper == "MolMap_sb":
        try:
            return (
                MOL_MAP_SPINBLOCK_QUBITS[(active_electrons, active_orbitals)],
                "MolMap_sb_computed",
            )
        except KeyError:
            raise KeyError(
                f"no MolMap_sb qubit count for {active_electrons}e/"
                f"{active_orbitals}o; add it to MOL_MAP_SPINBLOCK_QUBITS "
                f"(see regenerate_spinblock_mol_map.py)"
            ) from None
    n_alpha = n_beta = active_electrons // 2
    n = count_qubits(active_orbitals, n_alpha, n_beta)
    assert n is not None
    source = "mol_map_run" if is_confirmed(active_orbitals, n_alpha, n_beta) else "mol_map_inferred"
    return n, source


def circuit_parameter_count(
    ansatz: str, num_qubits: int, reps: int, num_electrons: int | None = None,
    mapper: str = "JW", num_orbitals: int = 0, entanglement: str | None = None,
) -> str:
    """Circuit-side (phi) parameter count, where the ansatz fixes it.

    Per circuit, not per family name: two circuits a task might build for
    the same nominal family can differ in their rotation layers, and
    recording one number for both is how this column came to understate
    every TN row by 50%.

    UCCSD and tUPS (SUPPLIED_ANSATZE) are read off their pinned file
    rather than derived, because their circuits are supplied rather than
    built -- see `pinned_parameter_count`. The hardware-efficient families
    are derived, and every formula below was verified against the built
    circuit's own `num_parameters`; `entanglement` never changes the count
    for them, only the CX pattern, so it plays no part in these formulas
    -- it only affects which pinned file `qasm_stem` names.
    """
    if ansatz in SUPPLIED_ANSATZE:
        stem = qasm_stem(
            ansatz, num_qubits, reps, mapper=mapper,
            num_electrons=num_electrons or 0, num_orbitals=num_orbitals,
        )
        count = pinned_parameter_count(_QASM_DIR / f"{stem}.qasm")
        return "" if count is None else str(count)
    count = built_parameter_count(ansatz, num_qubits, reps)
    return "" if count is None else str(count)


def qasm_ansatz_pin(
    ansatz: str, num_qubits: int, reps: int, num_electrons: int,
    mapper: str = "JW", num_orbitals: int = 0, entanglement: str | None = None,
) -> tuple[str, str]:
    """(path, sha256 prefix) of the pinned QASM circuit, if one exists.

    Every family is pinned, VQE's as well as TN-VQE's.  A named ansatz is
    not a circuit -- it is a name a library version resolves -- so two
    rows naming one family are comparable only if they resolve it to the
    same circuit, and a reader comparing against a method this campaign
    does not run needs the circuit rather than the name.

    Pinning the exact circuit is also what makes a cross-backend
    comparison meaningful: cebule-tn_vqe commit a760489 unified all five
    paths to an expectation value on Qiskit's `q[i] = Hamiltonian index
    i` convention, so one pinned QASM string now gives the same energy on
    both platforms and both measurement methods.  It did not before.

    The circuit lives in a file rather than a CSV cell -- a multi-line
    QASM program does not belong in one -- and the hash makes a silently
    edited circuit detectable.  Generate the files with
    `pin_qasm_ansatz.py`; both cells stay blank until you do.

    Note the interaction with TNQCOptInput.n_layers_circuit: supplying
    qasm_ansatz changes its effective default from 3 to 1.
    """
    # The stem lists exactly what the circuit depends on: (qubits, reps)
    # for the hardware-efficient families, and mapper plus electrons --
    # plus orbitals under mol_map, whose qubit count does not invert --
    # for UCCSD.  Defined once, in _ansatz_builders, so this and
    # pin_qasm_ansatz.py cannot name the same circuit differently.
    stem = qasm_stem(
        ansatz, num_qubits, reps, mapper=mapper,
        num_electrons=num_electrons, num_orbitals=num_orbitals,
        entanglement=entanglement,
    )
    return pinned_circuit(_QASM_DIR, stem)


def _qubit_note(mapper: str, source: str, molecule: str, basis: str) -> str:
    if mapper == "JW":
        return "N_Qubit = 2 x active orbitals (exact)."
    if source == "mol_map_run":
        return f"N_Qubit confirmed by a real Cebule MOL_MAP run for {molecule}/{basis}."
    return (
        "N_Qubit predicted by hamiltonian_sources.mol_map's inferred "
        "constraint-encoding formula, not a real MOL_MAP run -- exact for "
        "all 8 counts real runs have reported, but an estimate here."
    )


def _measurement_note(method: str) -> str:
    if method == "pauli":
        return "Standard per-Pauli-string measurement (baseline)."
    if method == QESEM_NO_GROUPING:
        return (
            "The pauli/grouped dimension COLLAPSES here: QESEM returns a mitigated "
            "expectation value, never the raw bitstring distribution a grouping "
            "scheme reconstructs from, so there is nothing for 'grouped' to "
            "consume. A property of the service, not of the integration. "
            "Consequence: the campaign's most defensible headline -- 'grouped "
            "keeps measurement cost flat while number_preserving does not' -- "
            "cannot draw on the QESEM arm at all."
        )
    if method.startswith("n/a"):
        return "No quantum measurements taken, so no measurement method applies."
    return (
        "Cebule's basis-state-pair-grouping measurement scheme "
        "(TNQCOptInput.measurement_method='grouped'). Expected to need "
        "fewer or equal distinct circuits per iteration than 'pauli', but "
        "the exact circuit count is an output of a real run, not "
        "predictable from the inputs."
    )


def _optimizer_note(optimizer: str) -> str:
    """How this optimizer spends the row's evaluation budget.

    Every optimizer on a given row gets the SAME budget, because the
    budget is what the QPU is billed for; what differs is what each one
    buys with it, which is the note.
    """
    if optimizer == "SPSA":
        return (
            "SPSA spends the budget as floor(Iterations/2) steps at two "
            "evaluations each (a stochastic two-point gradient estimate), so "
            "its cost per step does NOT grow with the parameter count -- the "
            "one property that could make a wide row affordable."
        )
    if optimizer == "ExcitationSolve":
        return (
            "ExcitationSolve reconstructs the energy's exact trigonometric "
            "dependence on one parameter and jumps to that parameter's global "
            "minimum, so its evaluations buy exact coordinate minima rather "
            "than descent steps. Reconstruction costs a fixed number of "
            "evaluations per parameter, so this budget does not complete a "
            "full sweep over all of them; whether it says anything useful "
            "inside a screening budget is what stage 0 measures."
        )
    return (
        "COBYLA builds an n+1 point simplex before its first descent step; "
        "the budget is proportional to the row's own free-parameter count so "
        "that every row reaches a comparable fraction of its achievable "
        "descent. This is the campaign's incumbent and the optimizer every "
        "committed cost estimate was made under."
    )


def _tn_ansatz_note(tn_ansatz: str) -> str:
    if tn_ansatz == TNAnsatz.NUMBER_PRESERVING.value:
        return (
            "CONTROL, not a candidate: number_preserving is a strict superset "
            "of givens that is not a single-particle transformation, so U^dag H U "
            "picks up higher-body terms and many more Pauli strings. Carried to "
            "check that on hardware, not because it is expected to win; first arm "
            "to cut if budget tightens."
        )
    if tn_ansatz == TNAnsatz.GIVENS.value:
        return (
            "givens is the JW image of a single-particle orbital rotation: it "
            "entangles, commutes with the number operator, and leaves U^dag H U a "
            "two-body fermionic Hamiltonian, so its Pauli-string count saturates "
            "with TN_Layers_Network rather than growing."
        )
    if tn_ansatz.startswith("rotation_"):
        return (
            f"{tn_ansatz} is NON-ENTANGLING: the network factorises across the two "
            "wires of every M gate, so U(theta) only rotates each qubit's local "
            "basis. Kept as the comparison against the task's own default."
        )
    return ""


def _row(
    *, stage: str, mol: Molecule, basis: str, active_space: str,
    active_electrons: int, active_orbitals: int, mapper: str,
    ansatz: str, reps: int, measurement: str,
    layers_network: int | None, tn_ansatz: str,
    optimization_mode: str = "both", extra_note: str = "",
    backend_platform: str | None = None,
    optimizer: str = OPTIMIZER,
    shots: str | None = None,
    error_mitigation: str = MITIGATION_NONE,
    reduce_job_submissions: bool = False,
    precision: str = SHOT_BASED,
    qesem_execution_mode: str = NOT_QESEM,
    converged_params: tuple[str, str] = ("", ""),
    entanglement: str | None = None,
    phi_init_tag: str | None = None,
    noisy_sweeps: int = NOISY_EXCITATIONSOLVE_SWEEPS,
    excitationsolve_samples: int | None = None,
    cap_sweeps: bool = False,
) -> dict[str, str]:
    num_qubits, source = qubit_count(mapper, active_electrons, active_orbitals)
    notes = [_qubit_note(mapper, source, mol.name, basis)]
    if extra_note:
        notes.append(extra_note)
    family_note = _tn_ansatz_note(tn_ansatz)
    if family_note:
        notes.append(family_note)
    notes.append(_optimizer_note(optimizer))
    notes.append(_measurement_note(measurement))

    # Method and Optimization_Mode used to be two columns naming the same
    # thing from two angles -- every call site already set them in lockstep
    # (method="VQE" iff optimization_mode="circuit", "TN-VQE" otherwise) --
    # so this is the one column now, and optimization_mode is what a caller
    # actually varies.
    combined_method = COMBINED_METHOD[optimization_mode]
    is_tn = optimization_mode != "circuit"
    # "network" freezes phi and contracts the circuit classically; it does
    # not mean there is no circuit.  The control runs the same circuit as
    # the row it controls, at the same phi_init, and that frozen state IS
    # the reference theta is optimised against -- which is why two network
    # rows differing only in their circuit give different floors.  So the
    # circuit, its reps, its pinned QASM and its phi count are all
    # recorded honestly here; what distinguishes the control is that it
    # takes no QUANTUM MEASUREMENTS, and Method="TN" already carries that.
    takes_measurements = optimization_mode != "network"
    qasm_file, qasm_hash = qasm_ansatz_pin(
        ansatz, num_qubits, reps, active_electrons, mapper, active_orbitals,
        entanglement,
    )
    phi_params = circuit_parameter_count(
        ansatz, num_qubits, reps, active_electrons, mapper, active_orbitals,
        entanglement,
    )
    # Theta is fixed by the inputs, unlike Num_ExpVals_Per_Iter: the
    # network is E (O E)^n_layers, so the node count is
    # even + n_layers * (odd + even) over the width U is built on.
    #
    # That width is the register's qubit count everywhere EXCEPT givens on a
    # reduced-encoding row (anything submitted with a mapping matrix), where
    # the transformation is an orbital rotation over the spatial orbitals
    # instead (functions_main._theta_shape).  Passing the active orbital
    # count there is what makes such a row's theta match the rotation it
    # actually performs rather than its configuration index.
    rotates_orbitals = mapper != "JW"
    theta_params = (
        str(tn_theta_parameter_count(
            num_qubits, layers_network, tn_ansatz,
            n_spatial=active_orbitals if rotates_orbitals else None))
        if is_tn and layers_network is not None and tn_ansatz in {a.value for a in TNAnsatz}
        else ""
    )
    # The optimizer varies whatever the row leaves free: phi is frozen in
    # network mode, so only theta counts there.
    # Split, because the two halves cost differently under a caching
    # backend: a theta-only change reuses the circuit's measured results.
    # phi counts as zero in `network` mode, where it is frozen.
    n_phi = int(phi_params) if phi_params and takes_measurements else 0
    n_theta = int(theta_params) if theta_params else 0
    free_params = n_phi + n_theta
    eval_budget = evaluation_budget(
        free_params,
        TARGETED_EVALS_PER_PARAM if takes_measurements else NETWORK_EVALS_PER_PARAM,
    )
    # Keyed on the circuit family alone: a VQE row and a TN-VQE row that
    # share an ansatz start from the same phi, and so does the `network`
    # control that freezes it.  Nothing here reads `method` or
    # `optimization_mode`, which is the point.
    phi_init = phi_init_tag if phi_init_tag is not None else (
        PHI_INIT_ZEROS if ansatz in PHI_INIT_ZEROS_ANSATZE else PHI_INIT_RANDOM
    )
    phi_sets = None
    if optimizer == "ExcitationSolve" and n_phi:
        phi_sets = excitationsolve_phi_sets({
            "Case_ID": "", "Molecule": mol.name, "Basis": basis, "Mapper": mapper,
            "Active_Electrons": str(active_electrons), "N_Qubit": str(num_qubits),
            "Ansatz": ansatz, "Ansatz_Reps": str(reps), "Entanglement": entanglement or "",
            "Qasm_Ansatz_File": qasm_file, "Qasm_Ansatz_SHA256": qasm_hash,
            "Num_Opt_Params_Phi": str(phi_params), "Phi_Init": phi_init,
            "Converged_Params_File": converged_params[0],
            "Converged_Params_SHA256": converged_params[1],
        })
    opt_options = opt_options_for(
        optimizer, ansatz, n_phi, n_theta, phi_sets, excitationsolve_samples,
    )
    sweep = phi_sweep_evals(optimizer, opt_options, n_phi)
    quantum_per_iter, cost_per_iter = evals_per_iteration(
        optimizer, n_phi, n_theta, phi_sweep_evals=sweep,
    )
    iterations = iteration_budget(
        eval_budget, optimizer, n_phi, n_theta, phi_sweep_evals=sweep,
    )
    # Capped on a noisy simulator, or wherever a row mirrors one that is.
    capped = backend_platform in NOISY_SIMULATORS or cap_sweeps
    if optimizer == "ExcitationSolve" and capped and n_phi:
        iterations = min(iterations, noisy_sweeps)
        eval_budget = fixed_evals(optimizer, n_phi) + iterations * quantum_per_iter
    # Measurement circuits per evaluation: the row's Hamiltonian decides
    # it, so it is keyed on (mapper, molecule, qubits) and not on the
    # circuit or the method.  A network row takes no measurements at all.
    if not takes_measurements:
        expvals, expvals_source = NETWORK_NO_MEASUREMENT, NETWORK_NO_MEASUREMENT
    else:
        known = EXPVALS_PER_ITER.get((mapper, mol.name, num_qubits))
        if known is None:
            # Deliberately fatal.  A guessed count is what put the previous
            # campaign 24x over budget, so a combination with no counted
            # Hamiltonian has no business being in scope: either add the
            # count or don't generate that combination.
            raise KeyError(
                f"no measurement count for {mapper}/{mol.name} at "
                f"{num_qubits} qubits; add it to EXPVALS_PER_ITER"
            )
        expvals, expvals_source = str(known[0]), known[1]

    platform = backend_platform or (BACKEND_PLATFORM_TN if is_tn else BACKEND_PLATFORM_VQE)
    row = {
        "Case_ID": "",                       # assigned after the full list is built
        "Stage": stage,
        "Molecule": mol.name,
        "Geometry": mol.geometry,
        "Charge": "0",
        "Multiplicity": "1",
        "Num_Electrons": str(mol.num_electrons),
        "Basis": basis,
        "Basis_Source": BASIS_SOURCE[basis],
        "Active_Space": active_space,
        "Active_Electrons": str(active_electrons),
        "Active_Orbitals": str(active_orbitals),
        "Mapper": mapper,
        "N_Qubit": str(num_qubits),
        "N_Qubit_Source": source,
        "Method": combined_method,
        "Ansatz": ansatz,
        "Ansatz_Reps": str(reps),
        "Entanglement": entanglement or "",
        "Backend_Platform": platform,
        "Optimizer": optimizer,
        "Opt_Options": opt_options,
        # Three columns where there used to be one, because a caching
        # backend makes "an evaluation" two different quantities.
        #
        #   Quantum_Eval_Budget         the RESOURCE, held equal across
        #                               optimizers: what the QPU bills and
        #                               what simulation wall clock tracks
        #   Quantum_Evals_Per_Iteration what one iteration spends of it
        #   Cost_Evals_Per_Iteration    entries one iteration adds to
        #                               cost_history, which is the axis
        #                               convergence curves are aligned on
        #
        # Iterations is what TNQCOptInput.n_iterations receives, in the
        # chosen optimizer's own unit.  The conversions are recorded
        # rather than assumed so the analysis can reconstruct either axis
        # from the file alone.
        "Quantum_Eval_Budget": str(eval_budget),
        "Quantum_Evals_Per_Iteration": str(quantum_per_iter),
        "Cost_Evals_Per_Iteration": str(cost_per_iter),
        "Iterations": str(iterations),
        # 0 was a real shot count where "shots do not apply" was meant --
        # and would be wrong the moment such a row were re-run in "both"
        # mode. n/a, matching what Measurement_Method says on exactly
        # these rows -- both derived from takes_measurements here rather
        # than left for each caller to remember, since a caller that
        # forgets produces a control row that claims a real measurement
        # scheme it never uses.
        "Shots": shots if shots is not None else (
            NETWORK_MODE if not takes_measurements
            else str(_device_shots(ansatz)) if platform in (BACKEND_PLATFORM_TN, BACKEND_PLATFORM_VQE)
            else str(SHOTS)
        ),
        "Qiskit_Version": qiskit_version(),
        "TN_Layers_Network": "" if layers_network is None else str(layers_network),
        "TN_Ansatz": tn_ansatz,
        "Measurement_Method": measurement if takes_measurements else NETWORK_MODE,
        "Reduce_Job_Submissions": "true" if reduce_job_submissions else "false",
        "Qasm_Ansatz_File": qasm_file,
        "Qasm_Ansatz_SHA256": qasm_hash,
        "Num_Opt_Params_Phi": phi_params,
        "Phi_Init": phi_init,
        "Num_Opt_Params_Theta": theta_params,
        "Num_ExpVals_Per_Iter": expvals,
        "Num_ExpVals_Source": expvals_source,
        "Error_Mitigation": error_mitigation,
        "Precision": precision,
        "QESEM_Execution_Mode": qesem_execution_mode,
        "Converged_Params_File": converged_params[0],
        "Converged_Params_SHA256": converged_params[1],
        "Notes": " ".join(notes),
    }
    # A TN-VQE sweep also fits each network parameter, from 2|f| evaluations
    # (or `samples` - 1, which tn-vqe applies to every parameter) that reuse
    # the circuit's cached measurements: it lengthens cost_history without
    # costing QPU time.
    if optimizer == "ExcitationSolve" and n_phi and n_theta:
        theta_sweep = sum(
            (excitationsolve_samples - 1) if excitationsolve_samples else 2 * len(f)
            for f in excitationsolve_theta_sets(row, phi_sets) if f
        )
        row["Cost_Evals_Per_Iteration"] = str(evals_per_iteration(
            optimizer, n_phi, n_theta, phi_sweep_evals=sweep, theta_sweep_evals=theta_sweep,
        )[1])
    return row


def stage1_active_space(mol: Molecule, basis: str) -> tuple[str, int, int, str]:
    """(label, active electrons, active orbitals, note) for one stage-1 row.

    H2 carries no restriction: every electron in every orbital the basis
    provides, so its qubit count follows the basis and the basis screen
    measures something.  The heavier molecules keep a fixed valence CAS
    for now -- provisionally, pending a decision on how far to restrict
    them, which is the reason the label is recorded per row rather than
    assumed campaign-wide.
    """
    if mol.valence_cas is None:
        active_orbitals = N_SPATIAL_ORBITALS[mol.name][basis]
        note = (
            f"NO active-space restriction: all {mol.num_electrons} electrons in "
            f"all {active_orbitals} orbitals of {basis}, so N_Qubit follows the "
            "basis set rather than being held fixed across it."
        )
        return "full", mol.num_electrons, active_orbitals, note
    active_electrons, active_orbitals = mol.valence_cas
    note = (
        f"Stage-1 screening active space CAS({active_electrons},"
        f"{active_orbitals}), held fixed across all basis sets"
        f"; {mol.core_orbitals} core orbital(s) frozen. PROVISIONAL: how far to "
        "restrict this molecule is an open campaign decision."
    )
    return "valence_cas", active_electrons, active_orbitals, note


def build_stage3(
    source_rows: list[dict[str, str]],
    refinements: dict[str, pathlib.Path],
    precision: float,
    execution_mode: str,
) -> list[dict[str, str]]:
    """QESEM refinement rows, generated from a converged run in any source
    matrix (`--from`), keyed by its `Case_ID`.

    Why explicit pointers rather than a default set
    ------------------------------------------------
    A refinement row consumes CONVERGED PARAMETERS, which are an output
    of a specific run having actually converged -- there is no
    defensible default set of rows to refine before that has happened,
    so this takes explicit `--refine CASE_ID=PARAMS_FILE` pointers and a
    `σ` rather than guessing which rows matter.

    Why each refinement is TWO rows
    -------------------------------
    A mitigated energy on its own says nothing about mitigation.  It can
    only be read against the same circuit, at the same parameters, on the
    same device, without QESEM -- so every refinement emits an
    unmitigated row and a mitigated one, identical but for
    `Error_Mitigation`.  Without the pair the arm's headline result is
    "QESEM returned a number", which is not a benchmark finding.  Both
    are then reported as errors against the campaign's classical
    reference energy, which is what turns "the mitigated number is
    different" into "the mitigated number is closer".

    Why they are cheap
    ------------------
    Refinement submits at fixed parameters, so it is one job per row
    rather than one job per optimizer iteration.  The arm is few, late
    and small; it should not look like a sweep.
    """
    by_case_id = {row["Case_ID"]: row for row in source_rows}
    rows: list[dict[str, str]] = []
    for case_id, params_path in refinements.items():
        source = by_case_id.get(case_id)
        if source is None:
            raise SystemExit(
                f"--refine {case_id}=...: no Case_ID {case_id} in the source matrix"
            )
        if not params_path.exists():
            raise SystemExit(
                f"--refine {case_id}={params_path}: converged-parameter file not found. "
                "A refinement row without a pointer to the parameters it refines "
                "produces a number nobody can reproduce."
            )
        digest = hashlib.sha256(params_path.read_bytes()).hexdigest()[:12]
        params_ref = (
            str(params_path.relative_to(_REPO_ROOT))
            if params_path.is_relative_to(_REPO_ROOT) else str(params_path),
            digest,
        )
        for mitigation in (MITIGATION_NONE, MITIGATION_QESEM):
            mitigated = mitigation == MITIGATION_QESEM
            row = dict(source)
            row.update({
                "Case_ID": "",                    # reassigned by write_csv
                "Stage": "3_refine",
                # No optimizer runs: the parameters are already converged,
                # so this is one submission, not one per iteration.
                "Optimizer": "n/a (converged parameters)",
                "Opt_Options": "{}",
                "Iterations": "1",
                "Shots": QESEM_SHOTS if mitigated else str(SHOTS),
                # The mitigated row cannot carry a grouping scheme at all;
                # the unmitigated pair uses `pauli` so the two differ in
                # mitigation and nothing else.
                "Measurement_Method": QESEM_NO_GROUPING if mitigated else "pauli",
                "Phi_Init": "converged (see Converged_Params_File)",
                "Error_Mitigation": mitigation,
                "Precision": f"{precision:g}" if mitigated else SHOT_BASED,
                "QESEM_Execution_Mode": execution_mode if mitigated else NOT_QESEM,
                "Converged_Params_File": params_ref[0],
                "Converged_Params_SHA256": params_ref[1],
                "Notes": (
                    f"Stage-3 refinement of Case_ID {case_id}, submitted once "
                    f"at its converged parameters. "
                    + (
                        f"QESEM error mitigation at a target precision of "
                        f"{precision:g} Ha ({execution_mode} execution mode). "
                        "QESEM returns a mitigated expectation value with a 1-sigma "
                        "error bar; the ACHIEVED uncertainty is the result and is "
                        "recorded on the job record (QESEMExpectationValue.error_bar), "
                        "not here -- the requested precision is a target, not a "
                        "guarantee, and a job that hits its QPU-time cap first will "
                        "differ. Sampling cost scales as 1/sigma^2, so this column "
                        "sets the arm's budget almost by itself."
                        if mitigated else
                        "UNMITIGATED PAIR: identical circuit, identical parameters, "
                        "same device, no error mitigation. This is the only thing the "
                        "mitigated row can be read against; report both as errors "
                        "against the classical reference energy, not as raw values."
                    )
                    + " QESEM's sampling cost tracks the transformed Hamiltonian's "
                    f"Pauli-term structure, which depends on the TN_Ansatz family "
                    f"that produced this state ({source['TN_Ansatz']}) -- refining a "
                    "number_preserving state is not the same price as refining a "
                    "givens one."
                ),
            })
            rows.append(row)
    return rows


# Ansatze whose pinned circuits are a single layer, so their rows say 1
# whatever reps the axis around them uses.
SINGLE_LAYER_ANSATZE = {"UCCSD"}

# Ansatze whose reference state approximates HF instead of starting random
# -- see _ansatz_builders.hf_approx_phi_init and PHI_INIT_HF_APPROX.
HF_APPROX_ANSATZE = {"RealAmplitudes", "rzryrz"}


# Marks a row kept in build_targeted_screen's order only so that every row
# after it keeps its Case_ID; numbered_targeted_screen drops it.
RETIRED = "_retired"


def numbered_targeted_screen() -> list[dict[str, str]]:
    """The targeted screen as written: numbered by position, then retired
    rows and duplicates dropped, so a dropped row leaves a gap rather than
    renumbering the rows after it."""
    rows = build_targeted_screen()
    assign_case_ids(rows)
    return dedupe_rows([r for r in rows if not r.pop(RETIRED, None)])


def build_targeted_screen() -> list[dict[str, str]]:
    """One baseline row, and a set of named axes that each vary exactly
    one thing off it (occasionally two, only where a specific question
    motivates the crossing).

    Targets the questions this campaign is actually for: JW vs mol_map,
    ansatz variety (including tUPS), VQE vs TN-VQE vs the classical-only
    network control with a TN-layers sweep, and optimizer comparison --
    without a full factorial's combinatorial blowup.

    Rows that coincide with an earlier one on every field but Case_ID and
    Notes (e.g. the reps=2 point of the reps sweep IS the baseline) are
    left for `main()` to number and then collapse: every row gets a
    Case_ID first, and only entries after the first occurrence of a shape
    are dropped, leaving gaps rather than reshuffling anything.
    """
    h2 = next(m for m in MOLECULES if m.name == "H2")
    h2o = next(m for m in MOLECULES if m.name == "H2O")
    reps = STAGE1_TN_REFERENCE["ansatz_reps"]         # 2, the baseline's own reps
    tn_ansatz = STAGE1_TN_REFERENCE["tn_ansatz"].value
    backend = backend_aer = "aer_simulator"
    # [1, 2, 3]: TN_LAYERS_NETWORK's own sweep, minus the 0-layer edge case.
    tn_layers_sweep = TN_LAYERS_NETWORK[1:]

    def cell(mol: Molecule, basis: str) -> dict:
        space, electrons, orbitals, _ = stage1_active_space(mol, basis)
        return dict(
            mol=mol, basis=basis, active_space=space,
            active_electrons=electrons, active_orbitals=orbitals,
        )

    h2_6_31g = cell(h2, "6-31g")
    h2o_6_31g = cell(h2o, "6-31g")
    # MolMap_sb is local to this campaign (see
    # regenerate_spinblock_mol_map.py) and isn't in STAGE1_MEASUREMENT
    # itself, which only names Cebule's two real mappers -- extended
    # here rather than there.
    measurement_for = {**STAGE1_MEASUREMENT, "MolMap_sb": "grouped"}

    def row(
        *, mapper: str, ansatz: str, cell: dict = h2_6_31g, reps: int = reps,
        optimizer: str = OPTIMIZER, mode: str = "circuit",
        layers_network: int | None = None, entanglement: str | None = None,
        phi_init_tag: str | None = None, backend_platform: str = backend,
        noisy_sweeps: int = NOISY_EXCITATIONSOLVE_SWEEPS,
        excitationsolve_samples: int | None = None, shots: int | None = None,
        error_mitigation: str = MITIGATION_NONE, cap_sweeps: bool = False,
        converged_params: tuple[str, str] = ("", ""), extra_note: str = "",
        reduce_job_submissions: bool = False,
    ) -> dict[str, str]:
        if ansatz in SINGLE_LAYER_ANSATZE:
            reps = 1
        return _row(
            stage="targeted", **cell, mapper=mapper,
            ansatz=ansatz, reps=reps, measurement=measurement_for[mapper],
            layers_network=layers_network,
            tn_ansatz=NOT_TN if mode == "circuit" else tn_ansatz,
            optimization_mode=mode, optimizer=optimizer,
            backend_platform=backend_platform, entanglement=entanglement,
            phi_init_tag=phi_init_tag or (
                PHI_INIT_HF_APPROX if ansatz in HF_APPROX_ANSATZE else None
            ),
            noisy_sweeps=noisy_sweeps, excitationsolve_samples=excitationsolve_samples,
            shots=None if shots is None else str(shots),
            error_mitigation=error_mitigation, cap_sweeps=cap_sweeps,
            converged_params=converged_params, extra_note=extra_note,
            reduce_job_submissions=reduce_job_submissions,
        )

    rows: list[dict[str, str]] = []

    # --- Baseline ---
    rows.append(row(
        mapper="JW", ansatz="RealAmplitudes",
        extra_note="Baseline row: every other row in this campaign is one "
                    "deliberate step away from this.",
    ))

    # --- Mapper: JW <-> mol_map, on every ansatz -- tUPS/pp-tUPS
    # included, since a family HF-initialized and number-conserving under
    # JW is that under mol_map too, and the comparison is exactly the
    # question this axis asks. mol_map here means MolMap_sb
    # throughout this file -- see regenerate_spinblock_mol_map.py -- not
    # stage 0/1/2/3's plain mol_map, which this campaign never touches. ---
    for ansatz in ("RealAmplitudes", "rzryrz", "UCCSD", "tUPS"):
        for mapper in ("JW", "MolMap_sb"):
            rows.append(row(
                mapper=mapper, ansatz=ansatz,
                extra_note=f"Mapper axis: {ansatz}, JW vs mol_map.",
            ))

    # --- Ansatz reps (tUPS/pp-tUPS: layers), tested on the baseline cell
    # alone. tUPS is number-conserving and HF-initialized already (zero
    # amplitudes), so it needs no entanglement axis of its own -- its
    # "reps" is the tiling's own layer count, built by
    # regenerate_spinblock_mol_map.py from the vendored
    # _fermionic_ansatz.py (CompareVQEs/ansatze.py). ---
    for ansatz in ("RealAmplitudes", "rzryrz", "tUPS"):
        for r in CIRCUIT_REPS:
            rows.append(row(
                mapper="JW", ansatz=ansatz, reps=r,
                extra_note=f"Ansatz-reps axis: {ansatz} at reps={r}.",
            ))

    # --- Entangler topology: each family's own default vs "full", at the
    # baseline's own reps ---
    for ansatz in ("RealAmplitudes", "rzryrz"):
        rows.append(row(
            mapper="JW", ansatz=ansatz, entanglement="full",
            extra_note=f"Entangler-topology axis: {ansatz} with 'full' "
                       "entanglement instead of its own default.",
        ))

    # --- Optimizer: COBYLA/SPSA/ExcitationSolve, on the baseline ansatz
    # (cheap, no known workaround needed) and on UCCSD (where SPSA's
    # target_step/c and ExcitationSolve's frequencies were actually
    # tuned -- see opt_options_for). tUPS is added at the end of this
    # function. ---
    for ansatz in ("RealAmplitudes", "UCCSD"):
        for optimizer in OPTIMIZERS:
            rows.append(row(
                mapper="JW", ansatz=ansatz, optimizer=optimizer,
                extra_note=f"Optimizer axis: {optimizer} on {ansatz}.",
            ))

    # --- Mode x TN-layers: circuit mode ignores TN_Layers_Network
    # entirely, so only both/network vary it, on the baseline ---
    for mode in ("both", "network"):
        for layers in tn_layers_sweep:
            rows.append(row(
                mapper="JW", ansatz="RealAmplitudes", mode=mode,
                layers_network=layers,
                extra_note=f"Mode x TN-layers axis: {mode} mode at "
                           f"TN_Layers_Network={layers}.",
            ))

    # --- Motivated crossing: does TN-VQE's advantage over plain VQE
    # depend on Hamiltonian density, which mol_map increases? Repeats the
    # mode x TN-layers sweep under mol_map rather than JW. ---
    for mode in ("both", "network"):
        for layers in tn_layers_sweep:
            rows.append(row(
                mapper="MolMap_sb", ansatz="RealAmplitudes", mode=mode,
                layers_network=layers,
                extra_note="Motivated crossing (mapper x mode x TN-layers): "
                           "does TN-VQE's advantage depend on Hamiltonian "
                           f"density? {mode} mode at TN_Layers_Network={layers}, "
                           "mol_map.",
            ))

    # --- Richer system: H2O/6-31g. MolMap_sb at CAS(4,4) is 6
    # qubits; JW at the same active space is 8 -- feasible in width, so
    # it is included too, but only on RealAmplitudes (cheap). UCCSD/JW
    # is deliberately not added: an earlier UCCSD-on-H2O run was slow
    # enough that it is held back pending confirmation the cost on this
    # cell is acceptable, and no circuit for it is pinned. ---
    for ansatz in ("RealAmplitudes", "UCCSD"):
        rows.append(row(
            mapper="MolMap_sb", ansatz=ansatz, cell=h2o_6_31g,
            extra_note="Richer system: H2O/6-31g, mol_map.",
        ))
    rows.append(row(
        mapper="JW", ansatz="RealAmplitudes", cell=h2o_6_31g,
        extra_note="Richer system: H2O/6-31g under JW too (CAS(4,4), 8 "
                   "qubits). UCCSD/JW is deliberately not added -- a "
                   "pinned circuit exists, but UCCSD on H2O has been "
                   "slow to run before and this cell's cost is not yet "
                   "confirmed acceptable.",
    ))

    # --- Optimizer axis, continued: tUPS at its default 2 layers. Kept
    # apart from the block above so appending it doesn't renumber the
    # rows in between; its COBYLA row is the mapper axis's JW tUPS row
    # and dedupes away. ---
    for optimizer in OPTIMIZERS:
        rows.append(row(
            mapper="JW", ansatz="tUPS", optimizer=optimizer,
            extra_note=f"Optimizer axis: {optimizer} on tUPS.",
        ))

    # --- TN-VQE on tUPS, at the TN-layers value that matters most, under
    # both mappers: does the TN-VQE advantage carry over to a chemistry
    # ansatz? Compared against the mapper axis's VQE tUPS rows. ---
    for mapper in ("JW", "MolMap_sb"):
        rows.append(row(
            mapper=mapper, ansatz="tUPS", mode="both", layers_network=2,
            extra_note=f"TN-VQE on tUPS: TN_Layers_Network=2, {mapper}.",
        ))

    # --- Richer system, continued: tUPS on H2O under both mappers. Its
    # circuits come from regenerate_spinblock_mol_map.py --h2o-tups. ---
    for mapper in ("JW", "MolMap_sb"):
        rows.append(row(
            mapper=mapper, ansatz="tUPS", cell=h2o_6_31g,
            extra_note=f"Richer system: H2O/6-31g tUPS, {mapper}.",
        ))

    # --- Entangler topology, continued: each family under the other's
    # default, so both sca and reverse_linear are seen on both. ---
    for ansatz, entanglement in (("RealAmplitudes", "sca"), ("rzryrz", "reverse_linear")):
        rows.append(row(
            mapper="JW", ansatz=ansatz, entanglement=entanglement,
            extra_note=f"Entangler-topology axis: {ansatz} with "
                       f"'{entanglement}' entanglement instead of its own default.",
        ))

    # --- TN-VQE on tUPS, continued: the rest of the TN-layers sweep, so
    # tUPS gets the same layers comparison RealAmplitudes has. ---
    for mapper in ("JW", "MolMap_sb"):
        for layers in tn_layers_sweep:
            if layers == 2:
                continue
            rows.append(row(
                mapper=mapper, ansatz="tUPS", mode="both", layers_network=layers,
                extra_note=f"TN-VQE on tUPS: TN_Layers_Network={layers}, {mapper}.",
            ))

    # --- Start point: the hardware-efficient families' ansatz-comparison
    # rows again, from hf-approx plus a large seeded kick (see
    # PHI_INIT_HF_APPROX_KICK). ---
    for ansatz in sorted(HF_APPROX_ANSATZE):
        for mapper in ("JW", "MolMap_sb"):
            rows.append(row(
                mapper=mapper, ansatz=ansatz, phi_init_tag=PHI_INIT_HF_APPROX_KICK,
                extra_note=f"Start-point axis: {ansatz}, {mapper}, from "
                           f"{PHI_INIT_HF_APPROX_KICK} instead of hf-approx.",
            ))

    # --- TN-VQE with the optimizers that converge. COBYLA stalls under shot
    # noise, so the COBYLA TN-VQE rows above cannot say whether the network
    # helps; SPSA and ExcitationSolve reach FCI on tUPS. MolMap_sb because
    # its circuits are the shallow ones a noisy backend can run; JW tUPS at
    # 2 layers pairs with the optimizer axis's tUPS rows. ---
    for optimizer in ("SPSA", "ExcitationSolve"):
        for ansatz in ("RealAmplitudes", "tUPS"):
            rows.append(row(
                mapper="MolMap_sb", ansatz=ansatz, optimizer=optimizer,
                extra_note=f"{optimizer} reference for TN-VQE: VQE, {ansatz}, MolMap_sb.",
            ))
            for layers in tn_layers_sweep:
                rows.append(row(
                    mapper="MolMap_sb", ansatz=ansatz, optimizer=optimizer, mode="both",
                    layers_network=layers,
                    extra_note=f"TN-VQE with {optimizer}: {ansatz}, MolMap_sb, "
                               f"TN_Layers_Network={layers}.",
                ))
        rows.append(row(
            mapper="JW", ansatz="tUPS", optimizer=optimizer, mode="both", layers_network=2,
            extra_note=f"TN-VQE with {optimizer}: tUPS, JW, TN_Layers_Network=2.",
        ))

    # --- tUPS reps x TN layers, MolMap_sb. 1-layer tUPS cannot reach FCI on
    # its own, so it asks whether the network makes up for a layer; 3
    # layers checks nothing changes where the circuit already suffices.
    # ExcitationSolve throughout (2 layers is the block above); SPSA on 1
    # layer, so a network effect there is not an optimizer artefact. ---
    for optimizer, reps_sweep in (("ExcitationSolve", (1, 3)), ("SPSA", (1,))):
        for tups_reps in reps_sweep:
            rows.append(row(
                mapper="MolMap_sb", ansatz="tUPS", reps=tups_reps, optimizer=optimizer,
                extra_note=f"tUPS reps x TN layers: VQE, {tups_reps} layer(s), {optimizer}.",
            ))
            for layers in tn_layers_sweep:
                rows.append(row(
                    mapper="MolMap_sb", ansatz="tUPS", reps=tups_reps,
                    optimizer=optimizer, mode="both", layers_network=layers,
                    extra_note=f"tUPS reps x TN layers: {tups_reps} layer(s), "
                               f"TN_Layers_Network={layers}, {optimizer}.",
                ))

    # --- Noisy simulator: aer_simulator rows repeated on the hardware
    # device's offline snapshot, each pairing a TN-VQE row with the VQE row
    # it improved on. MolMap_sb only: its circuits are the shallow ones
    # (6-118 two-qubit gates on the device against 586-620 for the JW
    # chemistry circuits). The first row is the pilot. ---
    def noisy(retired: bool = False, **kwargs) -> None:
        rows.append(row(
            mapper="MolMap_sb", backend_platform=NOISY_SIMULATOR,
            extra_note=f"Noisy simulator ({NOISY_SIMULATOR}): " + kwargs.pop("note"),
            **kwargs,
        ))
        if retired:
            rows[-1][RETIRED] = "1"

    noisy(ansatz="RealAmplitudes", optimizer="ExcitationSolve",
          note="VQE baseline for the TN-VQE gain on RealAmplitudes.")
    noisy(ansatz="RealAmplitudes", optimizer="ExcitationSolve", mode="both", layers_network=2,
          note="does the TN-VQE gain on RealAmplitudes survive noise?")
    # Retired: its noiseless twin ends at the local minimum case 92 already
    # covers, so a noisy SPSA run there adds nothing for its cost.
    noisy(ansatz="RealAmplitudes", optimizer="SPSA", retired=True,
          note="VQE baseline, SPSA.")
    noisy(ansatz="RealAmplitudes", optimizer="SPSA", mode="both", layers_network=3,
          note="the TN-VQE gain on RealAmplitudes under SPSA.")
    noisy(ansatz="tUPS", reps=1, optimizer="ExcitationSolve",
          note="1-layer tUPS, VQE.")
    noisy(ansatz="tUPS", reps=1, optimizer="ExcitationSolve", mode="both", layers_network=2,
          note="can the network stand in for a tUPS layer when depth costs noise?")
    noisy(ansatz="tUPS", reps=2, optimizer="ExcitationSolve",
          note="2-layer tUPS, VQE: the depth the network stands in for.")
    noisy(ansatz="RealAmplitudes", optimizer="COBYLA",
          note="tn-vqe's default optimizer, as a reference.")

    # --- The tUPS noisy rows again at 18 sweeps: the 1-layer TN-VQE run was
    # still descending at 6, so this separates the cap from what device
    # noise does to the optimum. ---
    for kwargs in (dict(reps=1), dict(reps=1, mode="both", layers_network=2), dict(reps=2)):
        noisy(ansatz="tUPS", optimizer="ExcitationSolve", noisy_sweeps=18,
              note="18 sweeps instead of 6, to check the cap.", **kwargs)

    # --- The same shots spent three ways on the row shot noise limits most,
    # 1-layer tUPS TN-VQE: 18 sweeps of minimal fits (case 101), 6 sweeps
    # fitting each parameter from 18 points, or 6 sweeps at 4x the shots. ---
    tups1_tn = dict(ansatz="tUPS", reps=1, optimizer="ExcitationSolve", mode="both",
                    layers_network=2)
    noisy(**tups1_tn, excitationsolve_samples=18,
          note="6 sweeps, each parameter fitted from 18 points.")
    noisy(**tups1_tn, shots=4 * SHOTS, note=f"6 sweeps at {4 * SHOTS} shots.")

    # --- Fewer shots on the two noisy TN-VQE rows: the remaining gap there is
    # device noise moving the minimum, not shot noise, so a quarter or half
    # of the shots may find the same parameters for a fraction of the cost. ---
    ra_tn = dict(ansatz="RealAmplitudes", optimizer="ExcitationSolve", mode="both",
                 layers_network=2)
    for kwargs in (tups1_tn, ra_tn):
        for shots in (SHOTS // 2, SHOTS // 4):
            noisy(**kwargs, shots=shots, note=f"6 sweeps at {shots} shots.")

    # --- Network-only controls for every TN-VQE configuration that lacks
    # one: the same frozen circuit and start, theta alone. Exact and
    # noise-free, so one row covers every TN-VQE row sharing (mapper,
    # circuit, start, TN layers), whatever its optimizer, shots or backend. ---
    for mapper, tups_reps in (("JW", 2), ("MolMap_sb", 1), ("MolMap_sb", 2), ("MolMap_sb", 3)):
        for layers in tn_layers_sweep:
            rows.append(row(
                mapper=mapper, ansatz="tUPS", reps=tups_reps, mode="network",
                layers_network=layers,
                extra_note=f"Network-only control: tUPS {tups_reps} layer(s), {mapper}, "
                           f"TN_Layers_Network={layers}.",
            ))

    # --- RealAmplitudes TN-VQE at 12,500 shots (case 108) was still
    # descending at 6 sweeps; the same row at 18. ---
    noisy(**ra_tn, shots=SHOTS // 4, noisy_sweeps=18,
          note=f"18 sweeps at {SHOTS // 4} shots, to check convergence.")

    # --- Case 108 with tn-vqe's tensored readout correction: checks the
    # feature on Cebule, and what it does, before hardware case 2 uses it. ---
    noisy(**ra_tn, shots=SHOTS // 4, error_mitigation=MITIGATION_READOUT,
          note=f"6 sweeps at {SHOTS // 4} shots with tensored readout correction.")

    # --- The five hardware runs on fake_aachen, as hardware_runs.csv defines
    # them (readout correction, device shots), in case they move to
    # ibm_aachen: cases 92, 108, 96, 97 and 98 in that order. ---
    hardware_runs = (
        dict(ansatz="RealAmplitudes"),
        dict(ansatz="RealAmplitudes", mode="both", layers_network=2),
        dict(ansatz="tUPS", reps=1),
        dict(ansatz="tUPS", reps=1, mode="both", layers_network=2),
        dict(ansatz="tUPS", reps=2),
    )

    def as_hardware(
        backend: str, shot_fraction: float = 1.0,
        sweeps: int = NOISY_EXCITATIONSOLVE_SWEEPS, note: str = "", **kwargs,
    ) -> dict[str, str]:
        shots = int(_device_shots(kwargs["ansatz"]) * shot_fraction)
        more_sweeps = f" {sweeps} sweeps." if sweeps != NOISY_EXCITATIONSOLVE_SWEEPS else ""
        # aer_simulator has no readout error to correct.
        corrected = backend != backend_aer
        return row(
            mapper="MolMap_sb", optimizer="ExcitationSolve",
            backend_platform=backend, shots=shots,
            error_mitigation=MITIGATION_READOUT if corrected else MITIGATION_NONE,
            cap_sweeps=True, noisy_sweeps=sweeps,
            extra_note=(f"Noisy simulator ({backend}): a hardware run with tensored "
                        f"readout correction at {shots} shots." if corrected
                        else f"{backend}: a hardware run at {shots} shots, uncorrected.")
                       + more_sweeps + note,
            **kwargs,
        )

    for kwargs in hardware_runs:
        rows.append(as_hardware(NOISY_SIMULATOR_AACHEN, **kwargs))

    # --- The same on fake_berlin, so each Berlin hardware run has a twin
    # that differs from it only in the device. Hardware case 2's is case 122. ---
    for kwargs in hardware_runs[:1] + hardware_runs[2:]:
        rows.append(as_hardware(NOISY_SIMULATOR, **kwargs))

    # --- The five hardware runs at half the device shots, on all three
    # backends, to see whether the hardware runs can be bought cheaper. ---
    for backend_half in (backend_aer, NOISY_SIMULATOR, NOISY_SIMULATOR_AACHEN):
        for kwargs in hardware_runs:
            rows.append(as_hardware(backend_half, shot_fraction=0.5, **kwargs))

    # --- The five hardware runs at the device shots and 18 sweeps, on all
    # three backends: whether the 6-sweep cap stops any of them short. ---
    for backend_long in (backend_aer, NOISY_SIMULATOR, NOISY_SIMULATOR_AACHEN):
        for kwargs in hardware_runs:
            rows.append(as_hardware(backend_long, sweeps=18, **kwargs))

    # --- Noiseless references at the shots of the fake_berlin rows that ran at
    # other counts (cases 104-108): shot noise moves where a run ends, so each
    # is compared against aer_simulator at its own shots, at full budget like
    # the other references. ---
    for kwargs, counts in ((tups1_tn, (4 * SHOTS, SHOTS // 2, SHOTS // 4)),
                           (ra_tn, (SHOTS // 2, SHOTS // 4))):
        for shots in counts:
            rows.append(row(
                mapper="MolMap_sb", shots=shots,
                extra_note=f"Noiseless reference at {shots} shots for the "
                           f"{NOISY_SIMULATOR} row at that count.",
                **kwargs,
            ))

    # --- H2O/6-31g CAS(4,4): TN-VQE and ExcitationSolve on the cell's
    # RealAmplitudes and tUPS rows, under both mappers. TN-VQE with
    # ExcitationSolve under JW is left out: its H2 twin at the same width
    # (8 qubits, 4 spatial orbitals; case 79) ran too long to finish. ---
    h2o_tn_layers = 2
    for mapper in ("JW", "MolMap_sb"):
        for ansatz in ("RealAmplitudes", "tUPS"):
            h2o = dict(mapper=mapper, ansatz=ansatz, cell=h2o_6_31g)
            label = f"H2O/6-31g {ansatz}, {mapper}"
            rows.append(row(**h2o, optimizer="ExcitationSolve",
                            extra_note=f"Richer system: {label}, ExcitationSolve."))
            rows.append(row(**h2o, mode="both", layers_network=h2o_tn_layers,
                            extra_note=f"Richer system: {label}, TN-VQE."))
            if mapper != "JW":
                rows.append(row(**h2o, optimizer="ExcitationSolve", mode="both",
                                layers_network=h2o_tn_layers,
                                extra_note=f"Richer system: {label}, TN-VQE, "
                                           f"ExcitationSolve."))
            rows.append(row(**h2o, mode="network", layers_network=h2o_tn_layers,
                            extra_note=f"Network-only control: {label}, "
                                       f"TN_Layers_Network={h2o_tn_layers}."))

    # --- 2-layer tUPS TN-VQE (2 TN layers) at 18 sweeps on all three
    # backends, readout corrected where there is readout error to correct. ---
    for backend_tups2 in (backend_aer, NOISY_SIMULATOR, NOISY_SIMULATOR_AACHEN):
        corrected = backend_tups2 != backend_aer
        rows.append(row(
            mapper="MolMap_sb", ansatz="tUPS", reps=2, optimizer="ExcitationSolve",
            mode="both", layers_network=2, backend_platform=backend_tups2,
            shots=SHOTS, noisy_sweeps=18, cap_sweeps=True,
            error_mitigation=MITIGATION_READOUT if corrected else MITIGATION_NONE,
            extra_note=f"2-layer tUPS TN-VQE at 18 sweeps on {backend_tups2}"
                       + (", with tensored readout correction." if corrected else "."),
        ))

    # --- The hardware runs on fake_aachen, each started from its full-budget
    # noiseless run: how many sweeps a warm start needs. TN-VQE first, then
    # VQE, the order they were added in. ---
    warm_starts = ((hardware_runs[1], 73), (hardware_runs[3], 82),
                   (hardware_runs[0], 71), (hardware_runs[2], 80), (hardware_runs[4], 75))
    for kwargs, source_case in warm_starts:
        rows.append(as_hardware(
            NOISY_SIMULATOR_AACHEN, **kwargs,
            phi_init_tag=f"converged(case={source_case})",
            converged_params=_converged_params_ref(source_case),
            note=f" Warm start from case {source_case}'s final "
                 + ("phi and theta." if kwargs.get("mode") == "both" else "phi."),
        ))

    # --- The two TN-VQE hardware runs with a 1-layer network instead of 2,
    # on both noisy simulators: does the second layer earn its cost there? ---
    for backend_one_layer in (NOISY_SIMULATOR, NOISY_SIMULATOR_AACHEN):
        for kwargs in (hardware_runs[1], hardware_runs[3]):
            rows.append(as_hardware(backend_one_layer, **{**kwargs, "layers_network": 1},
                                    note=" 1 TN layer instead of the hardware run's 2."))

    # --- And with a 3-layer network: does a third layer help further? ---
    for backend_three_layers in (NOISY_SIMULATOR, NOISY_SIMULATOR_AACHEN):
        for kwargs in (hardware_runs[1], hardware_runs[3]):
            rows.append(as_hardware(backend_three_layers, **{**kwargs, "layers_network": 3},
                                    note=" 3 TN layers instead of the hardware run's 2."))

    # --- The five hardware runs on fake_berlin as the device will run them,
    # independent evaluations batched into one job: the jobs they really
    # submit. ---
    for kwargs in hardware_runs:
        rows.append(as_hardware(NOISY_SIMULATOR, **kwargs, reduce_job_submissions=True,
                                note=" Independent evaluations batched into one job."))

    # --- The same at 12 sweeps, the hardware runs' cap: at 6, 1-layer tUPS
    # TN-VQE stops well short of its plateau (cases 155 and 160). ---
    for kwargs in hardware_runs:
        rows.append(as_hardware(NOISY_SIMULATOR, **kwargs, sweeps=HARDWARE_SWEEPS,
                                reduce_job_submissions=True,
                                note=" Independent evaluations batched into one job."))

    # --- Each resumed hardware run's twin: its 12-sweep twin resumed from its
    # own parameters at the sweep the device stopped at, so stitched compares
    # with stitched and the uninterrupted twin shows what resuming costs. ---
    for hardware_case, (twin_case, _, sweep) in HARDWARE_RESUMED.items():
        kwargs = hardware_runs[int(hardware_case) - 1]
        rows.append(as_hardware(
            NOISY_SIMULATOR, **kwargs, sweeps=HARDWARE_SWEEPS - sweep,
            reduce_job_submissions=True,
            phi_init_tag=f"converged(case={twin_case}, sweep={sweep})",
            converged_params=_converged_params_ref(f"{twin_case}_sweep{sweep}"),
            note=f" Independent evaluations batched into one job. Resumes case "
                 f"{twin_case} from its sweep {sweep}: the twin of resumed hardware "
                 f"case {hardware_case}.",
        ))

    # --- Each layout probe's twin: its hardware run cut to the probe's sweeps. ---
    for hardware_case, (run, sweeps) in HARDWARE_PROBES.items():
        rows.append(as_hardware(
            NOISY_SIMULATOR, **hardware_runs[run - 1], sweeps=sweeps,
            reduce_job_submissions=True,
            note=f" Independent evaluations batched into one job. {_probe_twin_note(hardware_case)}",
        ))

    return rows


# Sweeps each hardware run is given: enough for 1-layer tUPS TN-VQE to reach
# its plateau on fake_berlin, the same for every run so the methods compare
# at one cap.
HARDWARE_SWEEPS = 12

# Warm-start parameters, frozen from a collected run so a row stays
# reproducible after its results file changes.
CONVERGED_PARAMS_DIR = campaign.DIR / "converged_params"


def freeze_converged_params(
    spec: str, record_path: pathlib.Path | None = None, name: str | None = None,
) -> pathlib.Path:
    """Write a collected run's phi and theta to CONVERGED_PARAMS_DIR.

    `spec` is CASE_ID, for the run's final parameters, or CASE_ID@SWEEP,
    for those at the end of that sweep. The run is read from
    `record_path` (default: the targeted screen's results) and written
    as `<name>.json` (default: case_<CASE_ID>[_sweep<SWEEP>]).
    """
    case_id, _, sweep = spec.partition("@")
    path = record_path or campaign.RESULTS_DIR / f"{_TARGETED_PATH.stem}.ndjson"
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    record = next((r for r in reversed(records) if str(r["Case_ID"]) == case_id), None)
    if record is None:
        raise SystemExit(f"--freeze-params {spec}: no collected run of that case in {path.name}")
    phi, theta = record["phi"], record["theta"]
    if sweep:
        params = record["sweep_params"][int(sweep)]
        n_phi = len(phi)
        phi = params[:n_phi]
        # TN-VQE theta is flat, so it reads straight off the end; VQE has none.
        theta = params[n_phi:] or theta
    out = CONVERGED_PARAMS_DIR / f"{name or 'case_' + case_id + (f'_sweep{sweep}' if sweep else '')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "source_case": case_id, "task_id": record["task_id"],
        "backend": record.get("Backend"), **({"sweep": int(sweep)} if sweep else {}),
        "phi": phi, "theta": theta,
    }, indent=1) + "\n")
    return out


def _converged_params_ref(name: int | str) -> tuple[str, str]:
    """(Converged_Params_File, Converged_Params_SHA256) for a frozen run:
    a case id, or the frozen file's name after `case_`."""
    path = CONVERGED_PARAMS_DIR / (f"case_{name}.json" if not str(name).startswith("hardware_")
                                   else f"{name}.json")
    if not path.exists():
        raise SystemExit(f"{path.name} is missing: run build_matrix.py "
                         f"--freeze-params first")
    return (str(path.relative_to(_REPO_ROOT)),
            hashlib.sha256(path.read_bytes()).hexdigest()[:12])


# The fake_berlin rows the device repeats, and why each is there: the
# hardware runs at HARDWARE_SWEEPS, batched and readout corrected.
HARDWARE_REPEATS = (
    (202, "RealAmplitudes VQE: the baseline for the TN-VQE gain on a "
         "hardware-efficient circuit."),
    (203, "RealAmplitudes TN-VQE (2 TN layers): does that gain survive the device?"),
    (204, "1-layer tUPS VQE: the baseline for the TN-VQE gain on a chemistry circuit."),
    (205, "1-layer tUPS TN-VQE (2 TN layers): can the network stand in for a "
         "tUPS layer on the device?"),
    (206, "2-layer tUPS VQE: the depth the network stands in for."),
)
HARDWARE_FIELDNAMES = [*FIELDNAMES[:-1], "Repeats_Case_ID", "Initial_Layout", FIELDNAMES[-1]]

# Physical qubits on the device for a hardware case, one per logical qubit;
# a case not listed lets the transpiler choose. The device's error rates
# change between calibrations, so the twins carry no layout.
HARDWARE_INITIAL_LAYOUTS: dict[str, list[int]] = {"7": [70, 80, 71, 81], "8": [102, 103, 93, 83]}

# Short hardware runs pinned to physical qubits, to read a region's damping
# against its calibration: hardware case -> (the hardware case it shortens,
# sweeps). Appended to hardware_runs.csv after the resumed runs.
HARDWARE_PROBES = {"7": (5, 3)}


# Hardware runs repeated in full, as hardware case -> the hardware case it
# reruns. Appended after the layout probes; a rerun differs from its run only
# in Initial_Layout.
HARDWARE_RERUNS = {"8": "2"}


def _probe_twin_note(hardware_case: str) -> str:
    return f"The twin of layout probe hardware case {hardware_case}."

# Hardware runs that failed partway and are resumed, as hardware case ->
# (its HARDWARE_REPEATS twin, the failed attempt, the last sweep it
# completed). The attempt's parameters at that sweep come from a replay of
# its IBM workload files, frozen as hardware_case_<N>_<attempt>_sweep<S>.json;
# the resumed run repeats the twin resumed the same way, and is appended to
# hardware_runs.csv.
HARDWARE_RESUMED = {"2": (203, "try1", 2)}


def build_hardware_runs() -> list[dict[str, str]]:
    """The ibm_phoenix runs: each a fake_berlin row of the targeted screen,
    unchanged but for the device.

    Copied rather than rebuilt so a hardware result can only differ from
    its simulator twin in what the device does. The twins already carry
    the readout correction, device shots and batching; setting them again
    here keeps a twin that lacks one from passing as the device's run.
    """
    screen = {row["Case_ID"]: row for row in numbered_targeted_screen()}

    def on_device(source: dict[str, str], case_id: str, why: str) -> dict[str, str]:
        if source["Backend_Platform"] != NOISY_SIMULATOR:
            raise ValueError(f"case {case_id} is not a {NOISY_SIMULATOR} row")
        shots = _device_shots(source["Ansatz"])
        return {
            **source,
            "Case_ID": "",
            "Stage": "hardware",
            "Backend_Platform": BACKEND_PLATFORM_TN,
            "Shots": str(shots),
            "Error_Mitigation": MITIGATION_READOUT,
            "Reduce_Job_Submissions": "true",
            "Repeats_Case_ID": case_id,
            "Initial_Layout": "",
            "Notes": (f"Hardware ({BACKEND_PLATFORM_TN}), repeating "
                      f"{_TARGETED_PATH.name} case {case_id} on the device: tensored "
                      f"readout correction, {shots} shots, independent evaluations "
                      f"batched into one job. {why}"),
        }

    rows = [on_device(screen[str(case_id)], str(case_id), why)
            for case_id, why in HARDWARE_REPEATS]
    for hardware_case, (twin_case, attempt, sweep) in HARDWARE_RESUMED.items():
        tag = f"converged(case={twin_case}, sweep={sweep})"
        twin = next(r for r in screen.values() if r["Phi_Init"] == tag)
        start = _converged_params_ref(f"hardware_case_{hardware_case}_{attempt}_sweep{sweep}")
        rows.append({
            **on_device(twin, twin["Case_ID"],
                        f"Resumes hardware case {hardware_case}, whose {attempt} failed "
                        f"after sweep {sweep}, from its parameters there (replayed from "
                        f"the attempt's IBM workload files), for the remaining "
                        f"{HARDWARE_SWEEPS - sweep} sweeps."),
            "Phi_Init": f"resumed(hardware case={hardware_case}, {attempt}, sweep={sweep})",
            "Converged_Params_File": start[0],
            "Converged_Params_SHA256": start[1],
        })
    for hardware_case, (run, sweeps) in HARDWARE_PROBES.items():
        if hardware_case != str(len(rows) + 1):
            raise ValueError(f"layout probe {hardware_case} would be hardware case {len(rows) + 1}")
        twin = next(r for r in screen.values() if _probe_twin_note(hardware_case) in r["Notes"])
        rows.append(on_device(twin, twin["Case_ID"],
                              f"Hardware case {run} cut to {sweeps} sweeps on pinned qubits, "
                              f"to compare the region's damping with its calibration."))
    for hardware_case, run in HARDWARE_RERUNS.items():
        if hardware_case != str(len(rows) + 1):
            raise ValueError(f"rerun {hardware_case} would be hardware case {len(rows) + 1}")
        twin_case, why = HARDWARE_REPEATS[int(run) - 1]
        rows.append(on_device(screen[str(twin_case)], str(twin_case),
                              f"Hardware case {run} rerun from the start on pinned qubits. {why}"))
    # write_csv numbers the rows from 1 in this order.
    for number, row in enumerate(rows, start=1):
        layout = HARDWARE_INITIAL_LAYOUTS.get(str(number))
        if layout is not None:
            if len(layout) != int(row["N_Qubit"]):
                raise ValueError(f"hardware case {number}: initial layout {layout} "
                                 f"for a {row['N_Qubit']}-qubit circuit")
            row["Initial_Layout"] = json.dumps(layout)
    return rows


def write_csv(
    path: pathlib.Path, rows: list[dict[str, str]], renumber: bool = True,
    fieldnames: list[str] = FIELDNAMES,
) -> None:
    _write_csv(path, rows, fieldnames, renumber=renumber)


def summarize(rows: list[dict[str, str]]) -> None:
    qubits = sorted({int(r["N_Qubit"]) for r in rows})
    print(f"  {len(rows)} rows, qubit counts {qubits[0]}-{qubits[-1]}")
    for mapper in sorted({r["Mapper"] for r in rows}):
        subset = [r for r in rows if r["Mapper"] == mapper]
        inferred = sum(1 for r in subset if r["N_Qubit_Source"] == "mol_map_inferred")
        suffix = f" ({inferred} qubit counts inferred, not from a real MOL_MAP run)" if inferred else ""
        print(f"    {mapper}: {len(subset)} rows{suffix}")
    controls = [r for r in rows if r["Method"] == "TN"]
    if controls:
        print(f"    {len(controls)} zero-QPU classical-only controls "
              f"(Method='TN')")
    families = sorted({r["TN_Ansatz"] for r in rows if not r["TN_Ansatz"].startswith("n/a")})
    if families:
        print(f"    TN families: {', '.join(families)}")
    # The factorial axes, so a change to one of them shows up in the run
    # output rather than only in the file.
    for label, column in (
        ("chemistry cells", None), ("ansaetze", "Ansatz"),
        ("optimizers", "Optimizer"), ("measurement", "Measurement_Method"),
        ("backends", "Backend_Platform"),
    ):
        if column is None:
            cells = {(r["Molecule"], r["Basis"], r["Mapper"]) for r in rows}
            print(f"    {len(cells)} {label}: "
                  + ", ".join("/".join(c) for c in sorted(cells)))
            continue
        values = sorted({r[column] for r in rows if not r[column].startswith("n/a")})
        print(f"    {len(values)} {label}: {', '.join(values)}")
    blocked = [
        r for r in rows
        if (r["Molecule"], r["Basis"], r["Mapper"]) in SIMULATION_INFEASIBLE
    ]
    if blocked:
        cells = sorted({(r["Molecule"], r["Basis"], r["Mapper"]) for r in blocked})
        print(f"    {len(rows) - len(blocked)} runnable; {len(blocked)} in "
              f"{len(cells)} cell(s) cannot be run here:")
        for cell in cells:
            print(f"      {'/'.join(cell)}: {SIMULATION_INFEASIBLE[cell]}")


def _read_source_matrix(path: pathlib.Path | None) -> list[dict[str, str]]:
    """The matrix a stage-3 arm refines a Case_ID from."""
    if path is None:
        raise SystemExit(
            "stage 3 needs --from SOURCE_CSV: a refinement row refines a "
            "specific converged run, and there is nothing to point at until "
            "that run has converged"
        )
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _parse_refinements(pairs: list[str]) -> dict[str, pathlib.Path]:
    if not pairs:
        raise SystemExit(
            "stage 3 needs at least one --refine CASE_ID=PARAMS_FILE. Which rows "
            "deserve refinement -- best energy, widest spread against the "
            "classical reference, or one per molecule -- should be decided and "
            "written down before the source run converges, not chosen "
            "afterwards from the results"
        )
    refinements: dict[str, pathlib.Path] = {}
    for pair in pairs:
        case_id, _, params = pair.partition("=")
        if not params:
            raise SystemExit(f"--refine wants CASE_ID=PARAMS_FILE; got {pair!r}")
        refinements[case_id] = pathlib.Path(params)
    return refinements


def _require_precision(precision: float | None) -> float:
    if precision is None:
        raise SystemExit(
            "stage 3 needs --precision SIGMA (Hartree). It is not a column to be "
            "filled in later: sigma sets what the arm costs and what it can "
            "conclude. Chemical accuracy is ~1.6e-3 Ha, and an energy quoted to "
            "+/-0.1 Ha cannot distinguish basis sets, ansaetze or mappers -- which "
            "is the campaign's whole purpose. Do not inherit a service default: "
            "those are set for general use and are far looser than chemistry needs"
        )
    if precision <= 0:
        raise SystemExit(f"--precision must be positive; got {precision}")
    return precision


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--stage", choices=["targeted", "hardware", "3"], default="targeted",
    )
    parser.add_argument(
        "--from", dest="source", type=pathlib.Path, default=None,
        help="stage 3 only: the matrix whose converged rows are being refined",
    )
    parser.add_argument(
        "--refine", action="append", default=[], metavar="CASE_ID=PARAMS_FILE",
        help=(
            "stage 3 only: refine this Case_ID, using the converged "
            "theta/phi in PARAMS_FILE. Repeatable."
        ),
    )
    parser.add_argument(
        "--precision", type=float, default=None, metavar="SIGMA",
        help=(
            "stage 3 only: QESEM target precision in Hartree. No default -- it "
            "sets what the arm costs AND what it can conclude, so it has to be "
            "chosen. Chemical accuracy is ~1.6e-3 Ha; sampling cost scales as "
            "1/sigma^2, so a loose sigma buys a mitigation demonstration and a "
            "tight one buys a chemistry result"
        ),
    )
    parser.add_argument(
        "--execution-mode", choices=["batch", "session"], default="batch",
        help="stage 3 only: QESEM QPU reservation strategy (batch releases the "
             "QPU during classical steps, and is cheaper)",
    )
    parser.add_argument(
        "--freeze-params", action="append", default=[], metavar="CASE_ID[@SWEEP]",
        help="write a collected run's final phi and theta, or those at the end of "
             "SWEEP, to converged_params/ for a warm-started row, then exit. "
             "Repeatable.",
    )
    parser.add_argument(
        "--record", type=pathlib.Path, default=None,
        help="--freeze-params only: read the run from this results file instead",
    )
    parser.add_argument(
        "--name", default=None,
        help="--freeze-params only: the frozen file's name, without .json",
    )
    parser.add_argument("-o", "--output", type=pathlib.Path, default=None)
    args = parser.parse_args()
    if args.freeze_params:
        for case_id in args.freeze_params:
            out = freeze_converged_params(case_id, args.record, args.name)
            print(f"Wrote {out.relative_to(_REPO_ROOT)}")
        return

    renumber = True
    fieldnames = FIELDNAMES
    if args.stage == "targeted":
        rows = numbered_targeted_screen()
        renumber = False
        path = args.output or _TARGETED_PATH
    elif args.stage == "hardware":
        rows = build_hardware_runs()
        fieldnames = HARDWARE_FIELDNAMES
        path = args.output or _HARDWARE_PATH
    else:
        rows = build_stage3(
            _read_source_matrix(args.source),
            _parse_refinements(args.refine),
            _require_precision(args.precision),
            args.execution_mode,
        )
        path = args.output or _STAGE3_PATH

    write_csv(path, rows, renumber=renumber, fieldnames=fieldnames)
    # -o may point anywhere, so only shorten paths that are really inside
    # the repo.
    shown = path.relative_to(_REPO_ROOT) if path.is_relative_to(_REPO_ROOT) else path
    print(f"Wrote {shown}")
    summarize(rows)


if __name__ == "__main__":
    main()
