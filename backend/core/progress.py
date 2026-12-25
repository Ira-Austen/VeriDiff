"""Thread-safe in-memory job progress and EMA-smoothed ETA tracker for active jobs."""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

_MAX_RETAINED_JOBS = 64

_STAGE_WEIGHTS: dict[str, tuple[float, float]] = {
    "INVENTORY": (0.0, 2.0),
    "EXTRACT": (2.0, 88.0),
    "MATCH": (88.0, 96.0),
    "ENRICH": (94.0, 96.0),
    "FINALIZE": (96.0, 99.5),
}


@dataclass
class _JobProgressState:
    job_id: str
    total_units: int
    total_inputs: int
    started_monotonic: float
    completed_units: int = 0
    visual_prepared_units: int = 0
    upgraded_pages_by_tier: dict[str, int] = field(default_factory=dict)
    stage: str = "INVENTORY"
    current_phase: str = "inventory"
    current_input_name: str | None = None
    current_input_index: int = 0
    ema_sec_per_unit: float | None = None
    last_unit_monotonic: float | None = None
    finished: bool = False
    final_status: str | None = None
    finished_monotonic: float | None = None


@dataclass(frozen=True)
class JobProgressSnapshot:
    total_units: int
    completed_units: int
    progress_pct: float
    eta_seconds: int | None
    current_phase: str
    current_input_name: str | None
    phase_detail: dict[str, Any]

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "total_units": self.total_units,
            "progress_pct": self.progress_pct,
            "eta_seconds": self.eta_seconds,
            "current_phase": self.current_phase,
            "current_input_name": self.current_input_name,
            "phase_detail": self.phase_detail,
        }


class JobProgressTracker:
    """Tracks live extraction/upgrade/matching progress & smoothed ETA without SQLite write churn."""

    def __init__(self, *, max_retained: int = _MAX_RETAINED_JOBS) -> None:
        self._lock = Lock()
        self._max_retained = max(8, int(max_retained))
        self._states: OrderedDict[str, _JobProgressState] = OrderedDict()

    def _evict_if_needed(self) -> None:
        while len(self._states) > self._max_retained:
            oldest_key = next(iter(self._states))
            if not self._states[oldest_key].finished:
                finished_keys = [k for k, v in self._states.items() if v.finished]
                if not finished_keys:
                    break
                oldest_key = finished_keys[0]
            self._states.pop(oldest_key, None)

    def start_job(
        self,
        job_id: str,
        *,
        total_units: int,
        total_inputs: int,
        already_completed_units: int = 0,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            self._states[job_id] = _JobProgressState(
                job_id=job_id,
                total_units=max(1, int(total_units)),
                total_inputs=max(0, int(total_inputs)),
                started_monotonic=now,
                completed_units=max(0, int(already_completed_units)),
                stage="EXTRACT",
                current_phase="extract",
                last_unit_monotonic=now,
            )
            self._states.move_to_end(job_id)
            self._evict_if_needed()

    def set_input(
        self,
        job_id: str,
        *,
        input_index: int,
        input_name: str,
        phase: str | None = None,
    ) -> None:
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return
            st.current_input_index = input_index
            st.current_input_name = input_name
            if phase is not None:
                st.current_phase = phase

    def set_phase(self, job_id: str, phase: str, *, stage: str | None = None) -> None:
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return
            st.current_phase = phase
            if stage is not None:
                st.stage = stage

    def mark_visual_prepared(self, job_id: str, count: int = 1) -> None:
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return
            st.visual_prepared_units = min(st.total_units, st.visual_prepared_units + max(0, count))

    def mark_upgraded_pages(self, job_id: str, tier: str, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return
            st.upgraded_pages_by_tier[tier] = st.upgraded_pages_by_tier.get(tier, 0) + int(count)

    def mark_unit_committed(self, job_id: str, *, total_committed: int | None = None) -> None:
        now = time.monotonic()
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return
            prev = st.completed_units
            if total_committed is not None:
                st.completed_units = max(prev, min(st.total_units, int(total_committed)))
            else:
                st.completed_units = min(st.total_units, prev + 1)
            delta = st.completed_units - prev
            if delta > 0 and st.last_unit_monotonic is not None:
                sample = max(0.01, (now - st.last_unit_monotonic) / delta)
                if st.ema_sec_per_unit is None:
                    st.ema_sec_per_unit = sample
                else:
                    st.ema_sec_per_unit = 0.25 * sample + 0.75 * st.ema_sec_per_unit
                st.last_unit_monotonic = now

    def finish_job(self, job_id: str, status: str) -> None:
        now = time.monotonic()
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return
            st.finished = True
            st.final_status = status
            st.finished_monotonic = now
            if status == "SUCCEEDED":
                st.completed_units = st.total_units
                st.stage = "FINALIZE"
                st.current_phase = "completed"

    def snapshot(self, job_id: str) -> JobProgressSnapshot | None:
        now = time.monotonic()
        with self._lock:
            st = self._states.get(job_id)
            if st is None:
                return None
            elapsed = max(0.0, (st.finished_monotonic or now) - st.started_monotonic)
            total = max(1, st.total_units)
            committed = min(total, st.completed_units)
            vis_ahead = max(0, min(total, st.visual_prepared_units) - committed)

            if st.finished and st.final_status == "SUCCEEDED":
                pct = 100.0
                eta: int | None = 0
            elif st.finished:
                pct = round(min(99.0, 2.0 + 86.0 * (committed / total)), 1)
                eta = None
            elif st.stage == "FINALIZE":
                pct = 98.0
                eta = 1
            elif st.stage in ("MATCH", "ENRICH"):
                pct = 91.0
                eta = max(1, round(elapsed * 0.08)) if elapsed >= 2.0 else None
            else:
                # 流水线并行预渲染页折算为 0.35 权重，避免单个长扫描文档推理期间进度长时间停在 0%。
                effective_done = min(float(total), committed + 0.35 * vis_ahead)
                lo, hi = _STAGE_WEIGHTS.get(st.stage, (2.0, 88.0))
                pct = round(lo + (hi - lo) * (effective_done / total), 1)
                remaining = max(0.0, total - committed)
                if remaining <= 0:
                    eta = 2
                elif committed >= 2 and elapsed >= 1.5:
                    avg_rate = elapsed / max(1, committed)
                    blended = (
                        0.5 * st.ema_sec_per_unit + 0.5 * avg_rate
                        if st.ema_sec_per_unit is not None
                        else avg_rate
                    )
                    eta = max(1, round(remaining * blended))
                else:
                    eta = None

            return JobProgressSnapshot(
                total_units=total,
                completed_units=committed,
                progress_pct=pct,
                eta_seconds=eta,
                current_phase=st.current_phase,
                current_input_name=st.current_input_name,
                phase_detail={
                    "visual_prepared_units": st.visual_prepared_units,
                    "upgraded_pages_by_tier": dict(st.upgraded_pages_by_tier),
                    "current_input_index": st.current_input_index,
                    "total_inputs": st.total_inputs,
                    "elapsed_seconds": round(elapsed, 1),
                },
            )
