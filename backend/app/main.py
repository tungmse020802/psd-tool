from __future__ import annotations

import os
import re
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .models import CsvInfo, GenerateRequest, ProjectManifest
from .psd_service import extract_layers, generate_batch, read_csv_metadata, render_preview
from .storage import (
    DATA_DIR,
    assemble_chunks,
    build_static_url,
    clear_directory,
    ensure_data_dirs,
    ensure_project_dirs,
    read_manifest,
    safe_extract_zip,
    save_binary_stream,
    write_manifest,
)


ensure_data_dirs()

forwarding_domain = os.getenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN")
codespaces_origin_regex = None
if forwarding_domain:
    escaped_domain = re.escape(forwarding_domain)
    codespaces_origin_regex = rf"https://.*-3000\.{escaped_domain}$"

app = FastAPI(title="PSD Batch Generator API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_origin_regex=codespaces_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=DATA_DIR), name="static")


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/projects", response_model=ProjectManifest)
async def create_project(psd_file: UploadFile = File(...)) -> ProjectManifest:
    filename = (psd_file.filename or "").lower()
    if not filename.endswith(".psd"):
        raise HTTPException(status_code=400, detail="Only PSD files are supported.")

    project_id = uuid4().hex[:12]
    paths = ensure_project_dirs(project_id)
    save_binary_stream(psd_file.file, paths["psd"])

    try:
        layers, (width, height) = extract_layers(paths["psd"])
        render_preview(paths["psd"], paths["preview"])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not parse PSD: {exc}") from exc

    manifest = ProjectManifest(
        project_id=project_id,
        width=width,
        height=height,
        preview_url=build_static_url("projects", project_id, "preview.png"),
        layers=layers,
    )
    write_manifest(manifest)
    return manifest


@app.post("/api/projects/chunked/init")
async def init_chunked_project(filename: str = Form(...)) -> dict[str, str | int]:
    normalized_name = filename.lower()
    if not normalized_name.endswith(".psd"):
        raise HTTPException(status_code=400, detail="Only PSD files are supported.")

    project_id = uuid4().hex[:12]
    paths = ensure_project_dirs(project_id)
    clear_directory(paths["psd_chunks_dir"])
    return {
        "project_id": project_id,
        "chunk_size": 5 * 1024 * 1024,
    }


@app.put("/api/projects/{project_id}/psd/chunks/{chunk_index}")
async def upload_psd_chunk(
    project_id: str,
    chunk_index: int,
    request: Request,
    total_chunks: int = Query(..., ge=1),
) -> dict[str, int]:
    if chunk_index < 0 or chunk_index >= total_chunks:
        raise HTTPException(status_code=400, detail="Invalid chunk index.")

    paths = ensure_project_dirs(project_id)
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty upload chunk.")

    chunk_path = paths["psd_chunks_dir"] / f"{chunk_index:06d}.part"
    chunk_path.write_bytes(payload)
    return {
        "received_chunk": chunk_index,
        "total_chunks": total_chunks,
    }


@app.post("/api/projects/{project_id}/psd/complete", response_model=ProjectManifest)
async def complete_chunked_project(
    project_id: str,
    filename: str = Form(...),
    total_chunks: int = Form(..., ge=1),
) -> ProjectManifest:
    if not filename.lower().endswith(".psd"):
        raise HTTPException(status_code=400, detail="Only PSD files are supported.")

    paths = ensure_project_dirs(project_id)
    try:
        assemble_chunks(paths["psd_chunks_dir"], paths["psd"], total_chunks)
        layers, (width, height) = extract_layers(paths["psd"])
        render_preview(paths["psd"], paths["preview"])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not parse PSD: {exc}") from exc
    finally:
        clear_directory(paths["psd_chunks_dir"])

    manifest = ProjectManifest(
        project_id=project_id,
        width=width,
        height=height,
        preview_url=build_static_url("projects", project_id, "preview.png"),
        layers=layers,
    )
    write_manifest(manifest)
    return manifest


@app.get("/api/projects/{project_id}", response_model=ProjectManifest)
def get_project(project_id: str) -> ProjectManifest:
    try:
        return read_manifest(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/csv", response_model=ProjectManifest)
async def upload_csv(
    project_id: str,
    csv_file: UploadFile = File(...),
    assets_zip: UploadFile | None = File(default=None),
) -> ProjectManifest:
    try:
        manifest = read_manifest(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    csv_filename = (csv_file.filename or "").lower()
    if not csv_filename.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files are supported.")

    paths = ensure_project_dirs(project_id)
    save_binary_stream(csv_file.file, paths["csv"])

    assets_loaded = any(file_path.is_file() for file_path in paths["assets_dir"].rglob("*"))
    if assets_zip is not None and assets_zip.filename:
        zip_filename = assets_zip.filename.lower()
        if not zip_filename.endswith(".zip"):
            raise HTTPException(
                status_code=400,
                detail="Assets must be uploaded as a ZIP archive.",
            )
        temp_zip = paths["project_dir"] / "assets-upload.zip"
        save_binary_stream(assets_zip.file, temp_zip)
        try:
            safe_extract_zip(temp_zip, paths["assets_dir"])
            assets_loaded = True
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Invalid assets archive: {exc}") from exc
        finally:
            temp_zip.unlink(missing_ok=True)

    try:
        columns, row_count, sample_rows = read_csv_metadata(paths["csv"])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not parse CSV: {exc}") from exc

    manifest.csv = CsvInfo(
        columns=columns,
        row_count=row_count,
        sample_rows=sample_rows,
        assets_loaded=assets_loaded,
    )
    write_manifest(manifest)
    return manifest


@app.post("/api/projects/{project_id}/generate")
def generate_images(project_id: str, request: GenerateRequest):
    try:
        manifest = read_manifest(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    paths = ensure_project_dirs(project_id)
    if not paths["csv"].exists():
        raise HTTPException(status_code=400, detail="Upload a CSV file before generating.")

    try:
        return generate_batch(
            project_id=project_id,
            psd_path=paths["psd"],
            csv_path=paths["csv"],
            assets_dir=paths["assets_dir"],
            outputs_dir=paths["outputs_dir"],
            archive_path=paths["archive"],
            request=request,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
