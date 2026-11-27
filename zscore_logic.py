from __future__ import annotations

from services.cv_service import calculate_cv_percent

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import json
import math
from typing import Any

import pandas as pd

from database import (
    add_zscore_level_results as db_add_zscore_level_results,
    add_zscore_run as db_add_zscore_run,
    delete_zscore_level_results_by_run as db_delete_zscore_level_results_by_run,
    delete_zscore_run as db_delete_zscore_run,
    delete_zscore_targets_by_batch as db_delete_zscore_targets_by_batch,
    get_zscore_batch,
    get_zscore_level_result as db_get_zscore_level_result,
    get_zscore_level_results_df,
    get_zscore_level_targets_df,
    get_zscore_run_with_levels as db_get_zscore_run_with_levels,
    get_zscore_runs_with_levels_for_batch as db_get_zscore_runs_with_levels_for_batch,
    read_snapshot,
    save_zscore_level_outlier_snapshot as db_save_zscore_level_outlier_snapshot,
    set_zscore_level_result_building_state as db_set_zscore_level_result_building_state,
    update_zscore_batch_effective_building_count as db_update_zscore_batch_effective_building_count,
    update_zscore_level_results as db_update_zscore_level_results,
    update_zscore_run as db_update_zscore_run,
    upsert_zscore_level_target as db_upsert_zscore_level_target,
)
from services.outlier_service import (
    DEFAULT_GRUBBS_ALPHA,
    GRUBBS_METHOD_NAME,
    OUTLIER_MANUAL_STATUS_DISABLED,
    OUTLIER_MANUAL_STATUS_KEEP,
    OUTLIER_MANUAL_STATUS_NORMAL,
    OUTLIER_MANUAL_STATUS_RESTORED,
    calculate_grubbs_test,
    derive_outlier_status,
    normalize_outlier_manual_status,
)
from services.profiling import profile_timer


PHASE_TARGET_BUILDING = "target_building"
PHASE_FORMAL_QC = "formal_qc"

PHASE_LABELS = {
    PHASE_TARGET_BUILDING: "建靶中",
    PHASE_FORMAL_QC: "正式质控",
}

RULE_PRIORITY = {
    "1_3s": 1,
    "R_4s": 2,
    "2_2s": 3,
    "2of3_2s": 4,
    "4_1s": 5,
    "3_1s": 6,
    "10_x": 7,
    "12_x": 8,
    "1_2s": 9,
}

DEFAULT_TARGETS = {
    "Level 1": {"target_mean": 100.0, "target_sd": 5.0},
    "Level 2": {"target_mean": 150.0, "target_sd": 7.5},
    "Level 3": {"target_mean": 200.0, "target_sd": 10.0},
}

LEVEL_LABEL_FIELD_MAP = {
    "Level 1": "level_1_label",
    "Level 2": "level_2_label",
    "Level 3": "level_3_label",
}


@dataclass(frozen=True)
class ZScoreRuleDefinition:
    rule_id: str
    severity: str
    scope: str
    description: str
    error_bias: str


RULE_DEFINITIONS = {
    "1_2s": ZScoreRuleDefinition(
        rule_id="1_2s",
        severity="warning",
        scope="within-run / within-level",
        description="本次检测单个水平结果位于均值同侧且超过 ±2SD，作为警告信号。",
        error_bias="warning",
    ),
    "1_3s": ZScoreRuleDefinition(
        rule_id="1_3s",
        severity="reject",
        scope="within-run / within-level",
        description="本次检测单个水平结果超过 ±3SD，提示明显随机误差风险。",
        error_bias="random",
    ),
    "2_2s": ZScoreRuleDefinition(
        rule_id="2_2s",
        severity="reject",
        scope="across-run / within-level",
        description="同一水平连续 2 次位于均值同侧且超过 ±2SD。",
        error_bias="systematic",
    ),
    "2of3_2s": ZScoreRuleDefinition(
        rule_id="2of3_2s",
        severity="reject",
        scope="within-run / across-level",
        description="同一次检测中 3 个水平里有 2 个位于均值同侧且超过 ±2SD。",
        error_bias="systematic",
    ),
    "R_4s": ZScoreRuleDefinition(
        rule_id="R_4s",
        severity="reject",
        scope="within-run / across-level",
        description="同一次检测中至少 2 个水平相差超过 4SD 且方向相反。",
        error_bias="random",
    ),
    "4_1s": ZScoreRuleDefinition(
        rule_id="4_1s",
        severity="reject",
        scope="across-run / within-level",
        description="同一水平连续 4 次位于均值同侧且超过 ±1SD。",
        error_bias="systematic",
    ),
    "3_1s": ZScoreRuleDefinition(
        rule_id="3_1s",
        severity="reject",
        scope="within-run / across-level",
        description="同一次检测中 3 个水平全部位于均值同侧且超过 ±1SD。",
        error_bias="systematic",
    ),
    "10_x": ZScoreRuleDefinition(
        rule_id="10_x",
        severity="reject",
        scope="across-run / within-level",
        description="同一水平连续 10 次位于均值同侧。",
        error_bias="systematic",
    ),
    "12_x": ZScoreRuleDefinition(
        rule_id="12_x",
        severity="reject",
        scope="across-run / within-level",
        description="同一水平连续 12 次位于均值同侧。",
        error_bias="systematic",
    ),
}


def get_phase_label(phase: str) -> str:
    return PHASE_LABELS.get(str(phase), str(phase))


def _normalize_level_outlier_fields(level_result: dict[str, Any]) -> dict[str, Any]:
    normalized = deepcopy(level_result)
    normalized["is_building_included"] = int(bool(normalized.get("is_building_included", 1)))
    normalized["is_outlier_suspect"] = int(bool(normalized.get("is_outlier_suspect", 0)))
    normalized["manual_status"] = normalize_outlier_manual_status(
        normalized.get("manual_status"),
        fallback=OUTLIER_MANUAL_STATUS_NORMAL,
    )
    normalized["outlier_status"] = derive_outlier_status(
        is_building_included=bool(normalized["is_building_included"]),
        is_suspect=bool(normalized["is_outlier_suspect"]),
        manual_status=normalized["manual_status"],
    )
    normalized["outlier_method"] = str(normalized.get("outlier_method", "") or "")
    normalized["grubbs_statistic"] = _float_or_none(normalized.get("grubbs_statistic"))
    normalized["grubbs_threshold"] = _float_or_none(normalized.get("grubbs_threshold"))
    normalized["handled_at"] = normalized.get("handled_at")
    return normalized


def _is_level_result_building_included(level_result: dict[str, Any]) -> bool:
    return bool(int(level_result.get("is_building_included", 1) or 0))


def _get_level_result(run: dict[str, Any], level_id: str) -> dict[str, Any] | None:
    for level_result in run.get("level_results", []):
        if str(level_result.get("level_id")) == str(level_id):
            return level_result
    return None


def compute_zscore(raw_value: float | None, target_mean: float | None, target_sd: float | None) -> float | None:
    if raw_value is None or target_mean is None or target_sd is None:
        return None
    if not math.isfinite(raw_value) or not math.isfinite(target_mean) or not math.isfinite(target_sd):
        return None
    if target_sd <= 0 or math.isclose(target_sd, 0.0, abs_tol=1e-12):
        return None
    return float((raw_value - target_mean) / target_sd)


def calculate_level_target_stats(raw_values: list[float]) -> dict[str, Any]:
    cleaned_values = [float(value) for value in raw_values if value is not None and math.isfinite(float(value))]
    if not cleaned_values:
        return {
            "count": 0,
            "target_mean": None,
            "target_sd": None,
            "target_cv": None,
        }

    mean_value = float(sum(cleaned_values) / len(cleaned_values))
    if len(cleaned_values) >= 2:
        variance = sum((value - mean_value) ** 2 for value in cleaned_values) / (len(cleaned_values) - 1)
        sd_value = math.sqrt(variance)
    else:
        sd_value = None
    cv_value = _safe_cv(mean_value, sd_value)
    return {
        "count": len(cleaned_values),
        "target_mean": mean_value,
        "target_sd": float(sd_value) if sd_value is not None else None,
        "target_cv": cv_value,
    }


def build_zscore_rule_templates() -> dict[str, dict[str, Any]]:
    template_specs = {
        "2_level_classic": {
            "label": "2-level classic",
            "level_ids": ["Level 1", "Level 2"],
            "rule_ids": ["1_2s", "1_3s", "2_2s", "R_4s", "4_1s", "10_x"],
            "required_n": 5,
            "note": "每次录入两个水平。进入正式期后，按两水平质控规则一起判断本次结果。",
        },
        "3_level_threes": {
            "label": "3-level threes",
            "level_ids": ["Level 1", "Level 2", "Level 3"],
            "rule_ids": ["1_2s", "1_3s", "2of3_2s", "R_4s", "3_1s", "12_x"],
            "required_n": 5,
            "note": "每次录入三个水平，按三水平质控规则一起判断本次结果。",
        },
    }

    templates: dict[str, dict[str, Any]] = {}
    for template_id, spec in template_specs.items():
        target_map: dict[str, dict[str, float | None]] = {}
        for level_id in spec["level_ids"]:
            target_mean = float(DEFAULT_TARGETS[level_id]["target_mean"])
            target_sd = float(DEFAULT_TARGETS[level_id]["target_sd"])
            target_map[level_id] = {
                "target_mean": target_mean,
                "target_sd": target_sd,
                "target_cv": _safe_cv(target_mean, target_sd),
            }
        templates[template_id] = {
            "template_id": template_id,
            "label": spec["label"],
            "level_ids": list(spec["level_ids"]),
            "rule_ids": list(spec["rule_ids"]),
            "rules": [rule_to_dict(RULE_DEFINITIONS[rule_id]) for rule_id in spec["rule_ids"]],
            "default_targets": target_map,
            "required_n": int(spec["required_n"]),
            "note": spec["note"],
        }
    return deepcopy(templates)


def get_template_id_for_level_count(level_count: int) -> str:
    normalized_level_count = int(level_count)
    if normalized_level_count == 2:
        return "2_level_classic"
    if normalized_level_count == 3:
        return "3_level_threes"
    raise ValueError("Z-score 水平数只能是 2 或 3。")


def get_level_ids_for_level_count(level_count: int) -> list[str]:
    template_id = get_template_id_for_level_count(level_count)
    return list(build_zscore_rule_templates()[template_id]["level_ids"])


def format_level_id_display(level_id: str) -> str:
    normalized_level_id = str(level_id or "").strip()
    if normalized_level_id.startswith("Level "):
        suffix = normalized_level_id.removeprefix("Level ").strip()
        if suffix:
            return f"水平 {suffix}"
    return normalized_level_id or "水平"


def get_zscore_level_label_map(batch: Any, level_ids: list[str] | None = None) -> dict[str, str]:
    resolved_level_ids = list(level_ids or get_level_ids_for_level_count(int(_mapping_get(batch, "level_count") or 2)))
    label_map: dict[str, str] = {}
    for level_id in resolved_level_ids:
        field_name = LEVEL_LABEL_FIELD_MAP[level_id]
        cleaned_label = str(_mapping_get(batch, field_name) or "").strip()
        label_map[level_id] = cleaned_label or level_id
    return label_map


def format_zscore_level_label_summary(batch: Any, level_ids: list[str] | None = None) -> str:
    label_map = get_zscore_level_label_map(batch, level_ids)
    segments = []
    for level_id, level_label in label_map.items():
        display_level = format_level_id_display(level_id)
        if level_label == level_id:
            segments.append(display_level)
        else:
            segments.append(f"{display_level}：{level_label}")
    return " | ".join(segments)


def build_zscore_batch_summary_items(
    batch: Any,
    phase_label: str,
    formal_rules_enabled: bool,
    template_label: str,
    level_ids: list[str] | None = None,
) -> list[tuple[str, str]]:
    resolved_level_ids = list(level_ids or get_level_ids_for_level_count(int(_mapping_get(batch, "level_count") or 2)))
    return [
        ("当前阶段", str(phase_label)),
        ("全部水平已完成建靶", "是" if formal_rules_enabled else "否"),
        ("正式规则已启用", "是" if formal_rules_enabled else "否"),
        ("项目名称", str(_mapping_get(batch, "project_name") or "-")),
        ("批次编号", str(_mapping_get(batch, "id") or "-")),
        ("仪器", str(_mapping_get(batch, "instrument") or "-")),
        ("试剂", str(_mapping_get(batch, "reagent") or "-")),
        ("质控品", str(_mapping_get(batch, "qc_material") or "-")),
        ("浓度", str(_mapping_get(batch, "concentration") or "-")),
        ("水平说明", format_zscore_level_label_summary(batch, resolved_level_ids)),
        ("质控品批号", str(_mapping_get(batch, "lot_no") or "-")),
        ("水平数", f"{int(_mapping_get(batch, 'level_count') or 0)} 水平"),
        ("规则组合", str(template_label or "-")),
    ]


