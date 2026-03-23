from __future__ import annotations

import base64
import binascii
import math
import re
import subprocess
import zipfile
from io import BytesIO
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import pandas as pd
from PIL import Image, ImageDraw, ImageFont, ImageOps
from psd_tools import PSDImage
from psd_tools.api.layers import Layer, TypeLayer

from .models import FailedRow, GenerateRequest, GenerateResponse, LayerInfo
from .storage import build_static_url, clear_directory, slugify


TEXT_KIND = "type"
IMAGE_KINDS = {"pixel", "smartobject", "shape", "psdimage"}
FONT_FALLBACKS = (
    "DejaVu Sans",
    "Liberation Sans",
    "Noto Sans",
    "Arial",
    "sans-serif",
)
FONT_CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "fonts"
KNOWN_GOOGLE_FONTS = {
    "Montserrat": {
        "roman_file": "Montserrat[wght].ttf",
        "roman_url": (
            "https://raw.githubusercontent.com/google/fonts/main/ofl/montserrat/"
            "Montserrat%5Bwght%5D.ttf"
        ),
        "italic_file": "Montserrat-Italic[wght].ttf",
        "italic_url": (
            "https://raw.githubusercontent.com/google/fonts/main/ofl/montserrat/"
            "Montserrat-Italic%5Bwght%5D.ttf"
        ),
        "variable": True,
    },
    "Homemade Apple": {
        "roman_file": "HomemadeApple-Regular.ttf",
        "roman_url": (
            "https://raw.githubusercontent.com/google/fonts/main/apache/homemadeapple/"
            "HomemadeApple-Regular.ttf"
        ),
        "variable": False,
    },
}
FONT_WEIGHT_HINTS = (
    (("thin", "hairline"), 100),
    (("extralight", "ultralight"), 200),
    (("light",), 300),
    (("regular", "book", "roman", "normal"), 400),
    (("medium",), 500),
    (("semibold", "demibold"), 600),
    (("extrabold", "ultrabold"), 800),
    (("black", "heavy"), 900),
    (("bold",), 700),
)


@dataclass(frozen=True)
class TextStyle:
    font_name: str | None
    font_size: float
    color: tuple[int, int, int, int]
    alignment: str
    line_spacing: int
    rotation_degrees: float
    auto_wrap: bool


@dataclass(frozen=True)
class ImageMaskSpec:
    position: tuple[int, int]
    size: tuple[int, int]
    alpha_mask: Image.Image | None


@dataclass(frozen=True)
class TextRenderSpec:
    bbox: tuple[int, int, int, int]
    style: TextStyle
    reference_text: str


@dataclass(frozen=True)
class ResolvedFont:
    path: str
    variation_weight: int | None = None


def extract_layers(psd_path: Path) -> tuple[list[LayerInfo], tuple[int, int]]:
    psd = PSDImage.open(psd_path)
    layers = _collect_layers(psd)
    return layers, (psd.width, psd.height)


def render_preview(psd_path: Path, preview_path: Path) -> None:
    psd = PSDImage.open(psd_path)
    preview = psd.composite(force=True)
    preview.convert("RGBA").save(preview_path, format="PNG")


def read_csv_metadata(csv_path: Path) -> tuple[list[str], int, list[dict[str, str]]]:
    dataframe = pd.read_csv(csv_path).fillna("")
    columns = [str(column) for column in dataframe.columns.tolist()]
    sample_rows = dataframe.head(5).astype(str).to_dict(orient="records")
    return columns, int(len(dataframe.index)), sample_rows


