"""Run the local V2 dashboard or the headless suite."""

import argparse
import asyncio
import json
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .backend import CASES
from .runner import run

app = FastAPI()
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
results = {}
files = {}
task = None


async def suite(case, store="sqlite"):
    results.clear()
    files.clear()
    for name in CASES if case == "ALL" else [case]:
        report = {}
        results[name] = report
        try:
            files[name] = await run(name, report, network=True, store=store)
        except Exception as exc:
            report.update(error=f"{type(exc).__name__}: {exc}", passed=False)
        outcome = report.get("notApplicable") or report.get("error", "PASS")
        print(name, outcome, flush=True)


@app.get("/")
async def index():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.post("/run/{case}")
async def start(case: str, request: Request):
    global task
    if request.headers.get("x-lab") != "run" or case not in {*CASES, "ALL"}:
        raise HTTPException(400)
    if task and not task.done():
        raise HTTPException(409)
    task = asyncio.create_task(suite(case, getattr(request.app.state, "store", "sqlite")))
    return Response(status_code=202)


@app.get("/state")
async def state():
    return dict(
        cases=CASES,
        running=bool(task and not task.done()),
        results=results,
        files={key: list(value) for key, value in files.items()},
    )


@app.get("/report")
async def report():
    return JSONResponse(
        results, headers={"Content-Disposition": "attachment; filename=v2-report.json"}
    )


@app.get("/files/{case}/{ref}")
async def download(case: str, ref: str):
    if ref not in files.get(case, {}):
        raise HTTPException(404)
    mime = {
        "image": "image/png",
        "audio": "audio/wav",
        "timing": "application/json",
        "text": "text/plain",
    }
    return Response(files[case][ref], media_type=mime[ref], headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", choices=["ALL", *CASES], nargs="?", const="ALL")
    parser.add_argument("--report", type=Path)
    parser.add_argument(
        "--store",
        choices=["sqlite", "memory"],
        default="sqlite",
        help="memory runs each case on the stateless engine",
    )
    parser.add_argument("--port", type=int, default=9110)
    args = parser.parse_args()
    if args.check:
        asyncio.run(suite(args.check, args.store))
        if args.report:
            args.report.write_text(
                json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        # None is a case that does not apply to this store.
        raise SystemExit(int(any(r["passed"] is False for r in results.values())))
    app.state.store = args.store
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