def get_building_stat_run_ids(history_runs: list[dict[str, Any]]) -> set[int]:
    ordered_runs: list[tuple[int, dict[str, Any]]] = []
    for index, run in enumerate(history_runs, start=1):
        run_id = int(run.get("run_id") or index)
        ordered_runs.append((run_id, run))
    ordered_runs.sort(
        key=lambda item: (
            get_zscore_display_sequence(item[1]),
            item[0],
        )
    )

    building_run_ids: set[int] = set()
    saw_building_prefix = False
    building_window_closed = False
    for run_id, run in ordered_runs:
        current_phase = _normalize_run_phase(run.get("phase"))
        if not building_window_closed and current_phase == PHASE_TARGET_BUILDING:
            building_run_ids.add(run_id)
            saw_building_prefix = True
            continue
        if not building_window_closed and current_phase == PHASE_FORMAL_QC and saw_building_prefix:
            building_run_ids.add(run_id)
            building_window_closed = True
            continue
        building_window_closed = True
    return building_run_ids


def get_zscore_display_sequence(run: dict[str, Any]) -> int:
    return int(run.get("test_sequence") or run.get("run_id") or run.get("id") or 0)


def sort_zscore_runs_for_maintenance(
    saved_runs: list[dict[str, Any]],
    *,
    reverse: bool = True,
) -> list[dict[str, Any]]:
    return sorted(
        deepcopy(saved_runs),
        key=lambda run: (
            get_zscore_display_sequence(run),
            int(run.get("run_id") or run.get("id") or 0),
        ),
        reverse=reverse,
    )


def build_zscore_maintenance_dialog_state(
    action: str,
    available_runs: list[dict[str, Any]],
    preferred_run_id: int | None = None,
) -> dict[str, Any]:
    normalized_action = str(action or "").strip().lower()
    notice_map = {
        "update": "Z-score 检测记录已更新，并已完成整批次重算。",
        "delete": "Z-score 检测记录已删除，并已完成整批次重算。",
    }
    if normalized_action not in notice_map:
        raise ValueError(f"不支持的维护动作：{action}")

    ordered_runs = sort_zscore_runs_for_maintenance(available_runs)
    valid_run_ids = {int(run.get("run_id") or run.get("id") or 0) for run in ordered_runs}
    selected_run_id: int | None = None
    if preferred_run_id is not None and int(preferred_run_id) in valid_run_ids:
        selected_run_id = int(preferred_run_id)
    elif ordered_runs:
        selected_run_id = int(ordered_runs[0].get("run_id") or ordered_runs[0].get("id") or 0)

    return {
        "keep_dialog_open": True,
        "selected_run_id": selected_run_id,
        "dialog_notice": notice_map[normalized_action],
    }


def _build_zscore_plot_dataframe_impl(
    saved_runs: list[dict[str, Any]],
    draft_run: dict[str, Any] | None = None,
    display_phase: str | None = None,
) -> pd.DataFrame:
    expected_columns = [
        "target_profile_id", "actual_reagent_lot", "context_id",
        "run_id",
        "test_sequence",
        "run_index",
        "test_time",
        "level_id",
        "zscore",
        "run_status",
        "status",
        "rule_hits",
        "raw_value",
        "log_value",
        "building_reference_mean",
        "building_reference_sd",
        "formal_reference_mean",
        "formal_reference_sd",
        "phase",
        "plot_phase",
        "is_building_stat_point",
        "is_preview",
        "manual_note",
        "is_building_included",
        "outlier_status",
        "manual_status",
        "grubbs_statistic",
        "grubbs_threshold",
    ]
    building_run_ids = get_building_stat_run_ids(saved_runs)
    reference_map = _build_plot_reference_map(saved_runs, building_run_ids)
    rows: list[dict[str, Any]] = []
    for index, run in enumerate(saved_runs, start=1):
        run_id = int(run.get("run_id") or index)
        test_sequence = get_zscore_display_sequence(run)
        run_phase = _normalize_run_phase(run.get("phase"))
        is_building_stat_point = run_id in building_run_ids
        if display_phase == PHASE_TARGET_BUILDING and not is_building_stat_point:
            continue
        if display_phase == PHASE_FORMAL_QC and run_phase != PHASE_FORMAL_QC:
            continue
        for level_result in run.get("level_results", []):
            level_id = str(level_result.get("level_id"))
            raw_value = level_result.get("raw_value")
            if raw_value is None:
                continue
            if run_phase == PHASE_TARGET_BUILDING and not _is_level_result_building_included(level_result):
                continue
            reference_profile = reference_map.get((run_id, level_id), {})
            rows.append(
                {
                    "target_profile_id":run.get("target_profile_id"),"actual_reagent_lot":run.get("actual_reagent_lot","未记录"),"context_id":run.get("context_id"),
                    "run_id": run_id,
                    "test_sequence": test_sequence,
                    "run_index": test_sequence,
                    "test_time": run.get("test_time"),
                    "level_id": level_id,
                    "zscore": level_result.get("zscore"),
                    "run_status": run.get("run_status", "pending"),
                    "status": level_result.get("status", run.get("run_status", "accept")),
                    "rule_hits": ",".join(level_result.get("rule_hits_local", [])),
                    "raw_value": raw_value,
                    "log_value": level_result.get("log_value"),
                    "building_reference_mean": reference_profile.get("building_reference_mean"),
                    "building_reference_sd": reference_profile.get("building_reference_sd"),
                    "formal_reference_mean": level_result.get("target_mean") if run.get("target_profile_id") else reference_profile.get("formal_reference_mean"),
                    "formal_reference_sd": level_result.get("target_sd") if run.get("target_profile_id") else reference_profile.get("formal_reference_sd"),
                    "phase": run_phase,
                    "plot_phase": run_phase,
                    "is_building_stat_point": is_building_stat_point,
                    "is_preview": False,
                    "manual_note": str(run.get("manual_note", "") or ""),
                    "is_building_included": int(level_result.get("is_building_included", 1) or 0),
                    "outlier_status": str(level_result.get("outlier_status", "") or ""),
                    "manual_status": str(level_result.get("manual_status", "") or ""),
                    "grubbs_statistic": _float_or_none(level_result.get("grubbs_statistic")),
                    "grubbs_threshold": _float_or_none(level_result.get("grubbs_threshold")),
                }
            )

    if draft_run and draft_run.get("run_status") != "pending":
        draft_phase = _normalize_run_phase(draft_run.get("phase"))
        draft_is_building_stat_point = draft_phase == PHASE_TARGET_BUILDING
        if not (
            display_phase == PHASE_TARGET_BUILDING and not draft_is_building_stat_point
            or display_phase == PHASE_FORMAL_QC and draft_phase != PHASE_FORMAL_QC
        ):
            preview_sequence = max((int(run.get("test_sequence") or 0) for run in saved_runs), default=0) + 1
            for level_result in draft_run.get("level_results", []):
                raw_value = level_result.get("raw_value")
                if raw_value is None:
                    continue
                rows.append(
                    {
                        "run_id": preview_sequence,
                        "test_sequence": preview_sequence,
                        "run_index": preview_sequence,
                        "test_time": draft_run.get("test_time"),
                        "level_id": level_result.get("level_id"),
                        "zscore": level_result.get("zscore"),
                        "run_status": draft_run.get("run_status", "pending"),
                        "status": level_result.get("status", draft_run.get("run_status", "accept")),
                        "rule_hits": ",".join(level_result.get("rule_hits_local", [])),
                        "raw_value": raw_value,
                        "log_value": level_result.get("log_value"),
                        "building_reference_mean": level_result.get("target_mean") if draft_phase == PHASE_TARGET_BUILDING else None,
                        "building_reference_sd": level_result.get("target_sd") if draft_phase == PHASE_TARGET_BUILDING else None,
                        "formal_reference_mean": level_result.get("target_mean") if draft_phase == PHASE_FORMAL_QC else None,
                        "formal_reference_sd": level_result.get("target_sd") if draft_phase == PHASE_FORMAL_QC else None,
                        "phase": draft_phase,
                        "plot_phase": draft_phase,
                        "is_building_stat_point": draft_is_building_stat_point,
                        "is_preview": True,
                        "manual_note": str(draft_run.get("manual_note", "") or ""),
                        "is_building_included": int(level_result.get("is_building_included", 1) or 0),
                        "outlier_status": str(level_result.get("outlier_status", "") or ""),
                        "manual_status": str(level_result.get("manual_status", "") or ""),
                        "grubbs_statistic": _float_or_none(level_result.get("grubbs_statistic")),
                        "grubbs_threshold": _float_or_none(level_result.get("grubbs_threshold")),
                    }
                )

    return pd.DataFrame(rows, columns=expected_columns)


def build_zscore_plot_dataframe(
    saved_runs: list[dict[str, Any]],
    draft_run: dict[str, Any] | None = None,
    display_phase: str | None = None,
) -> pd.DataFrame:
    with profile_timer(
        "build_zscore_plot_dataframe",
        runs=0 if saved_runs is None else len(saved_runs),
        display_phase=display_phase,
        has_draft=bool(draft_run),
    ):
        return _build_zscore_plot_dataframe_impl(
            saved_runs=saved_runs,
            draft_run=draft_run,
            display_phase=display_phase,
        )


def _build_plot_reference_map(
    saved_runs: list[dict[str, Any]],
    building_run_ids: set[int],
) -> dict[tuple[int, str], dict[str, float | None]]:
    reference_map: dict[tuple[int, str], dict[str, float | None]] = {}
    if not saved_runs:
        return reference_map

    ordered_runs = sorted(
        saved_runs,
        key=lambda run: (
            get_zscore_display_sequence(run),
            int(run.get("run_id") or run.get("id") or 0),
        ),
    )
    level_ids = sorted(
        {
            str(level_result.get("level_id"))
            for run in ordered_runs
            for level_result in run.get("level_results", [])
            if level_result.get("level_id")
        }
    )

    for level_id in level_ids:
        building_values: list[float] = []
        ordered_building_runs = [
            run
            for run in ordered_runs
            if int(run.get("run_id") or 0) in building_run_ids
        ]
        for run in ordered_building_runs:
            run_id = int(run.get("run_id") or 0)
            level_result = _get_level_result(run, level_id)
            if level_result is None or not _is_level_result_building_included(level_result):
                continue
            raw_value = _float_or_none(level_result.get("raw_value"))
            if raw_value is None:
                continue
            building_values.append(float(raw_value))
            stats = calculate_level_target_stats(building_values)
            reference_map.setdefault((run_id, level_id), {})
            reference_map[(run_id, level_id)]["building_reference_mean"] = stats["target_mean"]
            reference_map[(run_id, level_id)]["building_reference_sd"] = stats["target_sd"]

        final_stats = calculate_level_target_stats(building_values)
        for run in ordered_runs:
            run_id = int(run.get("run_id") or 0)
            reference_map.setdefault((run_id, level_id), {})
            reference_map[(run_id, level_id)]["formal_reference_mean"] = final_stats["target_mean"]
            reference_map[(run_id, level_id)]["formal_reference_sd"] = final_stats["target_sd"]
    return reference_map


def resolve_zscore_batch_context(batch_id: int) -> dict[str, Any]:
    batch = get_zscore_batch(batch_id)
    level_count = int(batch["level_count"])
    template_id = get_template_id_for_level_count(level_count)
    template = deepcopy(build_zscore_rule_templates()[template_id])
    required_level_ids = list(template["level_ids"])
    level_label_map = get_zscore_level_label_map(batch, required_level_ids)
    return {
        "batch": batch,
        "level_count": level_count,
        "template_id": template_id,
        "template": template,
        "required_level_ids": required_level_ids,
        "level_label_map": level_label_map,
        "level_label_summary": format_zscore_level_label_summary(batch, required_level_ids),
        "required_n": int(batch["target_n"] or template["required_n"]),
    }


@read_snapshot()
def get_zscore_level_results(
    run_id: int | None = None,
    batch_id: int | None = None,
    template_id: str | None = None,
) -> list[dict[str, Any]]:
    dataframe = get_zscore_level_results_df(run_id=run_id, batch_id=batch_id, rule_template_id=template_id)
    if dataframe.empty:
        return []

    rows: list[dict[str, Any]] = []
    for record in dataframe.to_dict(orient="records"):
        rows.append(
            _normalize_level_outlier_fields(
                {
                    "id": int(record["id"]),
                    "run_id": int(record["run_id"]),
                    "level_id": str(record["level_id"]),
                    "raw_value": _float_or_none(record.get("raw_value")),
                    "log_value": _float_or_none(record.get("log_value")),
                    "zscore": _float_or_none(record.get("zscore")),
                    "status": str(record.get("level_status", "pending")),
                    "rule_hits_local": _parse_json_list(record.get("rule_hits_local")),
                    "is_in_control_for_realtime_stats": bool(record.get("is_in_control_for_realtime_stats", 0)),
                    "created_at": record.get("created_at"),
                    "phase": _normalize_run_phase(record.get("phase")),
                    "run_status": str(record.get("run_status", "pending")),
                    "rule_template_id": record.get("rule_template_id"),
                    "test_time": record.get("test_time"),
                    "is_building_included": int(record.get("is_building_included", 1) or 0),
                    "is_outlier_suspect": int(record.get("is_outlier_suspect", 0) or 0),
                    "outlier_status": record.get("outlier_status"),
                    "outlier_method": record.get("outlier_method"),
                    "grubbs_statistic": record.get("grubbs_statistic"),
                    "grubbs_threshold": record.get("grubbs_threshold"),
                    "manual_status": record.get("manual_status"),
                    "handled_at": record.get("handled_at"),
                }
            )
        )
    from services.retest_history_service import exclusions_for_results
    batch = int(dataframe["batch_id"].iloc[0])
    with read_snapshot() as connection:
        excluded = exclusions_for_results(connection, "zscore", batch)
        affected = excluded.keys() & {level["run_id"] for level in rows}
        if affected:
            reviewed = review_retest_rules(batch, excluded, affected_result_ids=affected)
            for level in rows:
                run = reviewed.get(level["run_id"])
                if run:
                    effective = _get_level_result(run, level["level_id"])
                    for key in ("status", "rule_hits_local", "is_in_control_for_realtime_stats", "run_status"):
                        level[key] = effective[key]
    return rows


