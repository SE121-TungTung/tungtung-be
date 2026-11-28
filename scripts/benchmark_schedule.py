import os
import time
import json
import uuid
import sys
from datetime import date, timedelta, time as dt_time
from typing import List, Dict, Tuple
from pathlib import Path

# Thêm đường dẫn project vào sys.path để import app
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.services.schedule.genetic_algorithm import (
    GAClassInput, GARoomInput, GAConstraintInput, GAConfig, TimeSlotConfig, run_ga
)
from app.services.schedule.cp_sat_solver import run_cp_sat
from app.services.schedule.hybrid_solver import run_hybrid

SYSTEM_TIME_SLOTS = [
    TimeSlotConfig(1, dt_time(8, 0), dt_time(10, 0)),
    TimeSlotConfig(2, dt_time(10, 0), dt_time(12, 0)),
    TimeSlotConfig(3, dt_time(13, 0), dt_time(15, 0)),
    TimeSlotConfig(4, dt_time(15, 0), dt_time(17, 0)),
    TimeSlotConfig(5, dt_time(18, 0), dt_time(20, 0)),
]

def generate_mock_dataset(num_classes: int, num_rooms: int, num_teachers: int, num_weeks: int) -> Tuple[List[GAClassInput], List[GARoomInput], GAConstraintInput, Tuple[date, date]]:
    start_date = date(2026, 11, 2) # Monday
    end_date = start_date + timedelta(days=num_weeks * 7 - 1)
    
    rooms = [
        GARoomInput(
            room_id=uuid.uuid4(),
            name=f"Room {i+1}",
            capacity=30 if i % 2 == 0 else 50
        ) for i in range(num_rooms)
    ]
    
    teachers = [uuid.uuid4() for _ in range(num_teachers)]
    
    classes = []
    for i in range(num_classes):
        teacher_id = teachers[i % num_teachers]
        pref_period = ["morning", "afternoon", "evening"][i % 3]
        classes.append(GAClassInput(
            class_id=uuid.uuid4(),
            class_name=f"Class {i+1}",
            teacher_id=teacher_id,
            room_id=None,
            max_students=25 if i % 2 == 0 else 40,
            current_students=20 if i % 2 == 0 else 35,
            sessions_per_week=2,
            preferred_slots=[],
            unavailable_slots=[],
            preferred_time_period=pref_period
        ))
        
    constraints = GAConstraintInput(
        teacher_unavailability={},
        class_fixed_times={},
        paired_classes=[],
        exam_dates={},
        existing_sessions=[]
    )
    
    return classes, rooms, constraints, (start_date, end_date)

def run_benchmarks():
    datasets = {
        "Small (5 C, 3 R, 2 W)": generate_mock_dataset(5, 3, 3, 2),
        # "Medium (20 C, 8 R, 4 W)": generate_mock_dataset(20, 8, 10, 4),
        # "Large (50 C, 15 R, 8 W)": generate_mock_dataset(50, 15, 25, 8),
    }
    
    config = GAConfig(
        population_size=100,
        generations=200,
        crossover_rate=0.7,
        mutation_rate=0.15,
        elitism_count=5,
        tournament_size=5,
        penalty_consecutive_limit=5.0,
        penalty_paired_classes=10.0,
        penalty_exam_avoidance=7.0,
        penalty_time_preference=2.0,
        penalty_room_utilization=1.0,
        penalty_preserve_existing=3.0,
        penalty_room_capacity_warning=10.0
    )
    
    results_summary = []
    
    print("=" * 80)
    print("BENCHMARK SCHEDULING ALGORITHMS (GA vs CP-SAT vs HYBRID)")
    print("=" * 80)
    print(f"{'Dataset':<25} | {'Algorithm':<10} | {'Runtime (s)':<12} | {'Hard Violations':<15} | {'Soft Penalty':<12}")
    print("-" * 80)
    
    for ds_name, (classes, rooms, constraints, date_range) in datasets.items():
        for alg in ["GA", "CP-SAT", "HYBRID"]:
            start_time = time.time()
            try:
                if alg == "GA":
                    # For GA, use full generations
                    ga_cfg = GAConfig(**config.__dict__)
                    res = run_ga(classes, rooms, constraints, ga_cfg, SYSTEM_TIME_SLOTS, date_range)
                elif alg == "CP-SAT":
                    # Allow up to 30s for small/med, 120s for large
                    max_t = 120 if "Large" in ds_name else 30
                    res = run_cp_sat(classes, rooms, constraints, config, SYSTEM_TIME_SLOTS, date_range, max_time_in_seconds=max_t)
                else: # HYBRID
                    max_t = 120 if "Large" in ds_name else 30
                    res = run_hybrid(classes, rooms, constraints, config, SYSTEM_TIME_SLOTS, date_range, ga_max_generations=50, cp_sat_max_time=max_t)
                    
                runtime = time.time() - start_time
                hard = res.hard_violations
                soft = res.soft_score
                
            except Exception as e:
                runtime = time.time() - start_time
                hard = "ERR"
                soft = "ERR"
                print(f"Error on {alg} - {ds_name}: {str(e)}")
                
            print(f"{ds_name:<25} | {alg:<10} | {runtime:<12.2f} | {hard:<15} | {soft:<12}")
            
            results_summary.append({
                "dataset": ds_name,
                "algorithm": alg,
                "runtime": runtime,
                "hard_violations": hard,
                "soft_penalty": soft
            })
            
    # Save report
    os.makedirs("reports", exist_ok=True)
    with open("reports/benchmark_results.json", "w") as f:
        json.dump(results_summary, f, indent=4)
        
    print("=" * 80)
    print("Benchmark completed. Report saved to reports/benchmark_results.json")

if __name__ == "__main__":
    run_benchmarks()