def generate_batch(
    project_id: str,
    psd_path: Path,
    csv_path: Path,
    assets_dir: Path,
    outputs_dir: Path,
    archive_path: Path,
    request: GenerateRequest,
) -> GenerateResponse:
    if not request.mappings:
        raise ValueError("At least one layer mapping is required.")

    psd = PSDImage.open(psd_path)
    layer_lookup = _build_layer_lookup(psd)
    dataframe = pd.read_csv(csv_path).fillna("")

    missing_columns = sorted(
        {
            mapping.column
            for mapping in request.mappings
            if mapping.column not in dataframe.columns
        }
    )
    if missing_columns:
        raise ValueError(
            "CSV does not contain mapped columns: " + ", ".join(missing_columns)
        )

    excluded_layer_ids = {mapping.layer_id for mapping in request.mappings}
    base_image = psd.composite(
        force=True,
        layer_filter=lambda layer: bool(
            layer.is_visible() and layer.layer_id not in excluded_layer_ids
        ),
    ).convert("RGBA")

    text_specs: dict[int, TextRenderSpec] = {}
    image_specs: dict[int, ImageMaskSpec] = {}
    for mapping in request.mappings:
        layer = layer_lookup.get(mapping.layer_id)
        if layer is None:
            raise ValueError(f"Layer id {mapping.layer_id} was not found in the PSD.")
        if mapping.type == "text":
            text_specs[mapping.layer_id] = _build_text_render_spec(layer)
        else:
            image_specs[mapping.layer_id] = _extract_image_mask(layer)

    clear_directory(outputs_dir)
    archive_path.unlink(missing_ok=True)

    output_urls: list[str] = []
    failed_rows: list[FailedRow] = []
    extension = "jpg" if request.output_format == "jpg" else "png"

    for row_number, record in enumerate(dataframe.astype(str).to_dict(orient="records"), 1):
        composed = base_image.copy()
        try:
            for mapping in request.mappings:
                raw_value = str(record.get(mapping.column, "")).strip()
                if mapping.type == "text":
                    _render_text(composed, text_specs[mapping.layer_id], raw_value)
                    continue

                source_image = _load_mapped_image(raw_value, assets_dir)
                _render_image(composed, image_specs[mapping.layer_id], source_image)
        except Exception as exc:  # noqa: BLE001
            failed_rows.append(FailedRow(row_index=row_number, reason=str(exc)))
            continue

        file_stem = _build_output_stem(
            row_number=row_number,
            record=record,
            mappings=request.mappings,
        )
        output_path = outputs_dir / f"{file_stem}.{extension}"
        _save_output_image(
            image=composed,
            output_path=output_path,
            output_format=request.output_format,
            jpeg_quality=request.jpeg_quality,
        )
        output_urls.append(build_static_url("projects", project_id, "outputs", output_path.name))

    if output_urls:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file_path in sorted(outputs_dir.iterdir()):
                if file_path.is_file():
                    archive.write(file_path, arcname=file_path.name)

    return GenerateResponse(
        generated_count=len(output_urls),
        failed_rows=failed_rows,
        output_urls=output_urls,
        archive_url=(
            build_static_url("projects", project_id, archive_path.name)
            if output_urls
            else None
        ),
    )


def _collect_layers(container: PSDImage | Layer, parent_path: str = "") -> list[LayerInfo]:
    layers: list[LayerInfo] = []
    for child in container:
        if not child.is_visible():
            continue

        layer_name = (child.name or "").strip() or f"Layer {child.layer_id}"
        current_path = f"{parent_path}/{layer_name}" if parent_path else layer_name

        if child.is_group():
            layers.extend(_collect_layers(child, current_path))
            continue

        layer_type = _classify_layer(child)
        if layer_type is None:
            continue

        x, y, width, height = _bbox_from_layer(child)
        if width <= 0 or height <= 0:
            continue

        layers.append(
            LayerInfo(
                id=int(child.layer_id),
                name=layer_name,
                path=current_path,
                type=layer_type,
                bbox=(x, y, width, height),
                visible=True,
            )
        )
    return layers


def _classify_layer(layer: Layer) -> str | None:
    if layer.kind == TEXT_KIND:
        return "text"
    if layer.kind in IMAGE_KINDS:
        return "image"
    return None


def _build_layer_lookup(container: PSDImage | Layer) -> dict[int, Layer]:
    lookup: dict[int, Layer] = {}
    for child in container:
        if child.is_group():
            lookup.update(_build_layer_lookup(child))
            continue
        lookup[int(child.layer_id)] = child
    return lookup


def _bbox_from_layer(layer: Layer) -> tuple[int, int, int, int]:
    left, top, right, bottom = layer.bbox
    return int(left), int(top), int(right - left), int(bottom - top)