@read_snapshot()
def get_zscore_runs(batch_id: int, template_id: str | None = None) -> list[dict[str, Any]]:
    with profile_timer("get_zscore_runs", batch_id=batch_id, template_id=template_id):
        batch_context = resolve_zscore_batch_context(batch_id)
        batch = batch_context["batch"]
        resolved_template_id = str(template_id or batch_context["template_id"])
        required_level_ids = list(batch_context["required_level_ids"])
        required_n = int(batch_context["required_n"])
        current_phase = determine_zscore_phase(
            get_zscore_level_targets(batch_id, resolved_template_id, required_n=required_n, review_realtime=False),
            required_level_ids,
        )
        raw_runs = [
            run
            for run in db_get_zscore_runs_with_levels_for_batch(batch_id)
            if str(run.get("rule_template_id") or resolved_template_id) == resolved_template_id
        ]
        if not raw_runs:
            return []

        runs: list[dict[str, Any]] = []
        for record in raw_runs:
            run_id = int(record["id"])
            phase = _normalize_run_phase(record.get("phase"))
            level_results = []
            for level_result in record.get("level_results", []):
                level_results.append(
                    _normalize_level_outlier_fields(
                        {
                            **deepcopy(level_result),
                            "status": str(
                                level_result.get(
                                    "status",
                                    level_result.get("level_status", "pending"),
                                )
                            ),
                            "phase": phase,
                            "run_status": str(record.get("run_status", "pending")),
                            "rule_template_id": str(record.get("rule_template_id", "")),
                            "test_time": pd.to_datetime(record.get("test_time")),
                        }
                    )
                )
            runs.append(
                {
                    "run_id": run_id,
                    "id": run_id,
                    "test_sequence": (
                        int(record["test_sequence"]) if record.get("test_sequence") is not None else run_id
                    ),
                    "batch_id": int(record["batch_id"]),
                    "project_id": int(record["project_id"]),
                    "project_name": batch["project_name"] if "project_name" in batch.keys() else None,
                    "test_time": pd.to_datetime(record.get("test_time")),
                    "operator": str(record.get("operator", "") or ""),
                    "level_count": int(record.get("level_count", 0) or 0),
                    "phase": phase,
                    "phase_label": get_phase_label(phase),
                    "run_status": str(record.get("run_status", "pending")),
                    "rule_template_id": str(record.get("rule_template_id", "")),
                    "rule_hits_run": _parse_json_list(record.get("rule_hits_run")),
                    "error_type_hint": str(record.get("error_type_hint", "unknown")),
                    "analysis_prompt": str(record.get("analysis_prompt", "") or ""),
                    "manual_note": str(record.get("manual_note", "") or ""),
                    "created_at": pd.to_datetime(record.get("created_at")),
                    "formal_rules_enabled": phase == PHASE_FORMAL_QC,
                    "level_results": sorted(level_results, key=lambda item: item["level_id"]),
                }
            )
        from services.lot_lifecycle_service import result_context_map
        from services.retest_history_service import exclusions_for_results
        with read_snapshot() as c:
            contexts=result_context_map(c,"zscore",batch_id)
            confirmed_parameters={r["id"]:{l["level_id"]:l for l in json.loads(r["levels_json"])} for r in c.execute("SELECT id,levels_json FROM qc_target_profiles WHERE qc_method='zscore' AND batch_id=?",(batch_id,))}
            excluded = exclusions_for_results(c, "zscore", batch_id)
            reviewed = _review_zscore_history(c, batch_id, runs, excluded, excluded.keys())
            runs = [reviewed.get(run["id"], run) for run in runs]
        for run in runs:
            context=contexts.get(run["id"],{})
            run["target_profile_id"]=context.get("target_profile_id")
            run["actual_reagent_lot"]=context.get("reagent_lot_no") or "未记录"
            run["context_id"]=context.get("id")
            for level in run["level_results"]:
                parameters=confirmed_parameters.get(run["target_profile_id"],{}).get(level["level_id"])
                if parameters:
                    level["target_mean"]=float(parameters["mean"]);level["target_sd"]=float(parameters["sd"])
        formal_started = current_phase == PHASE_FORMAL_QC
        for run in runs:
            run["is_locked_for_maintenance"] = bool(
                formal_started and str(run.get("phase")) == PHASE_TARGET_BUILDING
            )
        return sorted(
            runs,
            key=lambda run: (
                get_zscore_display_sequence(run),
                int(run.get("run_id") or run.get("id") or 0),
            ),
        )


@read_snapshot()
def get_zscore_level_targets(
    batch_id: int,
    template_id: str,
    required_n: int | None = None,
    at_time=None,
    use_confirmed: bool = True,
    *,
    review_realtime: bool = True,
) -> dict[str, dict[str, Any]]:
    templates = build_zscore_rule_templates()
    template = templates[template_id]
    target_n = int(required_n or template.get("required_n") or 5)

    dataframe = get_zscore_level_targets_df(batch_id)
    target_rows = {
        str(record["level_id"]): record
        for record in dataframe.to_dict(orient="records")
        if str(record.get("level_id")) in template["level_ids"]
    }

    profiles: dict[str, dict[str, Any]] = {}
    for level_id in template["level_ids"]:
        record = target_rows.get(level_id, {})
        profiles[level_id] = _build_target_profile(
            level_id=level_id,
            required_n=int(record.get("required_n") or target_n),
            vendor_reference_mean=_float_or_none(record.get("vendor_reference_mean")),
            vendor_reference_sd=_float_or_none(record.get("vendor_reference_sd")),
            vendor_reference_cv=_float_or_none(record.get("vendor_reference_cv")),
            vendor_reference_source_note=_string_or_none(record.get("vendor_reference_source_note")),
            provisional_mean=_float_or_none(record.get("provisional_mean")),
            provisional_sd=_float_or_none(record.get("provisional_sd")),
            provisional_cv=_float_or_none(record.get("provisional_cv")),
            final_target_mean=_float_or_none(record.get("final_target_mean")),
            final_target_sd=_float_or_none(record.get("final_target_sd")),
            final_target_cv=_float_or_none(record.get("final_target_cv")),
            realtime_mean=_float_or_none(record.get("realtime_mean")),
            realtime_sd=_float_or_none(record.get("realtime_sd")),
            realtime_cv=_float_or_none(record.get("realtime_cv")),
            collected_n=int(record.get("collected_n", 0) or 0),
            is_ready=bool(record.get("is_ready", 0)),
            phase=_normalize_run_phase(record.get("phase")),
        )
    if review_realtime:
        from services.retest_history_service import exclusions_for_results
        with read_snapshot() as connection:
            excluded = exclusions_for_results(connection, "zscore", batch_id)
            if excluded:
                runs = db_get_zscore_runs_with_levels_for_batch(batch_id)
                reviewed = _review_zscore_history(connection, batch_id, runs, excluded, excluded.keys())
                current = [reviewed.get(run["id"], run) for run in runs if run["rule_template_id"] == template_id]
                for level_id, stats in calculate_formal_realtime_stats(current, template["level_ids"]).items():
                    for key in ("realtime_mean", "realtime_sd", "realtime_cv"):
                        profiles[level_id][key] = stats[key]
    from services.lot_lifecycle_service import overlay_zscore_profiles,target_profile
    return overlay_zscore_profiles(profiles,target_profile("zscore",batch_id,at_time)) if use_confirmed else profiles


def upsert_zscore_level_target(batch_id: int, level_id: str, **fields) -> None:
    payload = deepcopy(fields)

    if "vendor_reference_mean" in payload or "vendor_reference_sd" in payload:
        payload["vendor_reference_cv"] = _safe_cv(
            payload.get("vendor_reference_mean"),
            payload.get("vendor_reference_sd"),
        )
    if "provisional_mean" in payload or "provisional_sd" in payload:
        payload["provisional_cv"] = _safe_cv(payload.get("provisional_mean"), payload.get("provisional_sd"))
    if "final_target_mean" in payload or "final_target_sd" in payload:
        payload["final_target_cv"] = _safe_cv(payload.get("final_target_mean"), payload.get("final_target_sd"))
    if "realtime_mean" in payload or "realtime_sd" in payload:
        payload["realtime_cv"] = _safe_cv(payload.get("realtime_mean"), payload.get("realtime_sd"))

    db_upsert_zscore_level_target(batch_id, level_id, **payload)


def build_level_target_profiles(
    history_runs: list[dict[str, Any]] | None = None,
    template_id: str = "2_level_classic",
    required_n: int | None = None,
    batch_id: int | None = None,
) -> dict[str, dict[str, Any]]:
    if batch_id is not None:
        return get_zscore_level_targets(batch_id, template_id, required_n=required_n)

    templates = build_zscore_rule_templates()
    template = templates[template_id]
    target_n = int(required_n or template.get("required_n") or 5)
    history_runs = history_runs or []

    target_profiles: dict[str, dict[str, Any]] = {}
    for level_id in template["level_ids"]:
        building_values: list[float] = []
        for run in history_runs:
            if _normalize_run_phase(run.get("phase")) != PHASE_TARGET_BUILDING:
                continue
            level_result = _get_level_result(run, level_id)
            if level_result is None or not _is_level_result_building_included(level_result):
                continue
            raw_value = _float_or_none(level_result.get("raw_value"))
            if raw_value is not None:
                building_values.append(float(raw_value))

        provisional_stats = calculate_level_target_stats(building_values)
        final_stats = (
            calculate_level_target_stats(building_values[:target_n])
            if len(building_values) >= target_n
            else {"target_mean": None, "target_sd": None, "target_cv": None}
        )
        is_ready = len(building_values) >= target_n and final_stats["target_sd"] is not None
        target_profiles[level_id] = _build_target_profile(
            level_id=level_id,
            required_n=target_n,
            provisional_mean=provisional_stats["target_mean"],
            provisional_sd=provisional_stats["target_sd"],
            provisional_cv=provisional_stats["target_cv"],
            final_target_mean=final_stats["target_mean"] if is_ready else None,
            final_target_sd=final_stats["target_sd"] if is_ready else None,
            final_target_cv=final_stats["target_cv"] if is_ready else None,
            collected_n=len(building_values),
            is_ready=is_ready,
            phase=PHASE_FORMAL_QC if is_ready else PHASE_TARGET_BUILDING,
        )
    return target_profiles


def get_effective_building_run_count(
    target_profiles: dict[str, dict[str, Any]],
    required_level_ids: list[str] | None = None,
) -> int:
    level_ids = required_level_ids or list(target_profiles.keys())
    if not level_ids:
        return 0
    return min(
        int(target_profiles.get(level_id, {}).get("collected_n", 0) or 0)
        for level_id in level_ids
    )


def should_enable_formal_rules(
    target_profiles: dict[str, dict[str, Any]],
    required_level_ids: list[str] | None = None,
) -> bool:
    level_ids = required_level_ids or list(target_profiles.keys())
    if not level_ids:
        return False
    if not all(bool(target_profiles.get(level_id, {}).get("is_ready")) for level_id in level_ids):
        return False

    if all(target_profiles[level].get("target_profile_id") for level in level_ids):
        return True

    required_counts = [
        int(target_profiles.get(level_id, {}).get("required_n", 0) or 0)
        for level_id in level_ids
    ]
    if not required_counts:
        return False

    effective_building_count = get_effective_building_run_count(target_profiles, level_ids)
    required_count = max(required_counts)
    if required_count <= 0:
        return False
    return effective_building_count >= required_count


def determine_zscore_phase(
    target_profiles: dict[str, dict[str, Any]],
    required_level_ids: list[str] | None = None,
) -> str:
    return PHASE_FORMAL_QC if should_enable_formal_rules(target_profiles, required_level_ids) else PHASE_TARGET_BUILDING


