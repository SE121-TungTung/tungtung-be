import logging
import time
from typing import List, Tuple, Optional
from datetime import date
from ortools.sat.python import cp_model

from app.services.schedule.genetic_algorithm import (
    GAClassInput, GARoomInput, GAConstraintInput, TimeSlotConfig, GAConfig, GAResult, run_ga, CONSECUTIVE_SLOT_GROUPS, evaluate_fitness
)
from app.services.schedule.cp_sat_solver import CPSATScheduleSolver

logger = logging.getLogger(__name__)

def run_hybrid(
    classes: List[GAClassInput],
    rooms: List[GARoomInput],
    constraints: GAConstraintInput,
    config: GAConfig,
    time_slots_config: List[TimeSlotConfig],
    date_range: Tuple[date, date],
    ga_max_generations: int = 50,
    cp_sat_max_time: int = 30
) -> GAResult:
    # 1. Warm start: Run GA
    logger.info(f"Hybrid: Running GA for {ga_max_generations} generations...")
    # Clone config for GA
    ga_config = GAConfig(
        population_size=config.population_size,
        generations=ga_max_generations,
        crossover_rate=config.crossover_rate,
        mutation_rate=config.mutation_rate,
        elitism_count=config.elitism_count,
        tournament_size=config.tournament_size,
        penalty_consecutive_limit=config.penalty_consecutive_limit,
        penalty_paired_classes=config.penalty_paired_classes,
        penalty_exam_avoidance=config.penalty_exam_avoidance,
        penalty_time_preference=config.penalty_time_preference,
        penalty_room_utilization=config.penalty_room_utilization,
        penalty_preserve_existing=config.penalty_preserve_existing,
        penalty_room_capacity_warning=config.penalty_room_capacity_warning
    )
    
    ga_result = run_ga(
        classes=classes,
        rooms=rooms,
        constraints=constraints,
        config=ga_config,
        time_slots_config=time_slots_config,
        date_range=date_range
    )
    
    logger.info(f"Hybrid: GA completed with hard violations: {ga_result.hard_violations}, soft score: {ga_result.soft_score}")
    
    # 2. Extract best individual to Hint CP-SAT
    solver = CPSATScheduleSolver(
        classes=classes,
        rooms=rooms,
        constraints=constraints,
        config=config,
        time_slots_config=time_slots_config,
        date_range=date_range
    )
    solver.build_model()
    
    best_ind = ga_result.best_individual
    if best_ind:
        solver.add_hint(best_ind)
    
    # 3. Solve CP-SAT
    logger.info("Hybrid: Running CP-SAT with Hint...")
    cp_solver = cp_model.CpSolver()
    cp_solver.parameters.max_time_in_seconds = cp_sat_max_time
    cp_solver.parameters.num_search_workers = 4
    
    status = cp_solver.Solve(solver.model)
    
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        ind = solver.extract_individual(cp_solver)
        _, hard_violations, _ = evaluate_fitness(ind, solver.lookups, config)
        soft_score = cp_solver.ObjectiveValue() / 10.0
        fitness = -soft_score
        logger.info(f"Hybrid: CP-SAT completed with hard violations: {hard_violations}, soft score: {soft_score}")
        return GAResult(
            best_individual=ind,
            fitness=fitness,
            hard_violations=hard_violations,
            soft_score=soft_score,
            generations_run=ga_result.generations_run,
        )
    else:
        if ga_result.hard_violations == 0:
            logger.warning("Hybrid: CP-SAT did not improve the feasible GA solution before the time limit.")
            return ga_result
        raise RuntimeError(
            "Hybrid không tìm được nghiệm thỏa mãn ràng buộc cứng trong giới hạn thời gian. "
            f"CP-SAT status: {cp_solver.StatusName(status)}"
        )
