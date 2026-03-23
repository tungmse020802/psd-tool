"use client";

import { ChangeEvent, FormEvent, useEffect, useState } from "react";

type LayerType = "text" | "image";

type LayerInfo = {
  id: number;
  name: string;
  path: string;
  type: LayerType;
  bbox: [number, number, number, number];
  visible: boolean;
};

type CsvInfo = {
  columns: string[];
  row_count: number;
  sample_rows: Record<string, string>[];
  assets_loaded: boolean;
};

type ProjectManifest = {
  project_id: string;
  width: number;
  height: number;
  preview_url: string;
  layers: LayerInfo[];
  csv: CsvInfo;
};

type MappingEntry = {
  layer_id: number;
  type: LayerType;
  column: string;
};

type FailedRow = {
  row_index: number;
  reason: string;
};

type GenerateResponse = {
  generated_count: number;
  failed_rows: FailedRow[];
  output_urls: string[];
  archive_url: string | null;
};

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL?.replace(/\/$/, "") ?? "";
const SAFE_DIRECT_UPLOAD_LIMIT = 14 * 1024 * 1024;
const PSD_CHUNK_SIZE = 5 * 1024 * 1024;

function getAssetUrl(path: string) {
  return API_BASE_URL ? `${API_BASE_URL}${path}` : path;
}

function normalizeKey(value: string) {
  return value.toLowerCase().replace(/[^a-z0-9]/g, "");
}

function guessColumn(layer: LayerInfo, columns: string[]) {
  const layerCandidates = [
    layer.name,
    layer.path,
    layer.name.replace(/_(text|img|image)$/i, ""),
    layer.name.replace(/(text|img|image)$/i, ""),
  ]
    .map(normalizeKey)
    .filter(Boolean);

  for (const column of columns) {
    const normalizedColumn = normalizeKey(column);
    if (layerCandidates.includes(normalizedColumn)) {
      return column;
    }
  }

  for (const candidate of layerCandidates) {
    const column = columns.find((item) => normalizeKey(item).includes(candidate));
    if (column) {
      return column;
    }
  }

  return "";
}

function formatLayerBadge(type: LayerType) {
  return type === "text" ? "Text" : "Image";
}

async function parseJsonResponse<T>(response: Response): Promise<T> {
  const payload = (await response.json()) as T | { detail?: string };
  if (!response.ok) {
    const detail =
      typeof payload === "object" && payload && "detail" in payload
        ? payload.detail
        : "Request failed.";
    throw new Error(detail || "Request failed.");
  }
  return payload as T;
}

