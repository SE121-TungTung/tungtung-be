"""
Hybrid GA + CP-SAT Solvers (HYBRID_SEQ & HYBRID_SEL)
=====================================================
Implements both hybrid architectures from Section IV of the report:
1. HYBRID_SEQ: Sequential GA warm-start -> CP-SAT exact refinement
   - Stops GA early once a feasible seed is found (or budget expires)
   - Passes feasible seed as warm-start hints to CP-SAT
   - Feasible-only fallback: never returns an infeasible GA solution
   - Tracks split runtimes (runtime_ga, runtime_cpsat, runtime_total)
2. HYBRID_SEL: Selective LNS (Fix-and-Optimize) Memetic Hybrid
   - Runs GA population; every `elite_repair_period` generations, refines
     top `elite_k` individuals via bounded CP-SAT neighborhood subproblems
   - Tracks cpsat_call_count, runtime_ga, runtime_cpsat, runtime_total
3. Legacy `run_hybrid(...)` preserved for backward compatibility.
"""
from __future__ import annotations

import copy
import logging
import random
import time as _time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
from app.services.schedule.evaluator import evaluate_room_metrics, evaluate_soft_objective, validate_hard_constraints
from app.services.schedule.ga_csop import (
    _build_date_list,
    _create_csop_individual,
    _eligible_date_starts_for_class,
    _eligible_dates_for_class,
    _eligible_rooms_for_class,
    _evaluate_csop_individual,
    _generate_candidate_starts,
    _repair_csop_individual,
    _session_requirements,
    run_ga_csop,
)
from app.services.schedule.genetic_algorithm import (
    GAClassInput,
    GAConfig,
    GAConstraintInput,
    GAResult,
    GARoomInput,
    TimeSlotConfig,
    run_ga,
)
from app.services.schedule.models import (
    ClassInput,
    OperatingHoursConfig,
    PenaltyBreakdown,
    RoomInput,
    ScheduleConfig,
    SessionAssignment,
    SolverResult,
    TeacherInput,
)

logger = logging.getLogger(__name__)