def _extract_text_style(layer: Layer) -> TextStyle:
    if not isinstance(layer, TypeLayer):
        return TextStyle(
            font_name=None,
            font_size=float(max(14, int((_bbox_from_layer(layer)[3] or 24) * 0.72))),
            color=(17, 24, 39, 255),
            alignment="left",
            line_spacing=2,
            rotation_degrees=0.0,
            auto_wrap=True,
        )

    typesetting = layer.typesetting
    first_run = typesetting.runs[0] if typesetting.runs else None
    first_paragraph = typesetting.paragraphs[0] if typesetting.paragraphs else None
    bbox = _bbox_from_layer(layer)
    _, vertical_scale, rotation_degrees = _extract_transform_metrics(layer.transform)

    base_font_size = (
        float(first_run.style.font_size)
        if first_run and first_run.style.font_size
        else float(max(14, bbox[3] * 0.72))
    )
    effective_font_size = max(8.0, base_font_size * vertical_scale)

    color = (
        _argb_to_rgba(first_run.style.fill_color)
        if first_run and first_run.style.fill_color
        else (17, 24, 39, 255)
    )
    alignment = "left"
    if first_paragraph is not None:
        justification_name = first_paragraph.style.justification.name.upper()
        if "CENTER" in justification_name:
            alignment = "center"
        elif "RIGHT" in justification_name:
            alignment = "right"

    line_spacing = int(round(effective_font_size * 0.08))
    if first_run is not None and first_run.style.leading:
        line_spacing = int(
            round((float(first_run.style.leading) - base_font_size) * vertical_scale)
        )

    return TextStyle(
        font_name=first_run.style.font_name if first_run else None,
        font_size=effective_font_size,
        color=color,
        alignment=alignment,
        line_spacing=line_spacing,
        rotation_degrees=rotation_degrees,
        auto_wrap=bool(getattr(layer, "text_type", 0) == 1),
    )


def _build_text_render_spec(layer: Layer) -> TextRenderSpec:
    bbox = _bbox_from_layer(layer)
    style = _extract_text_style(layer)
    reference_text = _normalize_text_value(getattr(layer, "text", "") or "")
    calibrated_size = _calibrate_font_size(
        reference_text=reference_text,
        style=style,
        width=bbox[2],
        height=bbox[3],
    )
    return TextRenderSpec(
        bbox=bbox,
        style=replace(style, font_size=float(calibrated_size)),
        reference_text=reference_text,
    )


def _extract_transform_metrics(
    transform: tuple[float, float, float, float, float, float] | None,
) -> tuple[float, float, float]:
    if not transform or len(transform) != 6:
        return 1.0, 1.0, 0.0

    a, b, c, d, _, _ = (float(value) for value in transform)
    horizontal_scale = max(0.01, math.hypot(a, b))
    vertical_scale = max(0.01, math.hypot(c, d))
    rotation_degrees = math.degrees(math.atan2(b, a))
    return horizontal_scale, vertical_scale, rotation_degrees


def _argb_to_rgba(color: tuple[float, ...] | None) -> tuple[int, int, int, int]:
    if not color:
        return (17, 24, 39, 255)

    values = [max(0.0, min(1.0, float(channel))) for channel in color]
    if len(values) == 4:
        alpha, red, green, blue = values
    elif len(values) == 3:
        red, green, blue = values
        alpha = 1.0
    else:
        return (17, 24, 39, 255)

    return (
        int(round(red * 255)),
        int(round(green * 255)),
        int(round(blue * 255)),
        int(round(alpha * 255)),
    )


def _normalize_font_family_name(font_name: str | None) -> str | None:
    if not font_name:
        return None

    normalized = font_name.replace("_", " ").strip()
    normalized = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized or None


def _extract_font_weight(style_name: str) -> int | None:
    style_name = style_name.lower()
    for keywords, weight in FONT_WEIGHT_HINTS:
        if any(keyword in style_name for keyword in keywords):
            return weight
    return None


def _parse_font_request(font_name: str | None) -> tuple[str | None, int | None, bool]:
    if not font_name:
        return None, None, False

    raw_family, raw_style = (font_name.split("-", 1) + [""])[:2]
    family = _normalize_font_family_name(raw_family)
    style_name = raw_style.replace("_", " ").replace("-", " ").strip()
    italic = any(token in style_name.lower() for token in ("italic", "oblique"))
    weight = _extract_font_weight(style_name)
    return family, weight, italic


