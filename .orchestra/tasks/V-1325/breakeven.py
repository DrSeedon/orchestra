#!/usr/bin/env python3
"""Break-even model for Low->High escalation. Inputs are MEASURED ratios from KB
(V-656/V-670, models-and-quotas-history.md), not a new model run. Writes breakeven.json."""
import json
# cost ratio low/high: V-656 two bounded tasks $0.95 vs $2.35 (0.40); AA index 0.51/1.64 (0.31); V-670 out tokens 10.6K vs 15-56K (0.2-0.7)
RATIOS = {"v656_cost": 0.95/2.35, "aa_cost": 0.51/1.64, "v670_tokens_best": 10.6/15.0}
rows = []
for name, r in RATIOS.items():
    for restart_frac in (1.0, 0.6):  # escalation restarts from scratch (1.0) or resumes session (0.6 of high cost)
        # savings = 1 - (r + p*restart_frac)  (high cost normalised to 1)
        pmax = (0.75 - r) / restart_frac  # savings >= 25%
        rows.append({"basis": name, "low_over_high": round(r, 3), "escalation_cost_frac": restart_frac,
                     "max_low_fail_rate_for_25pct_saving": round(max(pmax, 0), 3),
                     "savings_if_fail_rate_0.3": round(1-(r+0.3*restart_frac), 3),
                     "savings_if_fail_rate_0.5": round(1-(r+0.5*restart_frac), 3)})
json.dump(rows, open("breakeven.json", "w"), indent=1)
for x in rows: print(x)
