from __future__ import annotations

import json
import re
import shutil
import zipfile
from pathlib import Path
from typing import BinaryIO

from .models import ProjectManifest


APP_DIR = Path(__file__).resolve().parent
BACKEND_DIR = APP_DIR.parent
DATA_DIR = BACKEND_DIR / "data"
PROJECTS_DIR = DATA_DIR / "projects"


def ensure_data_dirs() -> None:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)


def get_project_dir(project_id: str) -> Path:
    return PROJECTS_DIR / project_id


def ensure_project_dirs(project_id: str) -> dict[str, Path]:
    project_dir = get_project_dir(project_id)
    assets_dir = project_dir / "assets"
    outputs_dir = project_dir / "outputs"
    uploads_dir = project_dir / "uploads"
    psd_chunks_dir = uploads_dir / "psd"
    assets_dir.mkdir(parents=True, exist_ok=True)
    outputs_dir.mkdir(parents=True, exist_ok=True)
    psd_chunks_dir.mkdir(parents=True, exist_ok=True)
    return {
        "project_dir": project_dir,
        "psd": project_dir / "source.psd",
        "preview": project_dir / "preview.png",
        "csv": project_dir / "data.csv",
        "manifest": project_dir / "manifest.json",
        "assets_dir": assets_dir,
        "outputs_dir": outputs_dir,
        "uploads_dir": uploads_dir,
        "psd_chunks_dir": psd_chunks_dir,
        "archive": project_dir / "outputs.zip",
    }


def save_binary_stream(source: BinaryIO, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.seek(0)
    with destination.open("wb") as target:
        shutil.copyfileobj(source, target)


def clear_directory(directory: Path) -> None:
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)


def write_manifest(manifest: ProjectManifest) -> None:
    paths = ensure_project_dirs(manifest.project_id)
    payload = manifest.model_dump(mode="json")
    paths["manifest"].write_text(json.dumps(payload, indent=2), encoding="utf-8")


def read_manifest(project_id: str) -> ProjectManifest:
    manifest_path = ensure_project_dirs(project_id)["manifest"]
    if not manifest_path.exists():
        raise FileNotFoundError(f"Project '{project_id}' was not found.")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    return ProjectManifest.model_validate(payload)


def build_static_url(*parts: str) -> str:
    return "/static/" + "/".join(part.strip("/") for part in parts)


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = re.sub(r"-{2,}", "-", value).strip("-")
    return value or "item"


def safe_extract_zip(zip_path: Path, destination_dir: Path) -> None:
    clear_directory(destination_dir)
    destination_root = destination_dir.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            member_path = destination_dir / member.filename
            resolved_path = member_path.resolve()
            if not str(resolved_path).startswith(str(destination_root)):
                raise ValueError("Invalid asset archive: path traversal detected.")
            if member.is_dir():
                resolved_path.mkdir(parents=True, exist_ok=True)
                continue
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, resolved_path.open("wb") as target:
                shutil.copyfileobj(source, target)


def assemble_chunks(chunks_dir: Path, destination: Path, total_chunks: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as target:
        for chunk_index in range(total_chunks):
            chunk_path = chunks_dir / f"{chunk_index:06d}.part"
            if not chunk_path.exists():
                raise FileNotFoundError(f"Missing upload chunk {chunk_index + 1}/{total_chunks}.")
            with chunk_path.open("rb") as source:
                shutil.copyfileobj(source, target)