@lru_cache(maxsize=32)
def _ensure_google_font_download(family: str, italic: bool) -> Path | None:
    config = KNOWN_GOOGLE_FONTS.get(family)
    if not config:
        return None

    file_key = "italic_file" if italic and config.get("italic_file") else "roman_file"
    url_key = "italic_url" if italic and config.get("italic_url") else "roman_url"
    target_path = FONT_CACHE_DIR / config[file_key]
    if target_path.exists():
        return target_path

    FONT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    request = Request(config[url_key], headers={"User-Agent": "psd-batch-generator/1.0"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = response.read()
    except (HTTPError, URLError):
        return None

    target_path.write_bytes(payload)
    return target_path


@lru_cache(maxsize=64)
def _resolve_font_resource(font_name: str | None) -> ResolvedFont | None:
    family, weight, italic = _parse_font_request(font_name)
    if family:
        downloaded_path = _ensure_google_font_download(family, italic)
        if downloaded_path is not None:
            config = KNOWN_GOOGLE_FONTS.get(family, {})
            return ResolvedFont(
                path=str(downloaded_path),
                variation_weight=(weight or 400) if config.get("variable") else None,
            )

    candidates: list[str] = []
    for candidate in (font_name, family, *FONT_FALLBACKS):
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    for candidate in candidates:
        command = ["fc-match", "-f", "%{file}", candidate]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        font_path = result.stdout.strip()
        if font_path and Path(font_path).exists():
            return ResolvedFont(path=font_path)
    return None


@lru_cache(maxsize=256)
def _load_font(font_name: str | None, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    resolved = _resolve_font_resource(font_name)
    if resolved:
        font = ImageFont.truetype(resolved.path, size=max(1, int(size)))
        if resolved.variation_weight is not None:
            try:
                font.set_variation_by_axes([resolved.variation_weight])
            except OSError:
                pass
        return font
    return ImageFont.load_default()


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    raw_lines = text.replace("\r", "\n").split("\n")
    wrapped_lines: list[str] = []
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            wrapped_lines.append("")
            continue

        words = stripped.split()
        current = words[0]
        for word in words[1:]:
            proposal = f"{current} {word}"
            if draw.textlength(proposal, font=font) <= max_width:
                current = proposal
                continue

            wrapped_lines.extend(_break_long_text(draw, current, font, max_width))
            current = word
        wrapped_lines.extend(_break_long_text(draw, current, font, max_width))
    return wrapped_lines or [""]


def _break_long_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    if draw.textlength(text, font=font) <= max_width:
        return [text]

    chunks: list[str] = []
    current = ""
    for character in text:
        proposal = f"{current}{character}"
        if current and draw.textlength(proposal, font=font) > max_width:
            chunks.append(current)
            current = character
            continue
        current = proposal
    if current:
        chunks.append(current)
    return chunks or [text]


def _pick_text_layout(
    value: str,
    style: TextStyle,
    width: int,
    height: int,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, str, int]:
    probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
    target_width = max(1, width)
    target_height = max(1, height)
    tolerance = 2
    for size in range(max(8, int(round(style.font_size))), 7, -1):
        font = _load_font(style.font_name, size)
        spacing = _clamp_line_spacing(style.line_spacing, size)
        prepared_text = _prepare_text_for_layout(
            draw=probe_draw,
            text=value,
            font=font,
            max_width=target_width,
            auto_wrap=style.auto_wrap,
        )
        overlay = _render_text_overlay(
            text=prepared_text,
            font=font,
            fill=(255, 255, 255, 255),
            spacing=spacing,
            alignment=style.alignment,
        )
        if (
            overlay.width <= target_width + tolerance
            and overlay.height <= target_height + tolerance
        ):
            return font, prepared_text, spacing

    smallest_font = _load_font(style.font_name, 8)
    spacing = _clamp_line_spacing(style.line_spacing, 8)
    prepared_text = _prepare_text_for_layout(
        draw=probe_draw,
        text=value,
        font=smallest_font,
        max_width=target_width,
        auto_wrap=style.auto_wrap,
    )
    return smallest_font, prepared_text, spacing


def _calibrate_font_size(
    reference_text: str,
    style: TextStyle,
    width: int,
    height: int,
) -> int:
    if not reference_text.strip():
        return max(8, int(round(style.font_size)))

    probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
    base_size = max(8, int(round(style.font_size)))
    minimum_size = max(8, int(round(base_size * 0.5)))
    maximum_size = max(base_size + 32, int(round(base_size * 1.5)))
    best_size = base_size
    best_score = float("inf")

    for size in range(minimum_size, maximum_size + 1):
        font = _load_font(style.font_name, size)
        spacing = _clamp_line_spacing(style.line_spacing, size)
        prepared_text = _prepare_text_for_layout(
            draw=probe_draw,
            text=reference_text,
            font=font,
            max_width=max(1, width),
            auto_wrap=style.auto_wrap,
        )
        overlay = _render_text_overlay(
            text=prepared_text,
            font=font,
            fill=(255, 255, 255, 255),
            spacing=spacing,
            alignment=style.alignment,
        )
        score = abs(overlay.width - width) + (abs(overlay.height - height) * 1.5)
        if score < best_score:
            best_score = score
            best_size = size

    return best_size


def _normalize_text_value(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _prepare_text_for_layout(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    auto_wrap: bool,
) -> str:
    normalized = _normalize_text_value(text)
    if not auto_wrap:
        return normalized
    return "\n".join(_wrap_text(draw, normalized, font, max(1, max_width)))


def _clamp_line_spacing(line_spacing: int, font_size: int) -> int:
    return max(-(font_size - 1), int(round(line_spacing)))


def _render_text_overlay(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int, int],
    spacing: int,
    alignment: str,
) -> Image.Image:
    if not text:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
    bounds = probe.multiline_textbbox(
        (0, 0),
        text,
        font=font,
        spacing=spacing,
        align=alignment,
    )

    padding = 4
    overlay = Image.new(
        "RGBA",
        (
            max(1, int(math.ceil(bounds[2] - bounds[0])) + (padding * 2)),
            max(1, int(math.ceil(bounds[3] - bounds[1])) + (padding * 2)),
        ),
        (0, 0, 0, 0),
    )
    draw = ImageDraw.Draw(overlay)
    draw.multiline_text(
        (padding - bounds[0], padding - bounds[1]),
        text,
        font=font,
        fill=fill,
        spacing=spacing,
        align=alignment,
    )

    alpha_bbox = overlay.getchannel("A").getbbox()
    if alpha_bbox is None:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    return overlay.crop(alpha_bbox)


def _render_text(image: Image.Image, spec: TextRenderSpec, value: str) -> None:
    if not value:
        return

    x, y, width, height = spec.bbox
    rotation = _snap_right_angle(spec.style.rotation_degrees)
    layout_width = width
    layout_height = height
    if abs(rotation) in {90, 270}:
        layout_width, layout_height = height, width

    font, wrapped_text, spacing = _pick_text_layout(
        value=_normalize_text_value(value),
        style=spec.style,
        width=max(1, layout_width),
        height=max(1, layout_height),
    )
    overlay = _render_text_overlay(
        wrapped_text,
        font=font,
        fill=spec.style.color,
        spacing=spacing,
        alignment=spec.style.alignment,
    )
    if abs(rotation) in {90, 180, 270}:
        overlay = overlay.rotate(rotation, expand=True, resample=Image.Resampling.BICUBIC)

    if spec.style.alignment == "center":
        text_x = x + ((width - overlay.width) / 2)
    elif spec.style.alignment == "right":
        text_x = x + width - overlay.width
    else:
        text_x = x
    text_y = y + ((height - overlay.height) / 2)
    image.alpha_composite(overlay, dest=(int(round(text_x)), int(round(text_y))))


def _snap_right_angle(rotation_degrees: float) -> int:
    normalized = ((rotation_degrees + 180) % 360) - 180
    nearest = int(round(normalized / 90.0) * 90)
    if abs(normalized - nearest) <= 1:
        return nearest
    return int(round(normalized))


def _extract_image_mask(layer: Layer) -> ImageMaskSpec:
    left, top, width, height = _bbox_from_layer(layer)
    placeholder = layer.topil()
    alpha_mask = None
    target_size = (width, height)
    if placeholder is not None:
        placeholder = placeholder.convert("RGBA")
        target_size = placeholder.size
        alpha_mask = placeholder.getchannel("A")
        if not alpha_mask.getbbox():
            alpha_mask = None
    return ImageMaskSpec(position=(left, top), size=target_size, alpha_mask=alpha_mask)


def _resolve_asset_path(asset_reference: str, assets_dir: Path) -> Path:
    if not asset_reference:
        raise ValueError("Image mapping column contains an empty value.")

    provided_path = Path(asset_reference)
    if provided_path.is_absolute() and provided_path.exists():
        return provided_path

    candidate = (assets_dir / asset_reference).resolve()
    assets_root = assets_dir.resolve()
    if not str(candidate).startswith(str(assets_root)):
        raise ValueError("Asset path escapes the uploaded assets directory.")
    if not candidate.exists():
        raise FileNotFoundError(
            f"Asset '{asset_reference}' was not found in the uploaded assets archive."
        )
    return candidate


def _load_mapped_image(asset_reference: str, assets_dir: Path) -> Image.Image:
    if _is_remote_image_url(asset_reference):
        return _load_remote_image(asset_reference)

    if asset_reference.startswith("data:image/"):
        return _decode_data_uri_image(asset_reference)

    asset_path = _resolve_asset_path(asset_reference, assets_dir)
    return Image.open(asset_path).convert("RGBA")


def _decode_data_uri_image(data_uri: str) -> Image.Image:
    try:
        header, encoded = data_uri.split(",", 1)
    except ValueError as exc:
        raise ValueError("Invalid data URI image format.") from exc

    if ";base64" not in header:
        raise ValueError("Only base64-encoded data URI images are supported.")

    try:
        payload = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Image data URI contains invalid base64 content.") from exc

    try:
        return Image.open(BytesIO(payload)).convert("RGBA")
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Image data URI could not be decoded as an image.") from exc


def _is_remote_image_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _load_remote_image(url: str) -> Image.Image:
    request = Request(
        url,
        headers={
            "User-Agent": "psd-batch-generator/1.0",
            "Accept": "image/*,*/*;q=0.8",
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            payload = response.read()
    except HTTPError as exc:
        raise ValueError(f"Image URL returned HTTP {exc.code}: {url}") from exc
    except URLError as exc:
        raise ValueError(f"Could not fetch image URL: {url}") from exc

    try:
        return Image.open(BytesIO(payload)).convert("RGBA")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"URL did not return a valid image: {url}") from exc


def _render_image(image: Image.Image, spec: ImageMaskSpec, source: Image.Image) -> None:
    fitted = ImageOps.fit(source, spec.size, method=Image.Resampling.LANCZOS)
    if spec.alpha_mask is not None:
        fitted.putalpha(spec.alpha_mask)
    image.alpha_composite(fitted, dest=spec.position)


def _build_output_stem(
    row_number: int,
    record: dict[str, str],
    mappings: list,
) -> str:
    preferred_mappings = sorted(mappings, key=lambda mapping: 0 if mapping.type == "text" else 1)
    for mapping in preferred_mappings:
        raw_value = str(record.get(mapping.column, "")).strip()
        if not raw_value or raw_value.startswith("data:"):
            continue

        candidate = raw_value
        if mapping.type == "image":
            candidate = Path(raw_value).stem

        normalized = slugify(candidate[:80])
        if normalized and normalized != "item":
            return f"{row_number:03d}-{normalized}"

    return f"{row_number:03d}-output"


def _save_output_image(
    image: Image.Image,
    output_path: Path,
    output_format: str,
    jpeg_quality: int,
) -> None:
    if output_format == "jpg":
        flattened = Image.new("RGB", image.size, (255, 255, 255))
        flattened.paste(image, mask=image.getchannel("A"))
        flattened.save(output_path, format="JPEG", quality=jpeg_quality, optimize=True)
        return

    image.save(output_path, format="PNG")