def calculate_formal_realtime_stats(
    history_runs: list[dict[str, Any]],
    level_ids: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    inferred_level_ids = level_ids or sorted(
        {
            level_result.get("level_id")
            for run in history_runs
            for level_result in run.get("level_results", [])
            if level_result.get("level_id")
        }
    )
    raw_values_by_level: dict[str, list[float]] = {level_id: [] for level_id in inferred_level_ids}

    for run in history_runs:
        if _normalize_run_phase(run.get("phase")) != PHASE_FORMAL_QC:
            continue
        for level_result in run.get("level_results", []):
            level_id = str(level_result.get("level_id"))
            if level_id not in raw_values_by_level:
                continue
            if not bool(level_result.get("is_in_control_for_realtime_stats", False)):
                continue
            raw_value = _float_or_none(level_result.get("raw_value"))
            if raw_value is not None:
                raw_values_by_level[level_id].append(raw_value)

    realtime_profiles: dict[str, dict[str, Any]] = {}
    for level_id, raw_values in raw_values_by_level.items():
        stats = calculate_level_target_stats(raw_values)
        realtime_profiles[level_id] = {
            "count": stats["count"],
            "realtime_mean": stats["target_mean"],
            "realtime_sd": stats["target_sd"],
            "realtime_cv": stats["target_cv"],
        }
    return realtime_profiles


def _merge_persisted_zscore_run(
    current_run: dict[str, Any],
    persisted_run: dict[str, Any],
    batch,
    template_id: str,
) -> dict[str, Any]:
    merged_run = deepcopy(current_run)
    run_id = int(persisted_run["id"])
    merged_run["run_id"] = run_id
    merged_run["id"] = run_id
    merged_run["batch_id"] = int(persisted_run["batch_id"])
    merged_run["project_id"] = int(persisted_run.get("project_id") or batch["project_id"])
    merged_run["project_name"] = batch["project_name"] if "project_name" in batch.keys() else None
    merged_run["rule_template_id"] = template_id
    merged_run["test_sequence"] = (
        int(persisted_run["test_sequence"])
        if persisted_run.get("test_sequence") is not None
        else run_id
    )
    merged_run["test_time"] = pd.to_datetime(persisted_run.get("test_time"))
    merged_run["created_at"] = pd.to_datetime(persisted_run.get("created_at"))
    merged_run["manual_note"] = str(persisted_run.get("manual_note", "") or "")

    persisted_levels = {
        str(level_result.get("level_id")): level_result
        for level_result in persisted_run.get("level_results", [])
    }
    for level_result in merged_run.get("level_results", []):
        persisted_level = persisted_levels.get(str(level_result.get("level_id")), {})
        if persisted_level.get("id") is not None:
            level_result["id"] = int(persisted_level["id"])
        level_result["run_id"] = run_id
        level_result.update(
            _normalize_level_outlier_fields(
                {
                    **level_result,
                    "is_building_included": persisted_level.get(
                        "is_building_included",
                        level_result.get("is_building_included", 1),
                    ),
                    "is_outlier_suspect": persisted_level.get(
                        "is_outlier_suspect",
                        level_result.get("is_outlier_suspect", 0),
                    ),
                    "outlier_status": persisted_level.get(
                        "outlier_status",
                        level_result.get("outlier_status"),
                    ),
                    "outlier_method": persisted_level.get(
                        "outlier_method",
                        level_result.get("outlier_method", ""),
                    ),
                    "grubbs_statistic": persisted_level.get(
                        "grubbs_statistic",
                        level_result.get("grubbs_statistic"),
                    ),
                    "grubbs_threshold": persisted_level.get(
                        "grubbs_threshold",
                        level_result.get("grubbs_threshold"),
                    ),
                    "manual_status": persisted_level.get(
                        "manual_status",
                        level_result.get("manual_status"),
                    ),
                    "handled_at": persisted_level.get("handled_at", level_result.get("handled_at")),
                }
            )
        )
    return merged_run


def _persist_zscore_building_outlier_snapshots(batch_id: int, runs: list[dict[str, Any]]) -> None:
    snapshot_rows: list[dict[str, object]] = []
    for run in runs:
        for level_result in run.get("level_results", []):
            if level_result.get("id") is None:
                continue
            snapshot_rows.append(
                {
                    "id": int(level_result["id"]),
                    "is_outlier_suspect": level_result.get("is_outlier_suspect", 0),
                    "outlier_status": level_result.get("outlier_status"),
                    "outlier_method": level_result.get("outlier_method", ""),
                    "grubbs_statistic": level_result.get("grubbs_statistic"),
                    "grubbs_threshold": level_result.get("grubbs_threshold"),
                }
            )
    db_save_zscore_level_outlier_snapshot(batch_id, snapshot_rows)


def _create_zscore_run_impl(
    batch_id: int,
    test_time: Any,
    operator: str,
    level_results: list[dict[str, Any]],
    template_id: str,
    required_n: int | None = None,
    manual_note: str = "",
    lot_selection: dict | None = None,
) -> dict[str, Any]:
    from services.time_service import validate_detection_time
    test_time = validate_detection_time(test_time)
    batch_context = resolve_zscore_batch_context(batch_id)
    batch = batch_context["batch"]
    expected_template_id = str(batch_context["template_id"])
    if template_id != expected_template_id:
        raise ValueError("当前 Z-score 批次的规则组合必须与项目的水平数配置一致。")

    template = deepcopy(batch_context["template"])
    target_n = int(required_n or batch_context["required_n"])

    normalized_level_results = _normalize_input_level_results(level_results, template)
    for level_result in normalized_level_results:
        if level_result.get("raw_value") is None:
            raise ValueError(f"{level_result['level_id']} 输入值不能为空")

    history_runs = get_zscore_runs(batch_id, template_id)
    next_test_sequence = max((int(run.get("test_sequence") or 0) for run in history_runs), default=0) + 1
    from services.lot_lifecycle_service import target_profile,create_target_profile,overlay_zscore_profiles
    has_later_runs=any(pd.Timestamp(run["test_time"])>pd.Timestamp(test_time) for run in history_runs)
    history_runs=sorted([run for run in history_runs if pd.Timestamp(run["test_time"])<=pd.Timestamp(test_time)],key=lambda run:(pd.Timestamp(run["test_time"]),run["id"]))
    version=target_profile("zscore",batch_id,test_time)
    target_profiles=get_zscore_level_targets(batch_id,template_id,required_n=target_n,at_time=test_time)
    if has_later_runs and version is None:
        target_profiles=build_level_target_profiles(history_runs,template_id,required_n=target_n)
    if version is None and target_profile("zscore",batch_id,"9999-12-31") is None and determine_zscore_phase(target_profiles,template["level_ids"]) == PHASE_FORMAL_QC:
        if all(float(target_profiles[level].get("final_target_sd") or 0)>0 for level in template["level_ids"]):
            version_id=create_target_profile(method="zscore",batch_id=batch_id,
                levels=[{"level_id":level,"mean":target_profiles[level]["final_target_mean"],"sd":target_profiles[level]["final_target_sd"]} for level in template["level_ids"]],
                source="building",evidence="由各水平有效建靶记录固化",confirmed_by="系统：既有建靶规则",effective_at=test_time,
                source_result_ids=sorted(get_building_stat_run_ids(history_runs)))
            version=target_profile("zscore",batch_id,profile_id=version_id)
            target_profiles=overlay_zscore_profiles(target_profiles,version)
    if version:
        lot_selection={**(lot_selection or {}),"target_profile_id":version["id"]}
        history_runs=[run for run in history_runs if run.get("target_profile_id")==version["id"] or (version["version_no"]==1 and version["source"]=="building" and run.get("target_profile_id") is None and run["phase"]==PHASE_FORMAL_QC)]
    current_phase = determine_zscore_phase(target_profiles, template["level_ids"])
    updated_profiles = deepcopy(target_profiles)
    rule_history = history_runs
    if current_phase == PHASE_FORMAL_QC:
        from database import get_connection
        from services.retest_history_service import exclusions_at_time
        with get_connection() as connection:
            excluded = exclusions_at_time(connection, "zscore", batch_id, test_time)
        rule_history = [run for run in history_runs if run["id"] not in excluded]

    if current_phase == PHASE_TARGET_BUILDING:
        for level_result in normalized_level_results:
            level_id = str(level_result["level_id"])
            updated_profiles[level_id] = _advance_building_profile(
                updated_profiles[level_id],
                float(level_result["raw_value"]),
                target_n,
            )

    current_run = evaluate_zscore_run_with_phase(
        normalized_level_results,
        rule_history,
        template_id,
        required_n=target_n,
        target_profiles=updated_profiles,
        phase_override=current_phase,
    )
    current_run["test_time"] = pd.Timestamp(test_time)
    current_run["operator"] = str(operator or "").strip()
    current_run["test_sequence"] = next_test_sequence
    current_run["template_id"] = template_id
    current_run["template_label"] = template["label"]
    current_run["manual_note"] = str(manual_note or "")

    is_realtime_accepted_run = current_phase == PHASE_FORMAL_QC and current_run["run_status"] == "accept"
    for level_result in current_run["level_results"]:
        level_result["is_in_control_for_realtime_stats"] = bool(
            is_realtime_accepted_run and level_result.get("status") == "accept"
        )

    if current_phase == PHASE_FORMAL_QC:
        realtime_profiles = calculate_formal_realtime_stats(
            [*history_runs, current_run],
            template["level_ids"],
        )
        for level_id in template["level_ids"]:
            updated_profiles[level_id]["realtime_mean"] = realtime_profiles[level_id]["realtime_mean"]
            updated_profiles[level_id]["realtime_sd"] = realtime_profiles[level_id]["realtime_sd"]
            updated_profiles[level_id]["realtime_cv"] = realtime_profiles[level_id]["realtime_cv"]

    for level_id in template["level_ids"]:
        _persist_target_profile(batch_id, level_id, updated_profiles[level_id], target_n)
    db_update_zscore_batch_effective_building_count(
        batch_id,
        get_effective_building_run_count(updated_profiles, template["level_ids"]),
    )

    run_id = db_add_zscore_run(
        batch_id=batch_id,
        project_id=int(batch["project_id"]),
        test_sequence=next_test_sequence,
        test_time=_format_test_time(current_run["test_time"]),
        operator=current_run["operator"],
        level_count=len(template["level_ids"]),
        phase=current_run["phase"],
        run_status=current_run["run_status"],
        rule_template_id=template_id,
        rule_hits_run=current_run["rule_hits_run"],
        error_type_hint=current_run["error_type_hint"],
        analysis_prompt=current_run["analysis_prompt"],
        manual_note=current_run["manual_note"],
        lot_selection=lot_selection,
    )
    db_add_zscore_level_results(run_id, current_run["level_results"])
    latest_run = _merge_persisted_zscore_run(
        current_run,
        db_get_zscore_run_with_levels(run_id),
        batch,
        template_id,
    )
    if current_phase == PHASE_TARGET_BUILDING:
        combined_runs = [deepcopy(run) for run in history_runs]
        combined_runs.append(latest_run)
        _apply_zscore_building_outlier_snapshots(combined_runs, template["level_ids"])
        _persist_zscore_building_outlier_snapshots(batch_id, combined_runs)
        latest_run = combined_runs[-1]

    latest_run["target_profile_id"] = version["id"] if version else None
    latest_run["target_profiles"] = deepcopy(updated_profiles)
    latest_run["is_locked_for_maintenance"] = bool(
        determine_zscore_phase(updated_profiles, template["level_ids"]) == PHASE_FORMAL_QC
        and str(latest_run.get("phase")) == PHASE_TARGET_BUILDING
    )
    return latest_run


def create_zscore_run(*args, **kwargs):
    from database import atomic_write
    from services.lot_lifecycle_service import append_evaluation
    with atomic_write():
        result = _create_zscore_run_impl(*args, **kwargs)
        append_evaluation("zscore", result["id"], result, "recorded")
        batch_id=int(result['batch_id'])
        runs=get_zscore_runs(batch_id,result['rule_template_id'])
        if any(pd.Timestamp(run['test_time'])>pd.Timestamp(result['test_time']) for run in runs):
            rebuilt=_rebuild_zscore_batch_state_impl(batch_id)
            return next(run for run in rebuilt['runs'] if run['id']==result['id'])
        return result


def add_zscore_level_results(run_id: int, level_results: list[dict[str, Any]]) -> None:
    db_add_zscore_level_results(run_id, level_results)


def _apply_zscore_building_outlier_snapshots(
    rebuilt_runs: list[dict[str, Any]],
    level_ids: list[str],
) -> None:
    for level_id in level_ids:
        building_level_results: list[dict[str, Any]] = []
        for run in rebuilt_runs:
            if _normalize_run_phase(run.get("phase")) != PHASE_TARGET_BUILDING:
                continue
            level_result = _get_level_result(run, level_id)
            if level_result is None or not _is_level_result_building_included(level_result):
                continue
            if _float_or_none(level_result.get("raw_value")) is None:
                continue
            building_level_results.append(level_result)

        grubbs_result = calculate_grubbs_test(
            [float(level_result["raw_value"]) for level_result in building_level_results],
            alpha=DEFAULT_GRUBBS_ALPHA,
        )
        suspect_level_result_id = None
        if grubbs_result.get("is_suspect"):
            suspect_index = int(grubbs_result.get("suspected_index") or 0)
            suspect_level_result_id = int(building_level_results[suspect_index]["id"])

        for run in rebuilt_runs:
            level_result = _get_level_result(run, level_id)
            if level_result is None:
                continue
            if _normalize_run_phase(run.get("phase")) != PHASE_TARGET_BUILDING:
                level_result.update(
                    _normalize_level_outlier_fields(
                        {
                            **level_result,
                            "is_outlier_suspect": 0,
                            "outlier_method": "",
                            "grubbs_statistic": None,
                            "grubbs_threshold": None,
                        }
                    )
                )
                continue

            is_suspect = bool(
                suspect_level_result_id is not None
                and int(level_result.get("id") or 0) == suspect_level_result_id
            )
            level_result.update(
                _normalize_level_outlier_fields(
                    {
                        **level_result,
                        "is_outlier_suspect": int(is_suspect),
                        "outlier_method": (
                            GRUBBS_METHOD_NAME if bool(grubbs_result.get("evaluation_ready")) else ""
                        ),
                        "grubbs_statistic": grubbs_result.get("statistic") if is_suspect else None,
                        "grubbs_threshold": (
                            grubbs_result.get("threshold")
                            if bool(grubbs_result.get("evaluation_ready"))
                            else None
                        ),
                    }
                )
            )


def _rebuild_zscore_batch_state_impl(batch_id: int) -> dict[str, Any]:
    batch_context = resolve_zscore_batch_context(batch_id)
    batch = batch_context["batch"]
    template_id = str(batch_context["template_id"])
    template = deepcopy(batch_context["template"])
    level_ids = list(template["level_ids"])
    target_n = int(batch_context["required_n"])

    raw_runs = sorted(
        deepcopy(db_get_zscore_runs_with_levels_for_batch(batch_id)),
        key=lambda run: (
            pd.Timestamp(run["test_time"]),
            int(run["id"]),
        ),
    )
    target_profiles = _build_rebuild_target_profiles(batch_id, template_id, level_ids, target_n)
    rebuilt_runs: list[dict[str, Any]] = []

    from database import get_connection
    from services.lot_lifecycle_service import result_context_map,target_profile,overlay_zscore_profiles,append_evaluation
    from services.retest_history_service import exclusions_for_results
    with get_connection() as c:
        contexts=result_context_map(c,"zscore",batch_id)
        excluded_origins = exclusions_for_results(c, "zscore", batch_id)
    for raw_run in raw_runs:
        profile_id=contexts.get(raw_run["id"],{}).get("target_profile_id")
        version=target_profile("zscore",batch_id,profile_id=profile_id) if profile_id else None
        if version:
            target_profiles=overlay_zscore_profiles(target_profiles,version)
        normalized_level_results = _normalize_input_level_results(
            [
                {
                    "id": raw_level.get("id"),
                    "level_id": raw_level.get("level_id"),
                    "raw_value": raw_level.get("raw_value"),
                    "log_value": raw_level.get("log_value"),
                    "is_building_included": raw_level.get("is_building_included", 1),
                    "is_outlier_suspect": raw_level.get("is_outlier_suspect", 0),
                    "outlier_status": raw_level.get("outlier_status"),
                    "outlier_method": raw_level.get("outlier_method"),
                    "grubbs_statistic": raw_level.get("grubbs_statistic"),
                    "grubbs_threshold": raw_level.get("grubbs_threshold"),
                    "manual_status": raw_level.get("manual_status"),
                    "handled_at": raw_level.get("handled_at"),
                }
                for raw_level in raw_run.get("level_results", [])
            ],
            template,
        )
        for level_result in normalized_level_results:
            if level_result.get("raw_value") is None:
                raise ValueError(f"检测记录 {raw_run['id']} 的 {level_result['level_id']} 缺少结果，请补填。")

        current_phase = determine_zscore_phase(target_profiles, level_ids)
        updated_profiles = deepcopy(target_profiles)
        if current_phase == PHASE_TARGET_BUILDING:
            for level_result in normalized_level_results:
                if not _is_level_result_building_included(level_result):
                    continue
                level_id = str(level_result["level_id"])
                level_required_n = int(updated_profiles[level_id].get("required_n") or target_n)
                updated_profiles[level_id] = _advance_building_profile(
                    updated_profiles[level_id],
                    float(level_result["raw_value"]),
                    level_required_n,
                )

        rule_history = [run for run in rebuilt_runs
                        if run["id"] not in excluded_origins.get(raw_run["id"], ())
                        and (run.get("target_profile_id") == profile_id or
                             (version and version["version_no"] == 1 and version["source"] == "building"
                              and run.get("target_profile_id") is None and run["phase"] == PHASE_FORMAL_QC))]
        current_run = evaluate_zscore_run_with_phase(
            normalized_level_results,
            rule_history,
            template_id,
            required_n=target_n,
            target_profiles=updated_profiles,
            phase_override=current_phase,
        )
        current_run["target_profile_id"] = profile_id
        current_run["run_id"] = int(raw_run["id"])
        current_run["id"] = int(raw_run["id"])
        current_run["test_sequence"] = (
            int(raw_run["test_sequence"]) if raw_run.get("test_sequence") is not None else int(raw_run["id"])
        )
        current_run["batch_id"] = int(raw_run["batch_id"])
        current_run["project_id"] = int(raw_run.get("project_id") or batch["project_id"])
        current_run["test_time"] = pd.Timestamp(raw_run["test_time"])
        current_run["operator"] = str(raw_run.get("operator", "") or "").strip()
        current_run["rule_template_id"] = template_id
        current_run["template_id"] = template_id
        current_run["template_label"] = template["label"]
        current_run["manual_note"] = str(raw_run.get("manual_note", "") or "")
        current_run["created_at"] = raw_run.get("created_at")

        raw_level_map = {
            str(raw_level.get("level_id")): raw_level
            for raw_level in raw_run.get("level_results", [])
        }
        is_realtime_accepted_run = current_phase == PHASE_FORMAL_QC and current_run["run_status"] == "accept"
        for level_result in current_run["level_results"]:
            raw_level = raw_level_map.get(str(level_result["level_id"]), {})
            if raw_level.get("id") is not None:
                level_result["id"] = int(raw_level["id"])
            level_result["run_id"] = int(raw_run["id"])
            level_result["is_in_control_for_realtime_stats"] = bool(
                is_realtime_accepted_run and level_result.get("status") == "accept"
            )
            level_result["is_building_included"] = int(raw_level.get("is_building_included", 1) or 0)
            level_result["manual_status"] = normalize_outlier_manual_status(
                raw_level.get("manual_status"),
                fallback=OUTLIER_MANUAL_STATUS_NORMAL,
            )
            level_result["handled_at"] = raw_level.get("handled_at")
            level_result["is_outlier_suspect"] = int(raw_level.get("is_outlier_suspect", 0) or 0)
            level_result["outlier_status"] = raw_level.get("outlier_status")
            level_result["outlier_method"] = raw_level.get("outlier_method")
            level_result["grubbs_statistic"] = raw_level.get("grubbs_statistic")
            level_result["grubbs_threshold"] = raw_level.get("grubbs_threshold")
            level_result.update(_normalize_level_outlier_fields(level_result))

        target_profiles = updated_profiles
        rebuilt_runs.append(current_run)

    _apply_zscore_building_outlier_snapshots(rebuilt_runs, level_ids)

    realtime_profiles = calculate_formal_realtime_stats(rebuilt_runs, level_ids)
    for level_id in level_ids:
        target_profiles[level_id]["realtime_mean"] = realtime_profiles[level_id]["realtime_mean"]
        target_profiles[level_id]["realtime_sd"] = realtime_profiles[level_id]["realtime_sd"]
        target_profiles[level_id]["realtime_cv"] = realtime_profiles[level_id]["realtime_cv"]

    db_delete_zscore_targets_by_batch(batch_id)
    for level_id in level_ids:
        _persist_target_profile(
            batch_id,
            level_id,
            target_profiles[level_id],
            int(target_profiles[level_id].get("required_n") or target_n),
        )
    db_update_zscore_batch_effective_building_count(
        batch_id,
        get_effective_building_run_count(target_profiles, level_ids),
    )

    for run in rebuilt_runs:
        db_update_zscore_run(
            int(run["id"]),
            test_sequence=int(run["test_sequence"]) if run.get("test_sequence") is not None else None,
            level_count=len(level_ids),
            phase=run["phase"],
            run_status=run["run_status"],
            rule_template_id=template_id,
            rule_hits_run=run["rule_hits_run"],
            error_type_hint=run["error_type_hint"],
            analysis_prompt=run["analysis_prompt"],
        )
        db_update_zscore_level_results(
            int(run["id"]),
            [
                {
                    "level_id": level_result["level_id"],
                    "raw_value": level_result.get("raw_value"),
                    "log_value": level_result.get("log_value"),
                    "zscore": level_result.get("zscore"),
                    "status": level_result.get("status"),
                    "rule_hits_local": level_result.get("rule_hits_local", []),
                    "is_in_control_for_realtime_stats": level_result.get("is_in_control_for_realtime_stats", False),
                    "is_building_included": level_result.get("is_building_included", 1),
                    "is_outlier_suspect": level_result.get("is_outlier_suspect", 0),
                    "outlier_status": level_result.get("outlier_status"),
                    "outlier_method": level_result.get("outlier_method"),
                    "grubbs_statistic": level_result.get("grubbs_statistic"),
                    "grubbs_threshold": level_result.get("grubbs_threshold"),
                    "manual_status": level_result.get("manual_status"),
                    "handled_at": level_result.get("handled_at"),
                }
                for level_result in run["level_results"]
            ],
        )

    for run in rebuilt_runs:
        append_evaluation("zscore",run["id"],run,"maintenance_review")
    persisted_runs = get_zscore_runs(batch_id, template_id)
    persisted_targets = get_zscore_level_targets(batch_id, template_id, required_n=target_n)
    return {
        "batch_id": batch_id,
        "template_id": template_id,
        "runs": persisted_runs,
        "target_profiles": persisted_targets,
        "overall_phase": determine_zscore_phase(persisted_targets, level_ids),
        "latest_run": deepcopy(persisted_runs[-1]) if persisted_runs else None,
    }


def rebuild_zscore_batch_state(batch_id: int) -> dict[str, Any]:
    from database import atomic_write
    with atomic_write(), profile_timer("rebuild_zscore_batch_state", batch_id=batch_id):
        return _rebuild_zscore_batch_state_impl(batch_id)


def _update_saved_zscore_run_impl(
    run_id: int,
    test_time: Any,
    operator: str,
    level_results: list[dict[str, Any]],
    manual_note: str | None = None,
) -> dict[str, Any]:
    from services.time_service import validate_detection_time
    test_time = validate_detection_time(test_time)
    existing_run = _get_zscore_run_for_maintenance(run_id)
    from database import get_connection
    from services.lot_lifecycle_service import require_writable
    with get_connection() as connection:
        require_writable(connection,"zscore",existing_run["batch_id"])
    batch_id = int(existing_run["batch_id"])
    if bool(existing_run.get("is_locked_for_maintenance")):
        raise ValueError("建靶期数据在正式期启用后已锁定，不允许编辑。")
    batch_context = resolve_zscore_batch_context(batch_id)
    template = deepcopy(batch_context["template"])

    cleaned_operator = str(operator or "").strip()
    if not cleaned_operator:
        raise ValueError("检测人不能为空")

    normalized_level_results = _normalize_input_level_results(level_results, template)
    for level_result in normalized_level_results:
        if level_result.get("raw_value") is None:
            raise ValueError(f"{level_result['level_id']} 输入值不能为空")

    db_update_zscore_run(
        run_id,
        test_time=test_time,
        operator=cleaned_operator,
        manual_note=manual_note,
    )
    db_update_zscore_level_results(
        run_id,
        [
            {
                "level_id": level_result["level_id"],
                "raw_value": level_result.get("raw_value"),
                "log_value": level_result.get("log_value"),
            }
            for level_result in normalized_level_results
        ],
    )
    return rebuild_zscore_batch_state(batch_id)


def update_saved_zscore_run_manual_note(run_id: int, manual_note: str) -> dict[str, Any]:
    existing_run = _get_zscore_run_for_maintenance(run_id)
    from database import get_connection
    from services.lot_lifecycle_service import require_writable
    with get_connection() as connection:
        require_writable(connection,"zscore",existing_run["batch_id"])
    if bool(existing_run.get("is_locked_for_maintenance")):
        raise ValueError("建靶期数据在正式期启用后已锁定，不允许编辑。")
    batch_id = int(existing_run["batch_id"])
    template_id = str(existing_run["rule_template_id"])
    db_update_zscore_run(run_id, manual_note=str(manual_note or ""))
    refreshed_runs = get_zscore_runs(batch_id, template_id)
    updated_run = next(
        (run for run in refreshed_runs if int(run.get("run_id") or 0) == int(run_id)),
        None,
    )
    return {
        "batch_id": batch_id,
        "template_id": template_id,
        "runs": refreshed_runs,
        "updated_run": deepcopy(updated_run) if updated_run is not None else None,
    }


def delete_saved_zscore_run(run_id: int) -> dict[str, Any]:
    existing_run = _get_zscore_run_for_maintenance(run_id)
    from database import get_connection
    from services.lot_lifecycle_service import require_writable
    with get_connection() as connection:
        require_writable(connection,"zscore",existing_run["batch_id"])
    batch_id = int(existing_run["batch_id"])
    if bool(existing_run.get("is_locked_for_maintenance")):
        raise ValueError("建靶期数据在正式期启用后已锁定，不允许删除。")
    raise ValueError("请保留原始记录。建靶记录需要退出统计时，选择“禁用”并填写原因。")


def _get_zscore_run_for_maintenance(run_id: int) -> dict[str, Any]:
    raw_run = db_get_zscore_run_with_levels(run_id)
    batch_id = int(raw_run["batch_id"])
    batch_context = resolve_zscore_batch_context(batch_id)
    template_id = str(batch_context["template_id"])
    saved_runs = get_zscore_runs(batch_id, template_id)
    for saved_run in saved_runs:
        if int(saved_run["run_id"]) == int(run_id):
            return saved_run
    raise ValueError(f"未找到 Z-score 检测记录 {run_id}")


def _get_zscore_level_result_for_outlier_action(level_result_id: int) -> tuple[dict[str, Any], dict[str, Any], int]:
    raw_level_result = db_get_zscore_level_result(level_result_id)
    batch_id = int(raw_level_result["batch_id"])
    template_id = str(raw_level_result["rule_template_id"])
    saved_runs = get_zscore_runs(batch_id, template_id)
    if any(_normalize_run_phase(run.get("phase")) == PHASE_FORMAL_QC for run in saved_runs):
        raise ValueError("正式期启用后不再允许调整 Z-score 建靶期离群值状态。")

    target_run = next(
        (run for run in saved_runs if int(run.get("run_id") or 0) == int(raw_level_result["run_id"])),
        None,
    )
    if target_run is None or _normalize_run_phase(target_run.get("phase")) != PHASE_TARGET_BUILDING:
        raise ValueError("请在建靶期检测记录中处理离群值。")

    target_level_result = _get_level_result(target_run, str(raw_level_result["level_id"]))
    if target_level_result is None:
        raise ValueError(f"未找到多水平检测明细 {level_result_id}，请返回记录列表重新选择。")
    return target_run, target_level_result, batch_id


def _get_zscore_building_run_for_outlier_action(run_id: int) -> tuple[dict[str, Any], int]:
    target_run = _get_zscore_run_for_maintenance(run_id)
    from database import get_connection
    from services.lot_lifecycle_service import require_writable
    with get_connection() as c:require_writable(c,"zscore",target_run["batch_id"])
    batch_id = int(target_run["batch_id"])
    template_id = str(target_run["rule_template_id"])
    saved_runs = get_zscore_runs(batch_id, template_id)
    if any(_normalize_run_phase(run.get("phase")) == PHASE_FORMAL_QC for run in saved_runs):
        raise ValueError("正式期启用后不再允许调整 Z-score 建靶期离群值状态。")
    if _normalize_run_phase(target_run.get("phase")) != PHASE_TARGET_BUILDING:
        raise ValueError("仅建靶期检测记录支持离群值处理。")
    if not target_run.get("level_results"):
        raise ValueError(f"未找到 Z-score 检测记录 {run_id} 的各水平明细")
    return target_run, batch_id


def _apply_zscore_building_run_state(
    run_id: int,
    *,
    is_building_included: int,
    manual_status: str,
) -> dict[str, Any]:
    target_run, batch_id = _get_zscore_building_run_for_outlier_action(run_id)
    handled_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updated_level_count = 0
    for level_result in target_run.get("level_results", []):
        level_result_id = level_result.get("id")
        if level_result_id is None:
            continue
        db_set_zscore_level_result_building_state(
            int(level_result_id),
            is_building_included=is_building_included,
            manual_status=manual_status,
            handled_at=handled_at,
        )
        updated_level_count += 1
    if updated_level_count == 0:
        raise ValueError(f"未找到 Z-score 检测记录 {run_id} 的各水平明细")
    return rebuild_zscore_batch_state(batch_id)


def disable_zscore_building_run(run_id: int) -> dict[str, Any]:
    return _apply_zscore_building_run_state(
        run_id,
        is_building_included=0,
        manual_status=OUTLIER_MANUAL_STATUS_DISABLED,
    )


def restore_zscore_building_run(run_id: int) -> dict[str, Any]:
    return _apply_zscore_building_run_state(
        run_id,
        is_building_included=1,
        manual_status=OUTLIER_MANUAL_STATUS_RESTORED,
    )


def keep_zscore_building_run(run_id: int) -> dict[str, Any]:
    return _apply_zscore_building_run_state(
        run_id,
        is_building_included=1,
        manual_status=OUTLIER_MANUAL_STATUS_KEEP,
    )


def disable_zscore_level_result(level_result_id: int) -> dict[str, Any]:
    target_run, _, _ = _get_zscore_level_result_for_outlier_action(level_result_id)
    return disable_zscore_building_run(int(target_run["run_id"]))


def restore_zscore_level_result(level_result_id: int) -> dict[str, Any]:
    target_run, _, _ = _get_zscore_level_result_for_outlier_action(level_result_id)
    return restore_zscore_building_run(int(target_run["run_id"]))


def keep_zscore_level_result(level_result_id: int) -> dict[str, Any]:
    target_run, _, _ = _get_zscore_level_result_for_outlier_action(level_result_id)
    return keep_zscore_building_run(int(target_run["run_id"]))


def evaluate_zscore_run_with_phase(
    level_results: list[dict[str, Any]],
    history_runs: list[dict[str, Any]],
    template_id: str,
    required_n: int | None = None,
    target_profiles: dict[str, dict[str, Any]] | None = None,
    phase_override: str | None = None,
) -> dict[str, Any]:
    templates = build_zscore_rule_templates()
    template = templates[template_id]
    profiles = deepcopy(target_profiles) if target_profiles is not None else build_level_target_profiles(
        history_runs=history_runs,
        template_id=template_id,
        required_n=required_n,
    )
    current_phase = _normalize_run_phase(phase_override) if phase_override is not None else determine_zscore_phase(
        profiles,
        template["level_ids"],
    )
    formal_rules_enabled = (
        current_phase == PHASE_FORMAL_QC
        and should_enable_formal_rules(profiles, template["level_ids"])
    )
    formal_history_runs = [
        deepcopy(run) for run in history_runs if _normalize_run_phase(run.get("phase")) == PHASE_FORMAL_QC
    ]

    current_run = evaluate_zscore_run(
        level_results=level_results,
        history_runs=formal_history_runs if formal_rules_enabled else [],
        template_id=template_id,
        target_profiles=profiles,
        phase_override=current_phase,
    )
    current_run["phase"] = current_phase
    current_run["phase_label"] = get_phase_label(current_phase)
    current_run["formal_rules_enabled"] = formal_rules_enabled
    current_run["target_profiles"] = deepcopy(profiles)

    if current_run["run_status"] == "pending":
        return current_run

    if not formal_rules_enabled:
        current_run["run_status"] = PHASE_TARGET_BUILDING
        current_run["rule_hits_run"] = []
        current_run["error_type_hint"] = "not_applicable"
        current_run["analysis_prompt"] = "本次结果计入建靶统计。"
        for level_result in current_run["level_results"]:
            level_result["rule_hits_local"] = []
            level_result["status"] = PHASE_TARGET_BUILDING
        return current_run

    current_run["analysis_prompt"] = build_zscore_analysis_prompt(
        current_run["run_status"],
        current_run["rule_hits_run"],
        current_run["error_type_hint"],
        phase=current_phase,
    )
    return current_run


def evaluate_zscore_run(
    level_results: list[dict[str, Any]],
    history_runs: list[dict[str, Any]],
    template_id: str,
    target_profiles: dict[str, dict[str, Any]] | None = None,
    phase_override: str | None = None,
) -> dict[str, Any]:
    templates = build_zscore_rule_templates()
    template = templates[template_id]
    current_phase = phase_override or (
        determine_zscore_phase(target_profiles or {}, template["level_ids"]) if target_profiles else PHASE_FORMAL_QC
    )
    current_run = _build_run_shell(level_results, template, history_runs, target_profiles, current_phase)
    if current_run["run_status"] == "pending":
        return current_run
    _apply_zscore_rules(current_run, history_runs, template)
    return current_run


def _apply_zscore_rules(current_run, history_runs, template):
    """Use the same rules for initial evaluation and review with the recorded Z values."""
    rule_hits: list[dict[str, Any]] = []
    for rule_id in template["rule_ids"]:
        rule_hits.extend(RULE_FUNCTIONS[rule_id](current_run["level_results"], history_runs))

    current_run["rule_hits_run"] = _sort_rule_hits(rule_hits)
    current_run["run_status"] = _derive_run_status(current_run["rule_hits_run"])
    current_run["error_type_hint"] = classify_zscore_error_type(current_run["rule_hits_run"])
    current_run["analysis_prompt"] = build_zscore_analysis_prompt(
        current_run["run_status"],
        current_run["rule_hits_run"],
        current_run["error_type_hint"],
        phase=current_run["phase"],
    )

    for level_result in current_run["level_results"]:
        local_hits = [hit for hit in current_run["rule_hits_run"] if level_result["level_id"] in hit["levels"]]
        level_result["rule_hits_local"] = [hit["rule_id"] for hit in local_hits]
        level_result["status"] = _derive_run_status(local_hits)


def _review_zscore_history(connection, batch_id, runs, excluded_origins_by_result, affected_result_ids):
    """Evaluate only requested formal runs using their own recorded Z values and protocol."""
    if not affected_result_ids:
        return {}
    profile_ids = {row["zscore_run_id"]: row["target_profile_id"] for row in connection.execute(
        """SELECT x.zscore_run_id, x.target_profile_id FROM qc_result_contexts x
           JOIN zscore_runs r ON r.id=x.zscore_run_id WHERE r.batch_id=?""", (batch_id,))}
    initial_building_profile = connection.execute(
        """SELECT id FROM qc_target_profiles WHERE batch_id=? AND qc_method='zscore'
           AND source='building' AND version_no=1""", (batch_id,)).fetchone()
    templates = build_zscore_rule_templates()
    history_by_profile = {}
    reviewed = {}
    for run in sorted(runs, key=lambda entry: (pd.Timestamp(entry["test_time"]), entry["id"])):
        if run["phase"] != PHASE_FORMAL_QC:
            continue
        run_id = run["id"]
        template_id = run["rule_template_id"]
        profile_id = profile_ids.get(run_id)
        history = history_by_profile.setdefault((template_id, profile_id), [])
        template = templates.get(template_id)
        levels = run["level_results"]
        # A legacy or incomplete protocol can still be read with its recorded verdict.
        # Without the Z values used at detection, the evidence cannot support a new one.
        if (run_id in affected_result_ids and template
                and [level["level_id"] for level in levels] == template["level_ids"]
                and all(level.get("zscore") is not None and math.isfinite(level["zscore"]) for level in levels)):
            excluded = set(excluded_origins_by_result.get(run_id, ()))
            # 12_x is the longest protocol. Each level can have gaps in legacy data.
            # Collect enough usable predecessors per level without scanning a whole batch per point.
            counts = dict.fromkeys(template["level_ids"], 0)
            previous = []
            for entry in reversed(history):
                if entry["id"] in excluded:
                    continue
                previous.append(entry)
                for level in entry["level_results"]:
                    if level["level_id"] in counts and level.get("zscore") is not None:
                        counts[level["level_id"]] += 1
                if min(counts.values()) >= 11:
                    break
            effective = deepcopy(run)
            _apply_zscore_rules(effective, previous[::-1], template)
            for level in effective["level_results"]:
                level["level_status"] = level["status"]
                level["run_status"] = effective["run_status"]
                level["is_in_control_for_realtime_stats"] = effective["run_status"] == level["status"] == "accept"
            reviewed[run_id] = effective
        history.append(run)
        if profile_id is None and initial_building_profile:
            history_by_profile.setdefault((template_id, initial_building_profile["id"]), []).append(run)
    return reviewed


def _zscore_rule_signature(run):
    return (run["run_status"], [(hit["rule_id"], hit.get("levels", [])) if isinstance(hit, dict) else (hit, [])
                                for hit in run["rule_hits_run"]],
            [(level["status"], level["rule_hits_local"], level["is_in_control_for_realtime_stats"])
             for level in run["level_results"]])


def review_retest_rules(batch_id, excluded_origins_by_result, *, persist=False, affected_result_ids):
    """Preview or atomically publish current reviews while retaining previous evaluations."""
    from database import atomic_write, read_snapshot
    from services.ct_alert_service import ct_alert_from_source, annotate_zscore_runs
    from services.lot_lifecycle_service import append_evaluation

    with (atomic_write() if persist else read_snapshot()) as connection:
        runs = db_get_zscore_runs_with_levels_for_batch(batch_id)
        reviewed = _review_zscore_history(connection, batch_id, runs, excluded_origins_by_result, affected_result_ids)
        if not reviewed:
            return {}
        # Retain per-level parameters, Ct policy and all other original snapshot fields.
        evidence = {row["zscore_run_id"]: row for row in connection.execute(
            """SELECT x.zscore_run_id, x.config_snapshot_json, e.evaluation_json
               FROM qc_result_contexts x JOIN zscore_runs r ON r.id=x.zscore_run_id
               LEFT JOIN qc_result_evaluations e ON e.id=(
                   SELECT MAX(id) FROM qc_result_evaluations WHERE context_id=x.id)
               WHERE r.batch_id=?""", (batch_id,)) if row["zscore_run_id"] in reviewed}
        changed = False
        run_fields = ("run_status", "rule_hits_run", "error_type_hint", "analysis_prompt")
        level_fields = ("status", "level_status", "run_status", "rule_hits_local", "is_in_control_for_realtime_stats")
        output = {}
        for run in runs:
            run_id = run["id"]
            effective = reviewed.get(run_id)
            row = evidence.get(run_id)
            if effective is None or row is None:
                continue
            payload = json.loads(row["evaluation_json"]) if row["evaluation_json"] else deepcopy(run)
            saved = payload.get("run", payload)
            previous_levels = {level["level_id"]: level for level in saved.get("level_results", [])}
            changes = {key: effective[key] for key in run_fields}
            saved.update(changes)
            saved["level_results"] = [
                {**level, **previous_levels.get(level["level_id"], {}), **{key: level[key] for key in level_fields}}
                for level in effective["level_results"]]
            policy = ct_alert_from_source(row["config_snapshot_json"])
            if policy:
                saved.update(annotate_zscore_runs([saved], policy)[0])
            output[run_id] = saved
            if not persist or _zscore_rule_signature(effective) == _zscore_rule_signature(run):
                continue
            if not row["evaluation_json"]:
                append_evaluation("zscore", run_id, run, "recorded")
            db_update_zscore_run(run_id, **changes)
            db_update_zscore_level_results(run_id, [
                {key: level[key] for key in ("level_id", "status", "rule_hits_local", "is_in_control_for_realtime_stats")}
                for level in effective["level_results"]])
            append_evaluation("zscore", run_id, payload, "retest_review")
            changed = True
        if changed:
            for level_id, stats in calculate_formal_realtime_stats(
                    [reviewed.get(run["id"], run) for run in runs]).items():
                upsert_zscore_level_target(batch_id, level_id, realtime_mean=stats["realtime_mean"],
                                          realtime_sd=stats["realtime_sd"])
        return output


def classify_zscore_error_type(rule_hits: list[dict[str, Any]]) -> str:
    reject_hits = [hit for hit in rule_hits if hit["severity"] == "reject"]
    if not reject_hits:
        return "unknown"

    biases = {RULE_DEFINITIONS[hit["rule_id"]].error_bias for hit in reject_hits}
    biases.discard("warning")
    if not biases:
        return "unknown"
    if len(biases) == 1:
        return next(iter(biases))
    return "mixed"


def build_zscore_analysis_prompt(
    status: str,
    rule_hits: list[dict[str, Any]],
    error_type_hint: str,
    phase: str = PHASE_FORMAL_QC,
) -> str:
    if status == "pending":
        return "请完整录入当前批次要求的所有水平结果后再进行分析。"
    if phase != PHASE_FORMAL_QC:
        return "本次结果计入建靶统计，可查看各水平趋势。"
    if status == "accept":
        return "本次检测未触发已启用的 Z-score 规则，可继续观察后续检测趋势。"
    if status == "warning":
        first_rule = rule_hits[0]["rule_id"] if rule_hits else "1_2s"
        return f"本次检测出现 {first_rule} 警告信号，建议结合后续检测记录持续观察。"
    if error_type_hint == "random":
        return "本次检测触发拒绝规则，偏向随机误差，请优先检查瞬时波动、加样与操作因素。"
    if error_type_hint == "systematic":
        return "本次检测触发拒绝规则，偏向系统误差，请优先检查校准、靶值与系统漂移。"
    if error_type_hint == "mixed":
        return "本次检测同时出现随机误差与系统误差信号，建议综合检查系统与操作因素。"
    return "本次检测触发拒绝规则，请结合规则命中情况进一步复核。"


def rule_1_2s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    del history_runs
    hits = []
    for level_result in level_results:
        zscore = level_result.get("zscore")
        if zscore is None:
            continue
        if 2 <= abs(zscore) < 3:
            hits.append(
                _make_rule_hit(
                    "1_2s",
                    [level_result["level_id"]],
                    f"{level_result['level_id']} | z={zscore:.2f}",
                )
            )
    return hits


def rule_1_3s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    del history_runs
    hits = []
    for level_result in level_results:
        zscore = level_result.get("zscore")
        if zscore is None:
            continue
        if abs(zscore) >= 3:
            hits.append(
                _make_rule_hit(
                    "1_3s",
                    [level_result["level_id"]],
                    f"{level_result['level_id']} | z={zscore:.2f}",
                )
            )
    return hits


def rule_2_2s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hits = []
    for level_result in level_results:
        zscore = level_result.get("zscore")
        previous = _get_previous_level_zscore(history_runs, level_result["level_id"])
        if zscore is None or previous is None:
            continue
        if abs(zscore) >= 2 and abs(previous) >= 2 and _same_side([zscore, previous]):
            hits.append(
                _make_rule_hit(
                    "2_2s",
                    [level_result["level_id"]],
                    f"{level_result['level_id']} 连续 2 次同侧超 2SD",
                )
            )
    return hits


def rule_2of3_2s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    del history_runs
    zscores = _current_zscore_map(level_results)
    positive_levels = [level_id for level_id, value in zscores.items() if value is not None and value >= 2]
    negative_levels = [level_id for level_id, value in zscores.items() if value is not None and value <= -2]
    if len(positive_levels) >= 2:
        return [_make_rule_hit("2of3_2s", positive_levels, "本次检测中 2/3 水平同侧超 2SD")]
    if len(negative_levels) >= 2:
        return [_make_rule_hit("2of3_2s", negative_levels, "本次检测中 2/3 水平同侧超 2SD")]
    return []


def rule_R_4s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    del history_runs
    usable = [level_result for level_result in level_results if level_result.get("zscore") is not None]
    if len(usable) < 2:
        return []

    max_result = max(usable, key=lambda item: item["zscore"])
    min_result = min(usable, key=lambda item: item["zscore"])
    if max_result["zscore"] <= 0 or min_result["zscore"] >= 0:
        return []
    if (max_result["zscore"] - min_result["zscore"]) < 4:
        return []
    return [
        _make_rule_hit(
            "R_4s",
            [min_result["level_id"], max_result["level_id"]],
            f"{min_result['level_id']} / {max_result['level_id']} 本次检测内差值超 4SD",
        )
    ]


def rule_4_1s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _run_length_rule(level_results, history_runs, lookback=4, threshold=1, rule_id="4_1s")


def rule_3_1s(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    del history_runs
    zscores = [level_result.get("zscore") for level_result in level_results]
    if len(zscores) < 3 or any(zscore is None for zscore in zscores):
        return []
    if all(zscore >= 1 for zscore in zscores) or all(zscore <= -1 for zscore in zscores):
        return [_make_rule_hit("3_1s", [level_result["level_id"] for level_result in level_results], "本次检测内 3 个水平同侧超 1SD")]
    return []


def rule_10x(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _x_rule(level_results, history_runs, lookback=10, rule_id="10_x")


def rule_12x(level_results: list[dict[str, Any]], history_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _x_rule(level_results, history_runs, lookback=12, rule_id="12_x")


RULE_FUNCTIONS = {
    "1_2s": rule_1_2s,
    "1_3s": rule_1_3s,
    "2_2s": rule_2_2s,
    "2of3_2s": rule_2of3_2s,
    "R_4s": rule_R_4s,
    "4_1s": rule_4_1s,
    "3_1s": rule_3_1s,
    "10_x": rule_10x,
    "12_x": rule_12x,
}


def rule_to_dict(rule: ZScoreRuleDefinition) -> dict[str, Any]:
    return {
        "rule_id": rule.rule_id,
        "severity": rule.severity,
        "scope": rule.scope,
        "description": rule.description,
        "error_bias": rule.error_bias,
    }


def _build_run_shell(
    level_results: list[dict[str, Any]],
    template: dict[str, Any],
    history_runs: list[dict[str, Any]],
    target_profiles: dict[str, dict[str, Any]] | None = None,
    phase: str = PHASE_FORMAL_QC,
) -> dict[str, Any]:
    input_map = {str(item.get("level_id")): deepcopy(item) for item in level_results}
    normalized_results = []
    for level_id in template["level_ids"]:
        default_target = template["default_targets"][level_id]
        target_profile = deepcopy((target_profiles or {}).get(level_id, {}))
        target_mean, target_sd = _resolve_level_target_reference(target_profile, default_target, phase)
        current = {
            "level_id": level_id,
            "raw_value": None,
            "log_value": None,
            "target_mean": target_mean,
            "target_sd": target_sd,
            "target_phase": target_profile.get("phase", PHASE_FORMAL_QC if target_profiles else phase),
            "rule_hits_local": [],
            "status": "pending",
            "is_in_control_for_realtime_stats": False,
        }
        current.update(input_map.get(level_id, {}))
        current["target_mean"] = target_mean
        current["target_sd"] = target_sd
        raw_value = _float_or_none(current.get("raw_value"))
        current["raw_value"] = raw_value
        if raw_value is not None and current.get("log_value") is None and raw_value > 0:
            current["log_value"] = math.log10(raw_value)
        current["zscore"] = compute_zscore(
            current.get("raw_value"),
            current.get("target_mean"),
            current.get("target_sd"),
        )
        usable = current["raw_value"] is not None and (
            phase != PHASE_FORMAL_QC or current["zscore"] is not None
        )
        current["status"] = "accept" if usable else "pending"
        normalized_results.append(current)

    has_all_values = all(result["raw_value"] is not None for result in normalized_results)
    usable_parameters = phase != PHASE_FORMAL_QC or all(
        result["zscore"] is not None for result in normalized_results
    )
    run_status = "accept" if has_all_values and usable_parameters else "pending"
    if not has_all_values:
        analysis_prompt = "请完整录入当前批次要求的所有水平结果后再进行分析。"
    elif not usable_parameters:
        analysis_prompt = "当前水平的均值或标准差无法用于判读（标准差须大于0），本次结果待判读。请核对建靶数据或已确认参数。"
    else:
        analysis_prompt = build_zscore_analysis_prompt(run_status, [], "unknown", phase=phase)
    return {
        "run_id": len(history_runs) + 1,
        "test_time": None,
        "operator": "",
        "template_id": template["template_id"],
        "template_label": template["label"],
        "level_results": normalized_results,
        "phase": phase,
        "phase_label": get_phase_label(phase),
        "run_status": run_status,
        "rule_hits_run": [],
        "error_type_hint": "unknown",
        "analysis_prompt": analysis_prompt,
        "formal_rules_enabled": phase == PHASE_FORMAL_QC,
        "target_profiles": deepcopy(target_profiles or {}),
    }


def _current_zscore_map(level_results: list[dict[str, Any]]) -> dict[str, float | None]:
    return {level_result["level_id"]: level_result.get("zscore") for level_result in level_results}


def _get_previous_level_zscore(history_runs: list[dict[str, Any]], level_id: str) -> float | None:
    for run in reversed(history_runs):
        for level_result in run.get("level_results", []):
            if level_result.get("level_id") == level_id:
                zscore = level_result.get("zscore")
                if zscore is not None:
                    return float(zscore)
    return None


def _get_level_zscore_series(
    history_runs: list[dict[str, Any]],
    current_level_results: list[dict[str, Any]],
    level_id: str,
) -> list[float]:
    series: list[float] = []
    for run in history_runs:
        for level_result in run.get("level_results", []):
            if level_result.get("level_id") == level_id and level_result.get("zscore") is not None:
                series.append(float(level_result["zscore"]))
                break
    for level_result in current_level_results:
        if level_result.get("level_id") == level_id and level_result.get("zscore") is not None:
            series.append(float(level_result["zscore"]))
            break
    return series


def _run_length_rule(
    level_results: list[dict[str, Any]],
    history_runs: list[dict[str, Any]],
    lookback: int,
    threshold: float,
    rule_id: str,
) -> list[dict[str, Any]]:
    hits = []
    for level_result in level_results:
        series = _get_level_zscore_series(history_runs, level_results, level_result["level_id"])
        if len(series) < lookback:
            continue
        window = series[-lookback:]
        if all(value >= threshold for value in window) or all(value <= -threshold for value in window):
            hits.append(
                _make_rule_hit(
                    rule_id,
                    [level_result["level_id"]],
                    f"{level_result['level_id']} 连续 {lookback} 次同侧超 {threshold:g}SD",
                )
            )
    return hits


def _x_rule(
    level_results: list[dict[str, Any]],
    history_runs: list[dict[str, Any]],
    lookback: int,
    rule_id: str,
) -> list[dict[str, Any]]:
    hits = []
    for level_result in level_results:
        series = _get_level_zscore_series(history_runs, level_results, level_result["level_id"])
        if len(series) < lookback:
            continue
        window = series[-lookback:]
        if any(math.isclose(value, 0.0, abs_tol=1e-12) for value in window):
            continue
        if all(value > 0 for value in window) or all(value < 0 for value in window):
            hits.append(
                _make_rule_hit(
                    rule_id,
                    [level_result["level_id"]],
                    f"{level_result['level_id']} 连续 {lookback} 次位于均值同侧",
                )
            )
    return hits


def _make_rule_hit(rule_id: str, levels: list[str], detail: str) -> dict[str, Any]:
    definition = RULE_DEFINITIONS[rule_id]
    return {
        "rule_id": rule_id,
        "severity": definition.severity,
        "scope": definition.scope,
        "levels": list(levels),
        "detail": detail,
        "description": definition.description,
    }


def _same_side(values: list[float]) -> bool:
    return all(value > 0 for value in values) or all(value < 0 for value in values)


def _sort_rule_hits(rule_hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def sort_key(item: dict[str, Any]) -> tuple[int, int]:
        severity_rank = 0 if item["severity"] == "reject" else 1
        return severity_rank, RULE_PRIORITY.get(item["rule_id"], 999)

    return sorted(rule_hits, key=sort_key)


def _derive_run_status(rule_hits: list[dict[str, Any]]) -> str:
    if any(hit["severity"] == "reject" for hit in rule_hits):
        return "reject"
    if any(hit["severity"] == "warning" for hit in rule_hits):
        return "warning"
    return "accept"


def _normalize_run_phase(phase: Any) -> str:
    normalized = str(phase or PHASE_TARGET_BUILDING)
    if normalized not in {PHASE_TARGET_BUILDING, PHASE_FORMAL_QC}:
        return PHASE_TARGET_BUILDING
    return normalized


def _resolve_level_target_reference(
    target_profile: dict[str, Any],
    default_target: dict[str, Any],
    phase: str,
) -> tuple[float | None, float | None]:
    if phase == PHASE_FORMAL_QC:
        final_mean = target_profile.get("final_target_mean")
        final_sd = target_profile.get("final_target_sd")
        if final_mean is not None and final_sd is not None:
            return float(final_mean), float(final_sd)

    provisional_mean = target_profile.get("provisional_mean")
    provisional_sd = target_profile.get("provisional_sd")
    if provisional_mean is not None and provisional_sd is not None:
        return float(provisional_mean), float(provisional_sd)

    if phase == PHASE_FORMAL_QC:
        return float(default_target["target_mean"]), float(default_target["target_sd"])
    return provisional_mean, provisional_sd


def _build_target_profile(
    level_id: str,
    required_n: int,
    vendor_reference_mean: float | None = None,
    vendor_reference_sd: float | None = None,
    vendor_reference_cv: float | None = None,
    vendor_reference_source_note: str | None = None,
    provisional_mean: float | None = None,
    provisional_sd: float | None = None,
    provisional_cv: float | None = None,
    final_target_mean: float | None = None,
    final_target_sd: float | None = None,
    final_target_cv: float | None = None,
    realtime_mean: float | None = None,
    realtime_sd: float | None = None,
    realtime_cv: float | None = None,
    collected_n: int = 0,
    is_ready: bool = False,
    phase: str | None = None,
) -> dict[str, Any]:
    resolved_is_ready = bool(
        is_ready or (final_target_mean is not None and final_target_sd is not None and int(collected_n) >= int(required_n))
    )
    resolved_phase = _normalize_run_phase(phase or (PHASE_FORMAL_QC if resolved_is_ready else PHASE_TARGET_BUILDING))
    profile = {
        "level_id": level_id,
        "vendor_reference_mean": vendor_reference_mean,
        "vendor_reference_sd": vendor_reference_sd,
        "vendor_reference_cv": vendor_reference_cv if vendor_reference_cv is not None else _safe_cv(vendor_reference_mean, vendor_reference_sd),
        "vendor_reference_source_note": vendor_reference_source_note,
        "provisional_mean": provisional_mean,
        "provisional_sd": provisional_sd,
        "provisional_cv": provisional_cv if provisional_cv is not None else _safe_cv(provisional_mean, provisional_sd),
        "final_target_mean": final_target_mean,
        "final_target_sd": final_target_sd,
        "final_target_cv": final_target_cv if final_target_cv is not None else _safe_cv(final_target_mean, final_target_sd),
        "realtime_mean": realtime_mean,
        "realtime_sd": realtime_sd,
        "realtime_cv": realtime_cv if realtime_cv is not None else _safe_cv(realtime_mean, realtime_sd),
        "collected_n": int(collected_n),
        "required_n": int(required_n),
        "is_ready": resolved_is_ready,
        "phase": resolved_phase,
        "phase_label": get_phase_label(resolved_phase),
    }
    profile["target_mean_provisional"] = profile["provisional_mean"]
    profile["target_sd_provisional"] = profile["provisional_sd"]
    profile["target_cv_provisional"] = profile["provisional_cv"]
    profile["target_mean_final"] = profile["final_target_mean"]
    profile["target_sd_final"] = profile["final_target_sd"]
    profile["target_cv_final"] = profile["final_target_cv"]
    return profile


def _advance_building_profile(profile: dict[str, Any], raw_value: float, required_n: int) -> dict[str, Any]:
    next_profile = deepcopy(profile)
    next_profile["required_n"] = int(required_n)

    count = int(next_profile.get("collected_n", 0) or 0)
    mean = _float_or_none(next_profile.get("provisional_mean"))
    sd = _float_or_none(next_profile.get("provisional_sd"))
    updated_stats = _incremental_stats(count, mean, sd, raw_value)

    next_profile["collected_n"] = updated_stats["count"]
    next_profile["provisional_mean"] = updated_stats["target_mean"]
    next_profile["provisional_sd"] = updated_stats["target_sd"]
    next_profile["provisional_cv"] = updated_stats["target_cv"]
    next_profile["target_mean_provisional"] = updated_stats["target_mean"]
    next_profile["target_sd_provisional"] = updated_stats["target_sd"]
    next_profile["target_cv_provisional"] = updated_stats["target_cv"]

    if not bool(next_profile.get("is_ready")) and updated_stats["count"] >= int(required_n) and updated_stats["target_sd"] is not None:
        next_profile["final_target_mean"] = updated_stats["target_mean"]
        next_profile["final_target_sd"] = updated_stats["target_sd"]
        next_profile["final_target_cv"] = updated_stats["target_cv"]
        next_profile["target_mean_final"] = updated_stats["target_mean"]
        next_profile["target_sd_final"] = updated_stats["target_sd"]
        next_profile["target_cv_final"] = updated_stats["target_cv"]
        next_profile["is_ready"] = True

    next_profile["phase"] = PHASE_FORMAL_QC if bool(next_profile.get("is_ready")) else PHASE_TARGET_BUILDING
    next_profile["phase_label"] = get_phase_label(next_profile["phase"])
    return next_profile


def _incremental_stats(
    current_count: int,
    current_mean: float | None,
    current_sd: float | None,
    new_value: float,
) -> dict[str, Any]:
    if current_count <= 0 or current_mean is None:
        return {
            "count": 1,
            "target_mean": float(new_value),
            "target_sd": None,
            "target_cv": None,
        }

    previous_m2 = 0.0
    if current_count >= 2 and current_sd is not None:
        previous_m2 = float(current_sd) ** 2 * (current_count - 1)

    next_count = current_count + 1
    delta = float(new_value) - float(current_mean)
    next_mean = float(current_mean) + delta / next_count
    delta2 = float(new_value) - next_mean
    next_m2 = previous_m2 + delta * delta2
    next_sd = math.sqrt(next_m2 / (next_count - 1)) if next_count >= 2 else None
    return {
        "count": next_count,
        "target_mean": next_mean,
        "target_sd": float(next_sd) if next_sd is not None else None,
        "target_cv": _safe_cv(next_mean, next_sd),
    }


def _persist_target_profile(batch_id: int, level_id: str, profile: dict[str, Any], required_n: int) -> None:
    upsert_zscore_level_target(
        batch_id=batch_id,
        level_id=level_id,
        vendor_reference_mean=profile.get("vendor_reference_mean"),
        vendor_reference_sd=profile.get("vendor_reference_sd"),
        vendor_reference_cv=profile.get("vendor_reference_cv"),
        vendor_reference_source_note=profile.get("vendor_reference_source_note"),
        provisional_mean=profile.get("provisional_mean"),
        provisional_sd=profile.get("provisional_sd"),
        provisional_cv=profile.get("provisional_cv"),
        final_target_mean=profile.get("final_target_mean"),
        final_target_sd=profile.get("final_target_sd"),
        final_target_cv=profile.get("final_target_cv"),
        realtime_mean=profile.get("realtime_mean"),
        realtime_sd=profile.get("realtime_sd"),
        realtime_cv=profile.get("realtime_cv"),
        collected_n=int(profile.get("collected_n", 0) or 0),
        required_n=int(required_n),
        is_ready=int(bool(profile.get("is_ready"))),
        phase=_normalize_run_phase(profile.get("phase")),
    )


def _build_rebuild_target_profiles(
    batch_id: int,
    template_id: str,
    level_ids: list[str],
    required_n: int,
) -> dict[str, dict[str, Any]]:
    existing_profiles = get_zscore_level_targets(batch_id, template_id, required_n=required_n)
    rebuilt_profiles: dict[str, dict[str, Any]] = {}
    for level_id in level_ids:
        existing_profile = existing_profiles.get(level_id, {})
        profile_required_n = int(existing_profile.get("required_n") or required_n)
        rebuilt_profiles[level_id] = _build_target_profile(
            level_id=level_id,
            required_n=profile_required_n,
            vendor_reference_mean=existing_profile.get("vendor_reference_mean"),
            vendor_reference_sd=existing_profile.get("vendor_reference_sd"),
            vendor_reference_cv=existing_profile.get("vendor_reference_cv"),
            vendor_reference_source_note=existing_profile.get("vendor_reference_source_note"),
            collected_n=0,
            is_ready=False,
            phase=PHASE_TARGET_BUILDING,
        )
    return rebuilt_profiles


def _normalize_input_level_results(level_results: list[dict[str, Any]], template: dict[str, Any]) -> list[dict[str, Any]]:
    _validate_input_level_ids(level_results, template)
    input_map = {str(item.get("level_id")): deepcopy(item) for item in level_results}
    normalized_results: list[dict[str, Any]] = []
    for level_id in template["level_ids"]:
        current = {
            "level_id": level_id,
            "raw_value": None,
            "log_value": None,
            "is_building_included": 1,
            "is_outlier_suspect": 0,
            "outlier_status": "normal",
            "outlier_method": "",
            "grubbs_statistic": None,
            "grubbs_threshold": None,
            "manual_status": OUTLIER_MANUAL_STATUS_NORMAL,
            "handled_at": None,
        }
        current.update(input_map.get(level_id, {}))
        raw_value = _float_or_none(current.get("raw_value"))
        current["raw_value"] = raw_value
        if raw_value is not None and current.get("log_value") is None and raw_value > 0:
            current["log_value"] = math.log10(raw_value)
        normalized_results.append(_normalize_level_outlier_fields(current))
    return normalized_results


def _validate_input_level_ids(level_results: list[dict[str, Any]], template: dict[str, Any]) -> None:
    expected_level_ids = set(template["level_ids"])
    observed_level_counts: dict[str, int] = {}
    unexpected_level_ids: set[str] = set()

    for item in level_results:
        level_id = str(item.get("level_id") or "").strip()
        if not level_id:
            continue
        observed_level_counts[level_id] = observed_level_counts.get(level_id, 0) + 1
        if level_id not in expected_level_ids:
            unexpected_level_ids.add(level_id)

    if unexpected_level_ids:
        level_list = ", ".join(sorted(unexpected_level_ids))
        raise ValueError(f"当前批次固定为 {len(expected_level_ids)} 水平，不接受以下水平输入：{level_list}。")

    duplicated_level_ids = sorted(
        level_id for level_id, count in observed_level_counts.items() if count > 1 and level_id in expected_level_ids
    )
    if duplicated_level_ids:
        level_list = ", ".join(duplicated_level_ids)
        raise ValueError(f"本次检测记录存在重复的水平录入：{level_list}。")


def _mapping_get(row: Any, field_name: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(field_name, default)
    if hasattr(row, "keys") and field_name in row.keys():
        return row[field_name]
    try:
        return row[field_name]
    except (KeyError, IndexError, TypeError):
        return default


def _parse_json_list(raw_value: Any) -> list[Any]:
    if raw_value is None:
        return []
    if isinstance(raw_value, list):
        return raw_value
    text = str(raw_value).strip()
    if not text:
        return []
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return []
    return loaded if isinstance(loaded, list) else []


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric_value):
        return None
    return numeric_value


def _string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _safe_cv(mean_value: float | None, sd_value: float | None) -> float | None:
    return calculate_cv_percent(mean_value, sd_value)


def _format_test_time(value: Any) -> str:
    return pd.Timestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def update_saved_zscore_run(run_id,*args,**kwargs):
    from database import atomic_write
    from services.lot_lifecycle_service import validate_result_edit
    with atomic_write() as connection:
        validate_result_edit(connection,'zscore',run_id,kwargs.get('test_time',args[0] if args else None))
        return _update_saved_zscore_run_impl(run_id,*args,**kwargs)

from services.lot_lifecycle_service import atomic_action
_apply_zscore_building_run_state=atomic_action(_apply_zscore_building_run_state)
update_saved_zscore_run_manual_note=atomic_action(update_saved_zscore_run_manual_note)
