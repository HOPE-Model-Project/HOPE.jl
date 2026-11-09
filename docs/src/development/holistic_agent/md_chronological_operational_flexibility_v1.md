# [Maryland Chronological Operational-Flexibility Benchmark v1](@id md-chronological-operational-flexibility-v1)

## Question

Can a zonal GTEP plan be nominally capacity-adequate and spatially realized,
yet fail a nodal chronological PCM assessment during a short demand and
transfer contingency? If so, can an explicit storage feedback action resolve
the failure without changing the thermal plan or weakening acceptance gates?

This benchmark answers both questions with the maintained Maryland four-zone
planning and nodal PCM cases. It complements the compact four-hour regression:
the compact case protects agent logic quickly, while this case exercises the
Maryland chronology, transmission topology, four realization policies, and
full PCM formulation.

## Held-fixed foundation

- The parent planning artifact builds three PEPCO NGCC projects totaling
  1,674.287 MW.
- Planning reserve margin and Maryland RPS requirements are disabled for this
  thermal experiment; VOLL remains 100,000 USD/MWh.
- The Maryland load multiplier remains 1.10.
- Generation types, eligible generation zone, network, nodal siting catalog,
  realization weights, solver settings, and acceptance thresholds remain
  unchanged between parent and child.
- Every PCM solve must be `OPTIMAL` with a feasible primal point. Load shedding
  must not exceed `1.0e-6` MWh.

The test does not rerun GTEP for the feedback action. It reuses the accepted
thermal plan and appends an explicit, auditable storage intervention.

## Declared chronological stress

The parent adds a synthetic two-hour event at modeled hours 100--101:

1. PEPCO demand increases by 1,500 MW in both regional and nodal load inputs.
2. External-interchange targets and caps are derated to zero for the same two
   hours, representing a coincident transfer contingency.
3. Dispatchable thermal resources and declared firm-import proxies use a
   0.1% of nameplate per-hour ramp-up sensitivity. Ramp-down is unchanged.

These are transparent stress sensitivities, not estimates of an observed
Maryland event or measured fleet-wide ramp capability. Their purpose is to
create an operational-flexibility problem while preserving the nominal
installed-capacity plan.

## Parent result: capacity exists, flexibility does not

All four parent PCM solves are optimal, but every realization fails the
load-shedding gate:

| Realization | PCM classification | Load shedding (MWh) |
| --- | --- | ---: |
| `balanced_permitting` | `ACCEPTANCE_FAILED` | 14,092.73 |
| `least_cost` | `ACCEPTANCE_FAILED` | 3,109.04 |
| `environmental_caution` | `ACCEPTANCE_FAILED` | 14,060.35 |
| `grid_ready` | `ACCEPTANCE_FAILED` | 14,310.38 |

This is not infeasibility and not a solver failure. It is an accepted-model
solution that violates the declared reliability threshold. The large spread
also shows that nodal siting remains important: `least_cost` is much closer to
operable than the other three portfolios, but still fails.

## Approved feedback action

The child adds four independently realized PEPCO battery projects:

- 250 MW / 1,000 MWh each;
- 1,000 MW / 4,000 MWh total;
- 92% charging and 92% discharging efficiency from the maintained battery
  operational template.

The NGCC plan, event, ramp sensitivity, network, acceptance thresholds, and
realization policies are unchanged. A corrected catalog invariant assigns one
bus-level `Site_Max_MW` from transmission incident capacity, while each
technology retains its own `Candidate_Max_MW`. This permits generation and
storage alternatives to share a bus without contradictory interconnection
limits.

## Child result: one defensible realization reaches the target

| Realization | PCM classification | Load shedding (MWh) | New storage charge (MWh) | New storage discharge (MWh) |
| --- | --- | ---: | ---: | ---: |
| `balanced_permitting` | `ACCEPTANCE_FAILED` | 10,739.70 | 37,605.64 | 31,829.41 |
| `least_cost` | `ACCEPTED` | 0.00 | 28,330.48 | 23,978.92 |
| `environmental_caution` | `ACCEPTANCE_FAILED` | 10,697.46 | 37,488.39 | 31,730.17 |
| `grid_ready` | `ACCEPTANCE_FAILED` | 10,978.16 | 35,597.51 | 30,129.73 |

The accepted `least_cost` child is causal evidence rather than a label-only
pass: the new storage both charges and discharges, and load shedding falls from
3,109.04 MWh to zero. The round-trip relationship between charge and discharge
is consistent with the declared efficiency.

The other realizations improve but remain unacceptable. Therefore, the result
does not claim that 1,000 MW of storage repairs every poor siting decision. It
shows that storage can resolve the operational deficit when combined with a
defensible nodal realization, and that the agent must still select the passing
realization explicitly.

## Agent interpretation

The evidence should drive this decision chain:

1. GTEP capacity plan exists and is unchanged.
2. Realization is complete; no capacity is unplaced.
3. PCM solves are optimal, so the issue is not solver infeasibility.
4. All parent realizations violate the load-shedding gate during the declared
   event, so the ensemble cannot be accepted.
5. A human-approved storage intervention creates a child iteration.
6. The child ensemble contains one zero-shedding realization with measured
   battery operation.
7. Explicit selection of that realization can close the adaptive study.

This is the first Maryland-scale example of an operational-flexibility
feedback action. It should remain a slower validation benchmark; the compact
four-hour case remains the fast continuous-integration regression.

## Reproduction

The parent and child scenario contracts are stored in:

- `ModelCases/MD_COMPACT_OPERATIONAL_FLEXIBILITY_REALIZATION_EXAMPLE_V1`
- `ModelCases/MD_COMPACT_OPERATIONAL_FLEXIBILITY_STORAGE_FEEDBACK_V1`

Run either case with:

```text
julia --project=. tools/repo_utils/run_md_operational_flexibility_pcm_ensemble.jl \
  <scenario-directory> \
  artifacts/computed_realization_runs/md_compact_energy_thermal_pepco_planning_v1_run01 \
  <new-output-directory> gurobi
```

The authoritative validation runs for this development cycle are parent
`md_compact_operational_flexibility_pcm_ensemble_v1_trial11` and child
`md_compact_operational_flexibility_storage_feedback_pcm_ensemble_v1_trial01`.
Generated solver artifacts are local validation evidence and are not required
in source control.
