"""FastAPI application for rehearsal repeat planning and pass-level annotations."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import db
from .domain import ScoreValidationError, normalize_definition
from .schemas import (
    AnnotationBatchIn,
    LegatoSegmentIn,
    LegatoSegmentOut,
    PerformanceOut,
    PracticeRunIn,
    PracticeRunOut,
    PracticeRunStopIn,
    RescoreOut,
    ScoreIn,
    ScoreOut,
    ScoreSummary,
    SubmissionOut,
)


def get_db_path() -> Path:
    return Path(os.environ.get("REHEARSAL_DB", "/data/rehearsal.db"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    path = get_db_path()
    db.init_db(path)
    if os.environ.get("REHEARSAL_SEED_DEMO", "1") == "1" and not db.list_scores(path):
        db.seed_demo(path)
    yield


app = FastAPI(
    lifespan=lifespan,
    title="排练反复与批注服务",
    description=(
        "接收小节清单与带编号的反复段，展开演奏顺序，并按'第几遍经过'保存批注。\n\n"
        "规则：每段 1～4 遍；最多两层嵌套；区间不得交叉或相同；"
        "外段重来时内段从第一遍走起。改遍数后，保留下来的经过带着原批注一起移动，"
        "被删去的经过的批注单独列出，改回遍数也不会自动挂回。"
        "提交批注时以写入时的谱为准，同一次经过还存在就收下，否则退回。\n\n"
        "连奏补练：指挥按当前谱版本与首尾步号圈定连奏段；每次实练登记实际用的"
        "谱版本和走过的首尾步号，喊停步可事后补记。清单按当前谱找回原来圈定的"
        "首尾经过，找不到任一端或前后倒置标为待重选；其余各段须由同一次实练"
        "从头到尾连续走过（段内无喊停、逐步对得上小节 ID 与各层反复段遍次）"
        "才算跑通，两次实练不能拼算。"
    ),
    version="1.1.0",
)


def db_dependency() -> Path:
    path = get_db_path()
    db.init_db(path)
    return path


@app.exception_handler(ScoreValidationError)
async def _score_validation_handler(request, exc: ScoreValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "detail": "谱的结构不合法",
            "errors": exc.errors,
        },
    )


def _score_or_404(score_id: str, db_path: Path) -> dict:
    try:
        return db.score_detail(db_path, score_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"谱 {score_id} 不存在")


@app.get("/health", tags=["meta"])
def health(db_path: Path = Depends(db_dependency)):
    return {"status": "ok", "database": str(db_path)}


@app.post("/scores", response_model=ScoreOut, status_code=201, tags=["scores"])
def create_score(payload: ScoreIn, db_path: Path = Depends(db_dependency)):
    definition = normalize_definition(payload.model_dump())
    return db.create_score(db_path, definition)


@app.get("/scores", response_model=list[ScoreSummary], tags=["scores"])
def list_scores(db_path: Path = Depends(db_dependency)):
    return db.list_scores(db_path)


@app.get("/scores/{score_id}", response_model=ScoreOut, tags=["scores"])
def read_score(score_id: str, db_path: Path = Depends(db_dependency)):
    return _score_or_404(score_id, db_path)


@app.get(
    "/scores/{score_id}/performance",
    response_model=PerformanceOut,
    tags=["performance"],
)
def read_performance(
    score_id: str,
    revision: int | None = Query(default=None, ge=1),
    include_annotations: bool = Query(default=False),
    db_path: Path = Depends(db_dependency),
):
    _score_or_404(score_id, db_path)
    try:
        return db.get_performance(
            db_path, score_id, revision=revision,
            include_annotations=include_annotations,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"版本 {revision} 不存在")


@app.put(
    "/scores/{score_id}",
    response_model=RescoreOut,
    tags=["scores"],
)
def update_score(
    score_id: str, payload: ScoreIn, db_path: Path = Depends(db_dependency)
):
    _score_or_404(score_id, db_path)
    definition = normalize_definition(payload.model_dump())
    return db.rescore(db_path, score_id, definition)


@app.get(
    "/scores/{score_id}/annotations",
    tags=["annotations"],
)
def read_annotations(score_id: str, db_path: Path = Depends(db_dependency)):
    _score_or_404(score_id, db_path)
    return db.get_annotations(db_path, score_id)


@app.get(
    "/scores/{score_id}/annotations/removed",
    tags=["annotations"],
)
def read_removed_annotations(
    score_id: str, db_path: Path = Depends(db_dependency)
):
    _score_or_404(score_id, db_path)
    return db.get_removed_annotations(db_path, score_id)


@app.post(
    "/scores/{score_id}/annotations",
    response_model=SubmissionOut,
    status_code=201,
    tags=["annotations"],
)
def submit_annotations(
    score_id: str,
    payload: AnnotationBatchIn,
    db_path: Path = Depends(db_dependency),
):
    _score_or_404(score_id, db_path)
    try:
        return db.submit_annotations(
            db_path,
            score_id,
            [item.model_dump(by_alias=True) for item in payload.annotations],
            base_revision=payload.base_revision,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get(
    "/scores/{score_id}/submissions",
    tags=["annotations"],
)
def read_submissions(score_id: str, db_path: Path = Depends(db_dependency)):
    _score_or_404(score_id, db_path)
    return db.get_submissions(db_path, score_id)


# ------------------------------------------------------------ legato practice


@app.post(
    "/scores/{score_id}/legato-segments",
    response_model=LegatoSegmentOut,
    status_code=201,
    tags=["legato"],
)
def create_legato_segment(
    score_id: str,
    payload: LegatoSegmentIn,
    db_path: Path = Depends(db_dependency),
):
    """按当前谱版本与首尾展开步号圈定要连奏的段。"""

    _score_or_404(score_id, db_path)
    try:
        return db.create_legato_segment(
            db_path,
            score_id,
            payload.start_step,
            payload.end_step,
            payload.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get(
    "/scores/{score_id}/legato-segments",
    tags=["legato"],
)
def read_legato_segments(
    score_id: str, db_path: Path = Depends(db_dependency)
):
    _score_or_404(score_id, db_path)
    return db.list_legato_segments(db_path, score_id)


@app.post(
    "/scores/{score_id}/practice-runs",
    response_model=PracticeRunOut,
    status_code=201,
    tags=["legato"],
)
def create_practice_run(
    score_id: str,
    payload: PracticeRunIn,
    db_path: Path = Depends(db_dependency),
):
    """登记一次实练：实际用的谱版本与走过的首尾步号，喊停步可先不填。"""

    _score_or_404(score_id, db_path)
    try:
        return db.create_practice_run(
            db_path,
            score_id,
            revision=payload.revision,
            first_step=payload.first_step,
            last_step=payload.last_step,
            note=payload.note,
            stop_after_step=payload.stop_after_step,
        )
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"版本 {payload.revision} 不存在"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get(
    "/scores/{score_id}/practice-runs",
    tags=["legato"],
)
def read_practice_runs(
    score_id: str, db_path: Path = Depends(db_dependency)
):
    _score_or_404(score_id, db_path)
    return db.list_practice_runs(db_path, score_id)


@app.patch(
    "/scores/{score_id}/practice-runs/{run_id}",
    response_model=PracticeRunOut,
    tags=["legato"],
)
def update_practice_run_stop(
    score_id: str,
    run_id: str,
    payload: PracticeRunStopIn,
    db_path: Path = Depends(db_dependency),
):
    """事后补记（或清除）在哪一步之后喊停。"""

    _score_or_404(score_id, db_path)
    try:
        return db.update_practice_run_stop(
            db_path, score_id, run_id, payload.stop_after_step
        )
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"实练 {run_id} 不存在"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get(
    "/scores/{score_id}/legato-checklist",
    tags=["legato"],
)
def read_legato_checklist(
    score_id: str, db_path: Path = Depends(db_dependency)
):
    """整份清单按同一时点的当前谱与全部实练记录判定跑通/待补练/待重选。"""

    _score_or_404(score_id, db_path)
    return db.legato_checklist(db_path, score_id)


@app.post("/demo/reset", tags=["meta"], status_code=201)
def reset_demo(db_path: Path = Depends(db_dependency)):
    db.reset_all(db_path)
    detail = db.seed_demo(db_path)
    return {
        "message": "已重建演示谱",
        "score_id": detail["score_id"],
        "score": detail,
    }
