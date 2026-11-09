# [Adaptive Operational-Flexibility Benchmark v2](@id adaptive-operational-flexibility-v2)

## Purpose

This compact solver-backed benchmark checks that the adaptive feedback contract can
distinguish an operational-flexibility deficit from the Maryland r03 spatial
capacity mismatch. Planning and realization use pinned benchmark artifacts; the
parent and child operational metrics come from HOPE PCM solves with HiGHS. It is
not yet a full-scale Maryland flexibility study.

The benchmark protects one important decision rule: an agent must not repeat a
successful spatial remedy when the new evidence identifies a different physical
mechanism.

## Parent iteration

The first iteration deliberately passes coarse planning and realization checks:

| Evidence | Recorded value | Interpretation |
| --- | ---: | --- |
| Planning load shedding | 0 MWh | Planning is energy-adequate |
| Planning reserve position | +50 MW | Nominal planning reserve is positive |
| New generation | 200 MW NGCC in PEPCO | Capacity exceeds the 150 MW peak and is already in the relevant zone |
| Unplaced generation | 0 MW | Realization is complete |
| PCM solver status | OPTIMAL for both compact solves | This is not a solver failure |
| PCM load shedding | 80 MWh in the final hour | The 10%/hour NGCC ramp limit, not installed capacity, causes the shortfall |
| PCM reserve shortage | 0 MWh | The benchmark isolates chronological ramping rather than a reserve-product requirement |
| Accepted variants | 0 of 4 | The pinned operational gate fails |

Because planning is adequate, all capacity is placed, the generation build is
already in PEPCO, and no congestion or policy violation is recorded, the ordered
classifier assigns `OPERATIONAL_FLEXIBILITY_DEFICIT` using the PCM
reserve/flexibility evidence.

## Controlled revision

The benchmark proposes exactly one catalog action:

```text
enable_storage_flexibility_candidate
storage_candidates_enabled: false -> true
```

The proposal requires human approval. It holds fixed the planning reserve
margin, VOLL, demand, RPS fraction, generation zones, generation technologies,
transmission eligibility, storage duration, and both acceptance thresholds.
The action therefore cannot obtain a pass by moving generation, increasing
demand-side penalties, enabling transmission, or weakening a gate.

The action catalog rejects the r03 zone-eligibility action for this diagnosis.
This is an explicit regression check against remedy repetition.

## Child iteration

The approved child records one 100 MW / 400 MWh four-hour battery in PEPCO.
The realization places all 100 MW, and PCM records positive battery charging and
discharging. Ramp-induced load shedding falls from 80 MWh to zero, all four
contract members pass, and the progress assessment reports
`TARGET_MET` using the action-specific reserve-shortage and load-shedding
metrics. No rollback is created, and explicit selection of `least_cost` closes
the study as `ACCEPTED`.

## What this benchmark establishes

- Different evidence produces a different failure class and remedy than r03.
- Planning adequacy, realization feasibility, solver feasibility, and PCM
  acceptance remain separate concepts.
- Storage build, placement, and dispatch are explicit evidence rather than an
  inference from the terminal result.
- The proposal preserves held-fixed controls and the human approval boundary.
- Parent/child progress uses action-specific metrics and completes without a
  rollback only when the target is met.
- The two-iteration lineage still requires explicit realization selection.

## Maryland-scale validation

The slower Maryland chronology now reuses this diagnosis and feedback contract
without changing the agent protocol. A declared PEPCO demand/transfer event
causes all four parent realizations to fail despite optimal PCM solves. An
explicit 1,000 MW / 4,000 MWh storage child restores zero shedding for the
`least_cost` realization and records positive charge and discharge. See
[Maryland Chronological Operational-Flexibility Benchmark v1](@ref
md-chronological-operational-flexibility-v1) for assumptions, measured results,
and limitations.

The compact case remains the fast continuous-integration regression. The
Maryland case is a slower scientific validation tier and should not replace it.

The executable regression is
`test/test-adaptive-operational-flexibility-v2.jl`; its pinned study contract is
`test/fixtures/adaptive_study_v2/md_operational_flexibility_study.yml`.