def run_hybrid_seq(
    classes: List[ClassInput],
    rooms: List[RoomInput],
    teachers: List[TeacherInput],
    op_hours: OperatingHoursConfig,
    config: ScheduleConfig,
    date_range: Tuple[date, date],
    ga_budget_ratio: float = 0.2,
    ga_max_generations: int = 50,
) -> SolverResult:
    """
    HYBRID_SEQ: GA warm-start followed by CP-SAT exact refinement.
    """
    t_total_start = _time.perf_counter()
    total_budget = max(2.0, config.time_limit_seconds)
    reserve = min(2.0, 0.02 * total_budget)
    ga_budget = max(0.5, min(total_budget * ga_budget_ratio, total_budget - reserve - 0.5))

    # Phase 1: GA warm-start
    ga_cfg = copy.deepcopy(config)
    ga_cfg.time_limit_seconds = ga_budget
    ga_cfg.generations = min(config.generations, ga_max_generations)
    ga_cfg.stop_on_first_feasible = True

    ga_res = run_ga_csop(
        classes=classes,
        rooms=rooms,
        teachers=teachers,
        op_hours=op_hours,
        config=ga_cfg,
        date_range=date_range,
    )
    if ga_res.solver_status == "INFEASIBLE":
        return SolverResult(
            assignments=[],
            solver_status="INFEASIBLE",
            hard_violations=ga_res.hard_violations,
            runtime_total=_time.perf_counter() - t_total_start,
            runtime_ga=ga_res.runtime_total,
        )
    runtime_ga = ga_res.runtime_total
    hint_used = ga_res.hard_violations == 0
    warm_start = ga_res.assignments if hint_used else None

    # Phase 2: CP-SAT with warm-start hints (unused GA time returned to CP-SAT)
    remaining = max(0.5, total_budget - (_time.perf_counter() - t_total_start) - reserve)
    solver = CPSATScheduleSolver.from_csop(
        classes=classes,
        rooms=rooms,
        teachers=teachers,
        op_hours=op_hours,
        config=config,
        date_range=date_range,
    )
    cp_res = solver.solve_csop(
        max_time_in_seconds=remaining,
        warm_start=warm_start,
    )
    runtime_cpsat = cp_res.runtime_cpsat
    runtime_total = _time.perf_counter() - t_total_start
    unused_time = max(0.0, total_budget - runtime_total)

    z_ga_init = round(ga_res.objective_z, 6) if hint_used else None
    z_cpsat = round(cp_res.objective_z, 6) if cp_res.solver_status in ("OPTIMAL", "FEASIBLE") else None

    # Feasible-only fallback
    if cp_res.solver_status in ("OPTIMAL", "FEASIBLE") and cp_res.hard_violations == 0:
        ttff = ga_res.time_to_first_feasible
        if ttff is None and cp_res.time_to_first_feasible is not None:
            ttff = runtime_ga + cp_res.time_to_first_feasible
        merged_trace = list(ga_res.trace)
        for pt in cp_res.trace:
            merged_trace.append({
                "t_s": round(runtime_ga + pt["t_s"], 4),
                "Z": pt["Z"],
                "z_full": pt.get("z_full"),
                "z_partial": pt.get("z_partial"),
                "phase": "cpsat",
                "evaluated": pt.get("evaluated", True),
            })
        cp_res.runtime_ga = runtime_ga
        cp_res.runtime_cpsat = runtime_cpsat
        cp_res.runtime_total = runtime_total
        cp_res.time_to_first_feasible = ttff
        cp_res.generations_run = ga_res.generations_run
        cp_res.ga_stop_reason = ga_res.ga_stop_reason
        cp_res.hint_used = hint_used
        cp_res.unused_time_s = unused_time
        cp_res.z_ga_init = z_ga_init
        cp_res.z_cpsat = z_cpsat
        cp_res.trace = merged_trace
        return cp_res

    if hint_used:
        logger.warning("HYBRID_SEQ: CP-SAT did not return a feasible solution; falling back to feasible GA seed.")
        ga_res.runtime_ga = runtime_ga
        ga_res.runtime_cpsat = runtime_cpsat
        ga_res.runtime_total = runtime_total
        ga_res.cpsat_call_count = 1
        ga_res.hint_used = hint_used
        ga_res.unused_time_s = unused_time
        ga_res.z_ga_init = z_ga_init
        ga_res.z_cpsat = z_cpsat
        return ga_res

    # Neither found feasible
    return SolverResult(
        assignments=[],
        solver_status=cp_res.solver_status if cp_res.solver_status != "UNKNOWN" else "NO_FEASIBLE",
        hard_violations=ga_res.hard_violations,
        runtime_total=runtime_total,
        runtime_ga=runtime_ga,
        runtime_cpsat=runtime_cpsat,
        cpsat_call_count=1,
        generations_run=ga_res.generations_run,
        ga_stop_reason=ga_res.ga_stop_reason,
        hint_used=hint_used,
        unused_time_s=unused_time,
        z_ga_init=z_ga_init,
        z_cpsat=z_cpsat,
        num_search_workers=cp_res.num_search_workers,
        ortools_version=cp_res.ortools_version,
    )


