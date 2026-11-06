"""Read-layer endpoints: the Observatory reads runs through these.

Backed by a pluggable RunSource (local runs/ or MLflow) selected by env; the
frontend never knows which. Run ids may contain ``/`` (local ids are
``model/timestamp``), hence the ``:path`` converter.
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from mini_networks.api.schemas.web import (
    ConfigResponse,
    EvidenceResponse,
    FeedbackIn,
    FeedbackList,
    FeedbackNote,
    MetricsResponse,
    ModelInfo,
    RunListResponse,
    SummaryResponse,
)
from mini_networks.web.evidence import build_evidence
from mini_networks.web.feedback import list_notes, save_note
from mini_networks.web.lessons import list_lessons, read_lesson
from mini_networks.web.model_catalog import list_model_infos
from mini_networks.web.sources import RunNotFound, RunSource, get_run_source

router = APIRouter()


@router.get("/runs", response_model=RunListResponse)
async def list_runs(source: RunSource = Depends(get_run_source)):
    return RunListResponse(runs=source.list_runs())


@router.get("/runs/{run_id:path}/metrics", response_model=MetricsResponse)
async def run_metrics(run_id: str, since: int | None = None, source: RunSource = Depends(get_run_source)):
    try:
        return source.get_metrics(run_id, since)
    except RunNotFound:
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")


@router.get("/runs/{run_id:path}/config", response_model=ConfigResponse)
async def run_config(run_id: str, source: RunSource = Depends(get_run_source)):
    try:
        return source.get_config(run_id)
    except RunNotFound:
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")


@router.get("/runs/{run_id:path}/summary", response_model=SummaryResponse)
async def run_summary(run_id: str, source: RunSource = Depends(get_run_source)):
    try:
        return source.get_summary(run_id)
    except RunNotFound:
        raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")


@router.get("/runs/{run_id:path}/artifacts/{name}")
async def run_artifact(run_id: str, name: str, source: RunSource = Depends(get_run_source)):
    try:
        path, media = source.open_artifact(run_id, name)
    except RunNotFound:
        raise HTTPException(status_code=404, detail=f"Artifact not found: {run_id}/{name}")
    return FileResponse(path, media_type=media, filename=name)


@router.get("/models", response_model=list[ModelInfo])
async def models():
    return list_model_infos()


@router.get("/evidence", response_model=EvidenceResponse)
async def evidence(source: RunSource = Depends(get_run_source)):
    """Champion / gate bar / provisional flag / run count per model."""
    # Champions live next to local runs (pull-champions writes <runs>/champions/)
    # whichever RunSource lists the runs.
    champions_root = os.environ.get("MINI_NETWORKS_RUNS", "runs")

    def tier_of(run) -> str | None:
        # Effective tier as BaseConfig computes it: fast_demo forces S.
        try:
            cfg = source.get_config(run.id).config
        except RunNotFound:
            return None
        return "S" if cfg.get("fast_demo") else cfg.get("training_tier")

    return EvidenceResponse(models=build_evidence(source.list_runs(), champions_root, tier_of))


@router.post("/feedback", response_model=FeedbackNote)
async def post_feedback(payload: FeedbackIn):
    """The owner's lab feedback (text + pictures) → playground/.lab-shots/feedback/."""
    # Public showcase deployments set MN_DISABLE_TRAIN=1: no anonymous writes.
    if os.environ.get("MN_DISABLE_TRAIN") == "1":
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        return save_note(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/feedback", response_model=FeedbackList)
async def get_feedback():
    return FeedbackList(notes=list_notes())


@router.get("/taxonomy")
async def taxonomy():
    """Atoms/molecules DAG + compositions for the playground's chart view."""
    from mini_networks.colab.catalog import COMPOSITIONS, DESCRIPTIONS
    from mini_networks.core.taxonomy import (
        COMPOSITION_TAXONOMY,
        MECHANISMS,
        MODEL_TAXONOMY,
        NOT_ON_THE_MAPS,
    )
    placed = {name: t for name, t in MODEL_TAXONOMY.items() if name not in NOT_ON_THE_MAPS}
    used = {m for t in placed.values() for m in t.introduces}
    held_back = {m for name in NOT_ON_THE_MAPS for m in MODEL_TAXONOMY[name].introduces} - used
    return {
        "mechanisms": {k: {"description": m.description, "home": m.home}
                       for k, m in MECHANISMS.items() if k not in held_back},
        "models": [
            {
                "name": name,
                "level": t.level,
                "introduces": list(t.introduces),
                "builds_on": list(t.builds_on),
                "note": t.note,
                "description": DESCRIPTIONS.get(name, ""),
            }
            for name, t in placed.items()
        ],
        "compositions": [
            {
                "name": name,
                "composes": list(COMPOSITION_TAXONOMY.get(name, ())),
                "description": DESCRIPTIONS.get(name, ""),
            }
            for name in COMPOSITIONS
        ],
    }


@router.get("/lessons")
async def lessons():
    return list_lessons()


@router.get("/lessons/{lesson_id}")
async def lesson(lesson_id: str):
    try:
        return {"id": lesson_id, "markdown": read_lesson(lesson_id)}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Lesson not found: {lesson_id}")