export default function HomePage() {
  const [project, setProject] = useState<ProjectManifest | null>(null);
  const [selectedLayerId, setSelectedLayerId] = useState<number | null>(null);
  const [mappings, setMappings] = useState<Record<number, MappingEntry>>({});
  const [outputFormat, setOutputFormat] = useState<"png" | "jpg">("png");
  const [jpegQuality, setJpegQuality] = useState(92);
  const [psdFile, setPsdFile] = useState<File | null>(null);
  const [csvFile, setCsvFile] = useState<File | null>(null);
  const [assetsZip, setAssetsZip] = useState<File | null>(null);
  const [result, setResult] = useState<GenerateResponse | null>(null);
  const [statusMessage, setStatusMessage] = useState(
    "Bắt đầu bằng cách upload PSD để lấy preview và danh sách layer.",
  );
  const [errorMessage, setErrorMessage] = useState("");
  const [isUploadingPsd, setIsUploadingPsd] = useState(false);
  const [isUploadingCsv, setIsUploadingCsv] = useState(false);
  const [isGenerating, setIsGenerating] = useState(false);
  const csvColumns = project?.csv.columns ?? [];
  const sampleRows = project?.csv.sample_rows ?? [];

  useEffect(() => {
    if (!project?.layers.length) {
      setSelectedLayerId(null);
      return;
    }

    if (!selectedLayerId || !project.layers.some((layer) => layer.id === selectedLayerId)) {
      setSelectedLayerId(project.layers[0].id);
    }
  }, [project, selectedLayerId]);

  useEffect(() => {
    if (!project || !csvColumns.length) {
      return;
    }

    setMappings((current) => {
      const next = { ...current };
      let changed = false;

      for (const layer of project.layers) {
        if (next[layer.id]?.column) {
          continue;
        }

        const suggestedColumn = guessColumn(layer, csvColumns);
        if (!suggestedColumn) {
          continue;
        }

        next[layer.id] = {
          layer_id: layer.id,
          type: layer.type,
          column: suggestedColumn,
        };
        changed = true;
      }

      return changed ? next : current;
    });
  }, [project, csvColumns]);

  const selectedLayer =
    project?.layers.find((layer) => layer.id === selectedLayerId) ?? null;

  const mappedEntries = Object.values(mappings).filter((entry) => entry.column);
  const hasCsv = csvColumns.length > 0;

  function handleFilePick(
    setter: (file: File | null) => void,
    event: ChangeEvent<HTMLInputElement>,
  ) {
    setter(event.target.files?.[0] ?? null);
  }

  async function handlePsdUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!psdFile) {
      setErrorMessage("Chọn một file PSD trước khi upload.");
      return;
    }

    setIsUploadingPsd(true);
    setErrorMessage("");
    setStatusMessage("Đang chuẩn bị upload PSD...");

    try {
      let manifest: ProjectManifest;

      if (psdFile.size < SAFE_DIRECT_UPLOAD_LIMIT) {
        const body = new FormData();
        body.append("psd_file", psdFile);
        setStatusMessage("Đang parse PSD và render preview...");
        const response = await fetch(`${API_BASE_URL}/api/projects`, {
          method: "POST",
          body,
        });
        manifest = await parseJsonResponse<ProjectManifest>(response);
      } else {
        setStatusMessage("PSD lớn, đang chuyển sang chunked upload...");
        const initBody = new FormData();
        initBody.append("filename", psdFile.name);

        const initResponse = await fetch(`${API_BASE_URL}/api/projects/chunked/init`, {
          method: "POST",
          body: initBody,
        });
        const initPayload = await parseJsonResponse<{ project_id: string; chunk_size: number }>(
          initResponse,
        );

        const totalChunks = Math.ceil(psdFile.size / PSD_CHUNK_SIZE);
        for (let chunkIndex = 0; chunkIndex < totalChunks; chunkIndex += 1) {
          const start = chunkIndex * PSD_CHUNK_SIZE;
          const end = Math.min(start + PSD_CHUNK_SIZE, psdFile.size);
          const chunk = psdFile.slice(start, end);

          setStatusMessage(`Đang upload PSD chunk ${chunkIndex + 1}/${totalChunks}...`);
          const chunkResponse = await fetch(
            `${API_BASE_URL}/api/projects/${initPayload.project_id}/psd/chunks/${chunkIndex}?total_chunks=${totalChunks}`,
            {
              method: "PUT",
              headers: {
                "Content-Type": "application/octet-stream",
              },
              body: chunk,
            },
          );
          await parseJsonResponse(chunkResponse);
        }

        setStatusMessage("Đang ghép file PSD và render preview...");
        const completeBody = new FormData();
        completeBody.append("filename", psdFile.name);
        completeBody.append("total_chunks", String(totalChunks));

        const completeResponse = await fetch(
          `${API_BASE_URL}/api/projects/${initPayload.project_id}/psd/complete`,
          {
            method: "POST",
            body: completeBody,
          },
        );
        manifest = await parseJsonResponse<ProjectManifest>(completeResponse);
      }

      setProject(manifest);
      setMappings({});
      setResult(null);
      setCsvFile(null);
      setAssetsZip(null);
      setStatusMessage("PSD đã sẵn sàng. Bây giờ upload CSV để map dữ liệu.");
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : "Upload PSD thất bại.");
    } finally {
      setIsUploadingPsd(false);
    }
  }

  async function handleCsvUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!project) {
      setErrorMessage("Upload PSD trước khi upload CSV.");
      return;
    }
    if (!csvFile) {
      setErrorMessage("Chọn file CSV trước khi upload.");
      return;
    }

    const body = new FormData();
    body.append("csv_file", csvFile);
    if (assetsZip) {
      body.append("assets_zip", assetsZip);
    }

    setIsUploadingCsv(true);
    setErrorMessage("");
    setStatusMessage("Đang load CSV và assets...");

    try {
      const response = await fetch(`${API_BASE_URL}/api/projects/${project.project_id}/csv`, {
        method: "POST",
        body,
      });
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(payload.detail ?? "Upload CSV thất bại.");
      }

      setProject(payload as ProjectManifest);
      setResult(null);
      setStatusMessage("CSV đã sẵn sàng. Chọn layer và map với cột tương ứng.");
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : "Upload CSV thất bại.");
    } finally {
      setIsUploadingCsv(false);
    }
  }

  function updateMapping(layer: LayerInfo, column: string) {
    setMappings((current) => {
      const next = { ...current };
      if (!column) {
        delete next[layer.id];
        return next;
      }

      next[layer.id] = {
        layer_id: layer.id,
        type: layer.type,
        column,
      };
      return next;
    });
  }

  async function handleGenerate() {
    if (!project) {
      setErrorMessage("Upload PSD trước.");
      return;
    }
    if (!csvColumns.length) {
      setErrorMessage("Upload CSV trước khi generate.");
      return;
    }
    if (!mappedEntries.length) {
      setErrorMessage("Chọn ít nhất một mapping trước khi generate.");
      return;
    }

    setIsGenerating(true);
    setErrorMessage("");
    setStatusMessage("Đang generate ảnh hàng loạt...");

    try {
      const response = await fetch(`${API_BASE_URL}/api/projects/${project.project_id}/generate`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          mappings: mappedEntries,
          output_format: outputFormat,
          jpeg_quality: jpegQuality,
        }),
      });
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(payload.detail ?? "Generate thất bại.");
      }

      setResult(payload as GenerateResponse);
      setStatusMessage("Generate hoàn tất. Bạn có thể xem ảnh hoặc tải file ZIP.");
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : "Generate thất bại.");
    } finally {
      setIsGenerating(false);
    }
  }

  return (
    <main className="pageShell">
      <section className="heroCard">
        <p className="eyebrow">PSD → CSV → Batch Export</p>
        <h1>Chọn layer trong PSD, map với CSV và generate ảnh hàng loạt.</h1>
        <p className="heroCopy">
          MVP này parse trực tiếp PSD ở backend, hiển thị preview có thể click chọn
          layer, rồi export PNG hoặc JPG cho từng dòng dữ liệu.
        </p>
        <div className="statusRow">
          <div>
            <span className="statusLabel">Trạng thái</span>
            <strong>{statusMessage}</strong>
          </div>
          {project ? (
            <div className="projectMeta">
              <span>ID: {project.project_id}</span>
              <span>
                Canvas: {project.width} × {project.height}
              </span>
              <span>Layers: {project.layers.length}</span>
              <span>Rows: {project.csv.row_count || 0}</span>
            </div>
          ) : null}
        </div>
        {errorMessage ? <p className="errorBanner">{errorMessage}</p> : null}
      </section>

      <section className="toolGrid">
        <div className="stackColumn">
          <div className="panelCard">
            <div className="panelHeader">
              <div>
                <p className="panelEyebrow">Bước 1</p>
                <h2>Upload PSD</h2>
              </div>
              <span className="subtleText">Parse layer, bbox và preview</span>
            </div>
            <form className="uploadForm" onSubmit={handlePsdUpload}>
              <label className="fileField">
                <span>PSD file</span>
                <input
                  accept=".psd"
                  type="file"
                  onChange={(event) => handleFilePick(setPsdFile, event)}
                />
              </label>
              <button className="primaryButton" disabled={isUploadingPsd} type="submit">
                {isUploadingPsd ? "Đang xử lý..." : "Load PSD"}
              </button>
            </form>
          </div>

          <div className="panelCard previewCard">
            <div className="panelHeader">
              <div>
                <p className="panelEyebrow">PSD Preview</p>
                <h2>Click trực tiếp trên layer</h2>
              </div>
              <span className="subtleText">
                Bounding box lấy từ dữ liệu PSD, highlight theo layer đang chọn
              </span>
            </div>

            {project ? (
              <div
                className="previewStage"
                style={{
                  aspectRatio: `${project.width} / ${project.height}`,
                }}
              >
                <img
                  alt="PSD preview"
                  className="previewImage"
                  src={getAssetUrl(project.preview_url)}
                />
                {project.layers.map((layer) => {
                  const isSelected = layer.id === selectedLayerId;
                  const isMapped = Boolean(mappings[layer.id]?.column);
                  return (
                    <button
                      key={layer.id}
                      className={`layerHitbox ${isSelected ? "selected" : ""} ${
                        isMapped ? "mapped" : ""
                      }`}
                      style={{
                        left: `${(layer.bbox[0] / project.width) * 100}%`,
                        top: `${(layer.bbox[1] / project.height) * 100}%`,
                        width: `${(layer.bbox[2] / project.width) * 100}%`,
                        height: `${(layer.bbox[3] / project.height) * 100}%`,
                      }}
                      title={`${layer.path} (${formatLayerBadge(layer.type)})`}
                      type="button"
                      onClick={() => setSelectedLayerId(layer.id)}
                    >
                      <span>{layer.name}</span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <div className="emptyState">
                <strong>Chưa có preview.</strong>
                <span>Upload PSD để backend parse và render ảnh nền.</span>
              </div>
            )}
          </div>
        </div>

        <div className="sideColumn">
          <div className="panelCard">
            <div className="panelHeader">
              <div>
                <p className="panelEyebrow">Bước 2</p>
                <h2>Layer List</h2>
              </div>
            </div>
            <div className="layerList">
              {project?.layers.length ? (
                project.layers.map((layer) => {
                  const mapping = mappings[layer.id];
                  return (
                    <button
                      key={layer.id}
                      className={`layerListItem ${
                        layer.id === selectedLayerId ? "active" : ""
                      }`}
                      type="button"
                      onClick={() => setSelectedLayerId(layer.id)}
                    >
                      <div>
                        <strong>{layer.name}</strong>
                        <p>{layer.path}</p>
                      </div>
                      <div className="layerListMeta">
                        <span className={`typePill ${layer.type}`}>{formatLayerBadge(layer.type)}</span>
                        {mapping?.column ? <span className="mappedPill">{mapping.column}</span> : null}
                      </div>
                    </button>
                  );
                })
              ) : (
                <div className="emptyState compact">
                  <strong>Danh sách layer sẽ hiện ở đây.</strong>
                </div>
              )}
            </div>
          </div>

          <div className="panelCard">
            <div className="panelHeader">
              <div>
                <p className="panelEyebrow">Bước 3</p>
                <h2>Upload CSV</h2>
              </div>
              <span className="subtleText">Có thể upload thêm ZIP chứa ảnh asset</span>
            </div>
            <form className="uploadForm" onSubmit={handleCsvUpload}>
              <label className="fileField">
                <span>CSV file</span>
                <input
                  accept=".csv"
                  type="file"
                  onChange={(event) => handleFilePick(setCsvFile, event)}
                />
              </label>
              <label className="fileField">
                <span>Assets ZIP (tuỳ chọn)</span>
                <input
                  accept=".zip"
                  type="file"
                  onChange={(event) => handleFilePick(setAssetsZip, event)}
                />
              </label>
              <button
                className="secondaryButton"
                disabled={!project || isUploadingCsv}
                type="submit"
              >
                {isUploadingCsv ? "Đang xử lý..." : "Load CSV"}
              </button>
            </form>
          </div>
        </div>
      </section>

      <section className="mappingGrid">
        <div className="panelCard">
          <div className="panelHeader">
            <div>
              <p className="panelEyebrow">Bước 4</p>
              <h2>CSV Mapping Panel</h2>
            </div>
            <span className="subtleText">Map từng layer với cột dữ liệu</span>
          </div>

          {selectedLayer && hasCsv ? (
            <div className="selectedLayerCard">
              <div>
                <p className="selectedLabel">Layer đang chọn</p>
                <strong>{selectedLayer.name}</strong>
                <p>{selectedLayer.path}</p>
                <p className="bboxText">
                  bbox: {selectedLayer.bbox[0]}, {selectedLayer.bbox[1]},{" "}
                  {selectedLayer.bbox[2]}, {selectedLayer.bbox[3]}
                </p>
              </div>
              <label className="inlineField">
                <span>CSV column</span>
                <select
                  value={mappings[selectedLayer.id]?.column ?? ""}
                  onChange={(event) => updateMapping(selectedLayer, event.target.value)}
                >
                  <option value="">Chưa map</option>
                  {csvColumns.map((column) => (
                    <option key={column} value={column}>
                      {column}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          ) : (
            <div className="emptyState compact">
              <strong>Upload CSV rồi chọn một layer để map nhanh.</strong>
            </div>
          )}

          <div className="mappingTable">
            <div className="mappingTableHeader">
              <span>Layer</span>
              <span>Type</span>
              <span>CSV column</span>
            </div>
            {project?.layers.length ? (
              project.layers.map((layer) => (
                <div
                  key={layer.id}
                  className={`mappingRow ${layer.id === selectedLayerId ? "active" : ""}`}
                  onClick={() => setSelectedLayerId(layer.id)}
                >
                  <div>
                    <strong>{layer.name}</strong>
                    <p>{layer.path}</p>
                  </div>
                  <span className={`typePill ${layer.type}`}>{formatLayerBadge(layer.type)}</span>
                  <select
                    disabled={!hasCsv}
                    value={mappings[layer.id]?.column ?? ""}
                    onChange={(event) => updateMapping(layer, event.target.value)}
                  >
                    <option value="">Chưa map</option>
                    {csvColumns.map((column) => (
                      <option key={column} value={column}>
                        {column}
                      </option>
                    ))}
                  </select>
                </div>
              ))
            ) : (
              <div className="emptyState compact">
                <strong>Chưa có layer để map.</strong>
              </div>
            )}
          </div>
        </div>

        <div className="panelCard">
          <div className="panelHeader">
            <div>
              <p className="panelEyebrow">CSV Preview</p>
              <h2>Dữ liệu đầu vào</h2>
            </div>
            <span className="subtleText">
              {project?.csv.assets_loaded
                ? "Assets ZIP đã được nạp vào backend"
                : "Nếu CSV trỏ tới ảnh local, upload thêm ZIP assets"}
            </span>
          </div>
          {hasCsv && project ? (
            <div className="csvPreview">
              <div className="csvMeta">
                {csvColumns.map((column) => (
                  <span key={column} className="columnChip">
                    {column}
                  </span>
                ))}
              </div>
              <div className="sampleTable">
                <div className="sampleTableGrid header">
                  {csvColumns.map((column) => (
                    <strong key={column}>{column}</strong>
                  ))}
                </div>
                {sampleRows.map((row, index) => (
                  <div key={`${index}-${row[csvColumns[0]] ?? "row"}`} className="sampleTableGrid">
                    {csvColumns.map((column) => (
                      <span key={`${index}-${column}`}>{row[column]}</span>
                    ))}
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <div className="emptyState compact">
              <strong>Upload CSV để xem cột và sample data.</strong>
            </div>
          )}

          <div className="generateCard">
            <label className="inlineField">
              <span>Output format</span>
              <select
                value={outputFormat}
                onChange={(event) => setOutputFormat(event.target.value as "png" | "jpg")}
              >
                <option value="png">PNG</option>
                <option value="jpg">JPG</option>
              </select>
            </label>

            <label className="inlineField">
              <span>JPEG quality</span>
              <input
                max={100}
                min={1}
                type="number"
                value={jpegQuality}
                onChange={(event) => setJpegQuality(Number(event.target.value))}
              />
            </label>

            <button
              className="primaryButton fullWidth"
              disabled={!project || !hasCsv || !mappedEntries.length || isGenerating}
              type="button"
              onClick={handleGenerate}
            >
              {isGenerating ? "Đang generate..." : "Generate Batch"}
            </button>
          </div>
        </div>
      </section>

      <section className="panelCard">
        <div className="panelHeader">
          <div>
            <p className="panelEyebrow">Output</p>
            <h2>Kết quả generate</h2>
          </div>
          {result?.archive_url ? (
            <a className="downloadLink" href={getAssetUrl(result.archive_url)}>
              Tải ZIP
            </a>
          ) : null}
        </div>

        {result ? (
          <div className="resultWrap">
            <div className="resultSummary">
              <strong>{result.generated_count} ảnh đã generate</strong>
              {result.failed_rows.length ? (
                <span>{result.failed_rows.length} dòng bị lỗi</span>
              ) : (
                <span>Không có lỗi theo dòng dữ liệu</span>
              )}
            </div>

            {result.failed_rows.length ? (
              <div className="failureList">
                {result.failed_rows.map((failure) => (
                  <div key={`${failure.row_index}-${failure.reason}`} className="failureItem">
                    <strong>Row {failure.row_index}</strong>
                    <span>{failure.reason}</span>
                  </div>
                ))}
              </div>
            ) : null}

            <div className="outputGrid">
              {result.output_urls.map((url) => (
                <a
                  key={url}
                  className="outputCard"
                  href={getAssetUrl(url)}
                  rel="noreferrer"
                  target="_blank"
                >
                  <img alt="Generated output" src={getAssetUrl(url)} />
                  <span>{url.split("/").pop()}</span>
                </a>
              ))}
            </div>
          </div>
        ) : (
          <div className="emptyState compact">
            <strong>Kết quả generate sẽ hiện ở đây.</strong>
          </div>
        )}
      </section>
    </main>
  );
}