def run_hybrid_sel(
    classes: List[ClassInput],
    rooms: List[RoomInput],
    teachers: List[TeacherInput],
    op_hours: OperatingHoursConfig,
    config: ScheduleConfig,
    date_range: Tuple[date, date],
) -> SolverResult:
    """
    HYBRID_SEL: Selective Memetic Hybrid (GA + periodic LNS Fix-and-Optimize CP-SAT).
    """
    t_total_start = _time.perf_counter()
    class_map = {c.class_id: c for c in classes}
    room_map = {r.room_id: r for r in rooms}
    teacher_map = {t.teacher_id: t for t in teachers}
    all_dates = _build_date_list(date_range)
    reqs = _session_requirements(class_map, all_dates)

    if not classes or not rooms or not teachers or not all_dates:
        return SolverResult(solver_status="NO_FEASIBLE")

    class_dates = {cid: _eligible_dates_for_class(c, all_dates) for cid, c in class_map.items()}
    class_starts = {cid: _generate_candidate_starts(c, op_hours) for cid, c in class_map.items()}
    class_rooms = {cid: _eligible_rooms_for_class(c, room_map) for cid, c in class_map.items()}
    req_cids = {cid for cid, _ in reqs}
    for cid in req_cids:
        if not class_dates.get(cid) or not class_starts.get(cid) or not class_rooms.get(cid):
            return SolverResult(
                assignments=[],
                solver_status="INFEASIBLE",
                hard_violations=1,
                runtime_total=_time.perf_counter() - t_total_start,
            )
    class_date_starts = {
        cid: _eligible_date_starts_for_class(c, class_dates[cid], class_starts[cid], op_hours)
        for cid, c in class_map.items()
    }

    rng = random.Random(config.solver_seed)
    population = [
        _create_csop_individual(reqs, class_map, teacher_map, room_map, op_hours, all_dates, rng=rng)
        for _ in range(config.population_size)
    ]

    best_ind: Optional[List[SessionAssignment]] = None
    best_fit = float("-inf")
    best_hard = 999999
    best_bd = PenaltyBreakdown()
    time_to_first_feasible: Optional[float] = None
    runtime_cpsat = 0.0
    cpsat_calls = 0
    rho_frees: List[float] = []
    sel_calls: List[Dict[str, Any]] = []
    trace: List[Dict[str, Any]] = []
    population_updated_by_cpsat = False
    stagnation = 0
    gen = 0
    reserve = min(2.0, 0.02 * config.time_limit_seconds) if config.time_limit_seconds > 0 else 0.0
    stop_reason = "max_generations"
    enable_repair = getattr(config, "enable_repair", True)
    enable_adaptive = getattr(config, "enable_adaptive_mutation", True)
    hint_direction = getattr(config, "hint_direction", "cpsat_to_population")

    cp_solver = CPSATScheduleSolver.from_csop(
        classes=classes,
        rooms=rooms,
        teachers=teachers,
        op_hours=op_hours,
        config=config,
        date_range=date_range,
    )

    for gen in range(config.generations):
        if config.time_limit_seconds > 0 and (_time.perf_counter() - t_total_start) >= max(0.1, config.time_limit_seconds - reserve):
            stop_reason = "budget"
            break

        evals = [
            _evaluate_csop_individual(ind, teacher_map, room_map, class_map, config, op_hours, date_range)
            for ind in population
        ]
        fits = [e[0] for e in evals]
        ranked = sorted(range(len(population)), key=lambda i: fits[i], reverse=True)

        g_best_i = ranked[0]
        g_fit, g_hard, g_bd = evals[g_best_i]
        if g_fit > best_fit:
            best_fit = g_fit
            best_hard = g_hard
            best_bd = g_bd
            best_ind = copy.deepcopy(population[g_best_i])
            stagnation = 0
        else:
            stagnation += 1

        if best_hard == 0 and time_to_first_feasible is None:
            time_to_first_feasible = _time.perf_counter() - t_total_start

        if best_hard == 0 and (not trace or abs(best_bd.z_total - trace[-1]["z_full"]) > 1e-12):
            zf = round(best_bd.z_total, 6)
            trace.append({
                "t_s": round(_time.perf_counter() - t_total_start, 4),
                "Z": zf,
                "z_full": zf,
                "z_partial": None,
                "phase": "ga",
                "evaluated": True,
            })

        # Periodic LNS Fix-and-Optimize on top elite_k individuals (K-A6: only feasible elites)
        if (
            gen > 0
            and gen % max(1, config.elite_repair_period) == 0
            and (_time.perf_counter() - t_total_start) + reserve + 0.6 < config.time_limit_seconds
        ):
            # Choose a neighborhood window of dates (or subset of classes)
            win_start = rng.choice(all_dates)
            win_end = win_start + timedelta(days=max(1, config.lns_window_days - 1))
            win_dates = {d for d in all_dates if win_start <= d <= win_end}

            for idx in ranked[: max(1, min(config.elite_k, len(ranked)))]:
                if (_time.perf_counter() - t_total_start) + reserve + 0.5 >= config.time_limit_seconds:
                    break
                if evals[idx][1] != 0:
                    # K-A6: skip infeasible elite
                    continue
                elite = population[idx]
                free_keys: Set[Tuple[UUID, int]] = {
                    (a.class_id, a.session_index)
                    for a in elite
                    if a.session_date in win_dates
                }
                if not free_keys:
                    # Fallback: free ~30% random sessions
                    sample_n = max(1, len(elite) // 3)
                    free_keys = {(a.class_id, a.session_index) for a in rng.sample(elite, sample_n)}

                rho_frees.append(len(free_keys) / max(1, len(elite)))
                rem_budget = config.time_limit_seconds - (_time.perf_counter() - t_total_start) - reserve
                t_cp0 = _time.perf_counter()
                lns_res = cp_solver.solve_csop(
                    max_time_in_seconds=min(
                        config.lns_time_limit_seconds,
                        max(0.5, rem_budget),
                    ),
                    warm_start=elite,
                    fixed_assignments=elite,
                    free_session_keys=free_keys,
                )
                call_dt = _time.perf_counter() - t_cp0
                runtime_cpsat += call_dt
                cpsat_calls += 1

                z_before = round(evals[idx][2].z_total, 6)
                z_after = None
                accepted = False
                if lns_res.solver_status in ("OPTIMAL", "FEASIBLE") and lns_res.assignments:
                    lns_fit, lns_hard, lns_bd = _evaluate_csop_individual(
                        lns_res.assignments, teacher_map, room_map, class_map, config, op_hours, date_range
                    )
                    z_after = round(lns_bd.z_total, 6)
                    if lns_fit > fits[idx]:
                        accepted = True
                        if hint_direction != "record_only":
                            population[idx] = lns_res.assignments
                            fits[idx] = lns_fit
                            population_updated_by_cpsat = True
                        if lns_fit > best_fit:
                            best_fit = lns_fit
                            best_hard = lns_hard
                            best_bd = lns_bd
                            best_ind = copy.deepcopy(lns_res.assignments)
                            if best_hard == 0 and time_to_first_feasible is None:
                                time_to_first_feasible = _time.perf_counter() - t_total_start
                            if best_hard == 0 and (not trace or abs(best_bd.z_total - trace[-1]["z_full"]) > 1e-12):
                                zf = round(best_bd.z_total, 6)
                                trace.append({
                                    "t_s": round(_time.perf_counter() - t_total_start, 4),
                                    "Z": zf,
                                    "z_full": zf,
                                    "z_partial": None,
                                    "phase": f"sel_call_{cpsat_calls}",
                                    "evaluated": True,
                                })
                sel_calls.append({
                    "call": cpsat_calls,
                    "gen": gen,
                    "status": lns_res.solver_status,
                    "runtime_s": round(call_dt, 4),
                    "z_before": z_before,
                    "z_after": z_after,
                    "accepted": accepted,
                })

        # Adaptive mutation & next generation
        if enable_adaptive:
            sigs = {
                tuple((a.class_id, a.teacher_id, a.session_date, a.start_minute, a.room_id) for a in ind)
                for ind in population
            }
            diversity = len(sigs) / max(1, len(population))
            stag_ratio = min(1.0, stagnation / max(1, config.convergence_window))
            p_m = max(config.p_min, min(config.p_max, config.mutation_rate + config.beta1 * stag_ratio + config.beta2 * (1.0 - diversity)))
        else:
            p_m = config.mutation_rate

        ranked = sorted(range(len(population)), key=lambda i: fits[i], reverse=True)
        next_gen = [copy.deepcopy(population[i]) for i in ranked[:config.elitism_count]]
        while len(next_gen) < config.population_size:
            t1 = rng.sample(range(len(population)), min(config.tournament_size, len(population)))
            p1 = population[max(t1, key=lambda i: fits[i])]
            t2 = rng.sample(range(len(population)), min(config.tournament_size, len(population)))
            p2 = population[max(t2, key=lambda i: fits[i])]
            if rng.random() < config.crossover_rate and len(p1) > 1:
                pt = rng.randint(1, len(p1) - 1)
                c1 = copy.deepcopy(p1[:pt]) + copy.deepcopy(p2[pt:])
                c2 = copy.deepcopy(p2[:pt]) + copy.deepcopy(p1[pt:])
            else:
                c1, c2 = copy.deepcopy(p1), copy.deepcopy(p2)
            for child in (c1, c2):
                for a in child:
                    if rng.random() < p_m:
                        cls = class_map[a.class_id]
                        pool_ds = class_date_starts[a.class_id]
                        if cls.sessions_per_week <= 7:
                            other_dates = {x.session_date for x in child if x is not a and x.class_id == a.class_id}
                            unused_ds = [ds for ds in pool_ds if ds[0] not in other_dates]
                            if unused_ds:
                                pool_ds = unused_ds
                        if cls.enforce_same_start_time:
                            other_starts = {x.start_minute for x in child if x is not a and x.class_id == a.class_id}
                            if other_starts:
                                same_s = [ds for ds in pool_ds if ds[1][0] in other_starts]
                                if same_s:
                                    pool_ds = same_s
                        cd, (s_m, e_m, slots) = rng.choice(pool_ds)
                        a.session_date = cd
                        a.start_minute, a.end_minute, a.time_slots = s_m, e_m, list(slots)
                        a.teacher_id = rng.choice(cls.eligible_teacher_ids) if cls.eligible_teacher_ids else a.teacher_id
                        if class_rooms[a.class_id]:
                            a.room_id = rng.choice(class_rooms[a.class_id])
                if enable_repair:
                    _repair_csop_individual(child, class_map, teacher_map, room_map, op_hours, all_dates, rng=rng)
                next_gen.append(child)
                if len(next_gen) >= config.population_size:
                    break
        population = next_gen[:config.population_size]

    best_ind = best_ind or population[0]
    h_count, h_details = validate_hard_constraints(best_ind, teacher_map, room_map, class_map, op_hours, date_range)
    bd = evaluate_soft_objective(best_ind, teacher_map, room_map, class_map, config, op_hours)
    rm = evaluate_room_metrics(best_ind, room_map, class_map, op_hours, date_range)
    status = "FEASIBLE" if h_count == 0 else "NO_FEASIBLE"

    runtime_total = _time.perf_counter() - t_total_start
    runtime_ga = max(0.0, runtime_total - runtime_cpsat)
    unused_time = max(0.0, config.time_limit_seconds - runtime_total) if config.time_limit_seconds > 0 else 0.0
    if status == "FEASIBLE" and (not trace or abs(trace[-1]["z_full"] - round(bd.z_total, 6)) > 1e-6):
        zf = round(bd.z_total, 6)
        trace.append({
            "t_s": round(runtime_total, 4),
            "Z": zf,
            "z_full": zf,
            "z_partial": None,
            "phase": "ga",
            "evaluated": True,
        })

    return SolverResult(
        assignments=best_ind,
        solver_status=status,
        hard_violations=h_count,
        hard_violation_details=h_details,
        objective_z=bd.z_total,
        objective_z_core=bd.z_core,
        penalty_breakdown=bd,
        runtime_total=runtime_total,
        runtime_ga=runtime_ga,
        runtime_cpsat=runtime_cpsat,
        time_to_first_feasible=time_to_first_feasible,
        cpsat_call_count=cpsat_calls,
        generations_run=gen + 1,
        ga_stop_reason=stop_reason,
        unused_time_s=unused_time,
        rho_free_mean=(sum(rho_frees) / len(rho_frees)) if rho_frees else None,
        rho_free_min=min(rho_frees) if rho_frees else None,
        rho_free_max=max(rho_frees) if rho_frees else None,
        num_search_workers=max(1, int(getattr(config, "num_search_workers", 4))),
        a_room=rm["A_room"],
        u_room=rm["U_room"],
        f_room=rm["F_room"],
        population_updated_by_cpsat=population_updated_by_cpsat,
        sel_calls=sel_calls,
        trace=trace,
    )


def run_hybrid(
    classes: List[GAClassInput],
    rooms: List[GARoomInput],
    constraints: GAConstraintInput,
    config: GAConfig,
    time_slots_config: List[TimeSlotConfig],
    date_range: Tuple[date, date],
    ga_max_generations: int = 50,
    cp_sat_max_time: int = 30,
) -> GAResult:
    """Legacy wrapper for HYBRID_SEQ returning GAResult."""
    from app.services.schedule.cp_sat_solver import _legacy_to_csop
    from app.services.schedule.genetic_algorithm import Gene
    from app.services.schedule.models import SessionAssignment

    c_cls, c_rooms, c_teachers, op_h, s_cfg = _legacy_to_csop(
        classes, rooms, constraints, config, time_slots_config, date_range
    )
    s_cfg.generations = ga_max_generations
    s_cfg.time_limit_seconds = float(cp_sat_max_time) + 10.0

    res = run_hybrid_seq(c_cls, c_rooms, c_teachers, op_h, s_cfg, date_range)
    genes = [
        Gene(
            class_id=a.class_id,
            session_date=a.session_date,
            day=a.day_name,
            time_slots=list(a.time_slots) if a.time_slots else [1],
            room_id=a.room_id,
            session_index=a.session_index,
        )
        for a in res.assignments
    ]
    return GAResult(
        best_individual=genes,
        fitness=-res.objective_z if res.hard_violations == 0 else -(res.hard_violations * 10000 + res.objective_z),
        hard_violations=res.hard_violations,
        soft_score=-res.objective_z,
        generations_run=res.generations_run,
        fitness_history=[],
        solver_status=res.solver_status,
        time_to_first_feasible=res.time_to_first_feasible,
        runtime_seconds=res.runtime_total,
    )
