"""
CSOP Scheduling Benchmark Suite
===============================
Benchmarks GA, CP_SAT, HYBRID_SEQ, and HYBRID_SEL across:
- 4 dataset scales: Small, Medium, Large, Extra-Large
- Multiple random seeds (default 5 seeds)
- Fixed-slot vs Flexible 15-min grid mode
Exports results to JSON and CSV.

Usage:
    python scripts/benchmark_schedule.py --quick
    python scripts/benchmark_schedule.py --seeds 5 --time-limit 30 --mode fixed_slot
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import uuid
from datetime import date, timedelta
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.ga_csop import run_ga_csop
from app.services.schedule.hybrid_solver import run_hybrid_sel, run_hybrid_seq
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    RoomInput,
    ScheduleConfig,
    SolverResult,
    TeacherInput,
)

DATASETS: Dict[str, Tuple[int, int, int, int]] = {
    # name: (num_classes, num_teachers, num_rooms, num_weeks)
    "Small": (6, 4, 4, 1),
    "Medium": (15, 8, 6, 1),
    "Large": (30, 14, 10, 1),
    "Extra-Large": (50, 22, 15, 1),
}


def generate_dataset(
    name: str,
    seed: int,
    scheduling_mode: str = "fixed_slot",
) -> Tuple[List[ClassInput], List[RoomInput], List[TeacherInput], OperatingHoursConfig, Tuple[date, date]]:
    rng = random.Random(seed)
    n_cls, n_tchr, n_room, n_weeks = DATASETS[name]
    start_d = date(2026, 5, 4)  # Monday
    end_d = start_d + timedelta(days=7 * n_weeks - 1)

    teachers: List[TeacherInput] = []
    for i in range(n_tchr):
        t_type = "native" if i % 3 == 0 else "local"
        teachers.append(TeacherInput(
            teacher_id=uuid.UUID(int=1000 + i),
            name=f"Teacher-{i}",
            teacher_type=t_type,
            max_daily_minutes=360,
            max_weekly_minutes=1500,
            preferred_time_period=rng.choice(["morning", "afternoon", "evening"]),
        ))

    rooms: List[RoomInput] = []
    for i in range(n_room):
        rooms.append(RoomInput(
            room_id=uuid.UUID(int=2000 + i),
            name=f"Room-{i}",
            capacity=rng.choice([20, 25, 30, 40]),
            room_type="computer_lab" if i % 4 == 0 else "classroom",
            equipment=["projector", "audio"] if i % 2 == 0 else ["projector"],
            changeover_buffer_minutes=15 if i % 3 == 0 else 0,
        ))

    classes: List[ClassInput] = []
    for i in range(n_cls):
        elig = [t.teacher_id for t in rng.sample(teachers, k=min(3, len(teachers)))]
        classes.append(ClassInput(
            class_id=uuid.UUID(int=3000 + i),
            class_name=f"Class-{i}",
            eligible_teacher_ids=elig,
            default_teacher_id=elig[0],
            current_students=rng.randint(10, 22),
            max_students=25,
            sessions_per_week=2 if i % 2 == 0 else 3,
            session_duration_minutes=90 if scheduling_mode == "fixed_slot" else rng.choice([90, 120]),
            weekly_pattern="mon_wed_fri" if i % 5 == 0 else None,
            preferred_time_period=rng.choice(["morning", "afternoon", "evening"]),
            required_equipment=["projector"],
        ))

    op_hours = OperatingHoursConfig(scheduling_mode=scheduling_mode)
    return classes, rooms, teachers, op_hours, (start_d, end_d)


def run_algorithm(
    alg: str,
    classes: List[ClassInput],
    rooms: List[RoomInput],
    teachers: List[TeacherInput],
    op_hours: OperatingHoursConfig,
    date_range: Tuple[date, date],
    time_limit: float,
    seed: int,
) -> SolverResult:
    random.seed(seed)
    cfg = ScheduleConfig(
        population_size=40,
        generations=80,
        time_limit_seconds=time_limit,
        elite_k=2,
        elite_repair_period=15,
        lns_time_limit_seconds=2.0,
    )
    if alg == "GA":
        return run_ga_csop(classes, rooms, teachers, op_hours, cfg, date_range)
    elif alg == "CP_SAT":
        return CPSATScheduleSolver.from_csop(classes, rooms, teachers, op_hours, cfg, date_range).solve_csop(
            max_time_in_seconds=time_limit
        )
    elif alg == "HYBRID_SEQ":
        return run_hybrid_seq(classes, rooms, teachers, op_hours, cfg, date_range)
    elif alg == "HYBRID_SEL":
        return run_hybrid_sel(classes, rooms, teachers, op_hours, cfg, date_range)
    raise ValueError(f"Unknown algorithm: {alg}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark CSOP Scheduling Solvers")
    parser.add_argument("--quick", action="store_true", help="Run Small dataset with 1 seed for smoke test")
    parser.add_argument("--seeds", type=int, default=5, help="Number of random seeds per dataset")
    parser.add_argument("--time-limit", type=float, default=30.0, help="Time limit per run (seconds)")
    parser.add_argument("--mode", choices=["fixed_slot", "flexible"], default="fixed_slot")
    parser.add_argument("--out-dir", default=".", help="Output directory for JSON/CSV")
    args = parser.parse_args()

    datasets = ["Small"] if args.quick else list(DATASETS.keys())
    algorithms = ["GA", "CP_SAT", "HYBRID_SEQ", "HYBRID_SEL"]
    seeds = [42] if args.quick else [42 + i for i in range(args.seeds)]
    time_limit = 5.0 if args.quick else args.time_limit

    rows: List[Dict] = []
    for ds_name in datasets:
        for seed in seeds:
            classes, rooms, teachers, op_hours, date_range = generate_dataset(ds_name, seed, args.mode)
            for alg in algorithms:
                res = run_algorithm(alg, classes, rooms, teachers, op_hours, date_range, time_limit, seed)
                bd = res.penalty_breakdown
                row = {
                    "dataset": ds_name,
                    "mode": args.mode,
                    "seed": seed,
                    "algorithm": alg,
                    "solver_status": res.solver_status,
                    "hard_violations": res.hard_violations,
                    "z_core": round(res.objective_z_core, 4),
                    "z_total": round(res.objective_z, 4),
                    "p_consec": round(bd.p_consec, 4),
                    "p_compact": round(bd.p_compact, 4),
                    "p_pref": round(bd.p_pref, 4),
                    "p_cap": round(bd.p_cap, 4),
                    "runtime_total": round(res.runtime_total, 4),
                    "runtime_ga": round(res.runtime_ga, 4),
                    "runtime_cpsat": round(res.runtime_cpsat, 4),
                    "time_to_first_feasible": round(res.time_to_first_feasible, 4) if res.time_to_first_feasible is not None else None,
                    "optimality_gap": round(res.optimality_gap, 4) if res.optimality_gap is not None else None,
                    "cpsat_call_count": res.cpsat_call_count,
                }
                rows.append(row)
                print(
                    f"[{ds_name:11s} | seed={seed} | {alg:10s}] "
                    f"status={res.solver_status:11s} hard={res.hard_violations} "
                    f"Z_core={row['z_core']:.3f} time={row['runtime_total']:.2f}s"
                )

    os.makedirs(args.out_dir, exist_ok=True)
    json_path = os.path.join(args.out_dir, "benchmark_results.json")
    csv_path = os.path.join(args.out_dir, "benchmark_results.csv")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)

    if rows:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    print(f"\nExported {len(rows)} rows to {json_path} and {csv_path}")


if __name__ == "__main__":
    main()
