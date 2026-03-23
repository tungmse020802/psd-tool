from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class LayerInfo(BaseModel):
    id: int
    name: str
    path: str
    type: Literal["text", "image"]
    bbox: tuple[int, int, int, int]
    visible: bool = True


class CsvInfo(BaseModel):
    columns: list[str] = Field(default_factory=list)
    row_count: int = 0
    sample_rows: list[dict[str, Any]] = Field(default_factory=list)
    assets_loaded: bool = False


class ProjectManifest(BaseModel):
    project_id: str
    width: int
    height: int
    preview_url: str
    layers: list[LayerInfo]
    csv: CsvInfo = Field(default_factory=CsvInfo)


class MappingEntry(BaseModel):
    layer_id: int
    type: Literal["text", "image"]
    column: str


class GenerateRequest(BaseModel):
    mappings: list[MappingEntry] = Field(default_factory=list)
    output_format: Literal["png", "jpg"] = "png"
    jpeg_quality: int = Field(default=92, ge=1, le=100)


class FailedRow(BaseModel):
    row_index: int
    reason: str


class GenerateResponse(BaseModel):
    generated_count: int
    failed_rows: list[FailedRow] = Field(default_factory=list)
    output_urls: list[str] = Field(default_factory=list)
    archive_url: str | None = None

