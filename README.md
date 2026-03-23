# PSD Batch Generator

MVP đầy đủ cho flow:

1. Upload PSD
2. Hiển thị preview + danh sách layer
3. Upload CSV và map layer với cột dữ liệu
4. Generate hàng loạt PNG/JPG

## Stack

- Frontend: Next.js 16 + React 19
- Backend: FastAPI + `psd-tools` + `pandas` + `Pillow`
- Storage: file system cục bộ trong `backend/data/projects/<project_id>`

## Kiến trúc

```text
frontend (Next.js)
  -> backend API (FastAPI)
    -> PSD parser + CSV engine
      -> preview + batch outputs
```

### Backend hiện hỗ trợ

- Parse PSD để lấy layer leaf thuộc loại `text` và `image`
- Render preview PNG từ PSD
- Tự động chunked upload cho PSD lớn để tránh lỗi `413` trên GitHub Codespaces / `app.github.dev`
- Upload CSV và đọc cột/sample rows
- Upload ZIP assets để resolve ảnh trong CSV
- Generate batch ảnh bằng cách:
  - ẩn các layer được map khỏi bản composite nền
  - vẽ text mới vào bbox của text layer
  - fit ảnh mới vào bbox/mask alpha của image layer

## Cách chạy

### 1. Backend

```bash
cd backend
python3 -m pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

API sẽ chạy ở `http://localhost:8000`.

### 2. Frontend

```bash
cd frontend
cp .env.local.example .env.local
npm install
npm run dev
```

UI sẽ chạy ở `http://localhost:3000`.

Trong Codespaces, frontend mặc định proxy `/api` và `/static` qua cùng origin `:3000` sang backend nội bộ `127.0.0.1:8000`, để tránh lỗi xác thực `401` khi browser gọi trực tiếp sang forwarded port `:8000`.

## Flow sử dụng

1. Upload file `.psd`
2. Chọn layer trực tiếp trên preview hoặc trong layer list
3. Upload file `.csv`
4. Nếu CSV chứa tên file ảnh như `avatar1.png`, upload thêm ZIP assets chứa các file đó
5. Chọn cột CSV cho từng layer
6. Nhấn `Generate Batch`
7. Xem ảnh kết quả hoặc tải file ZIP

## Cấu trúc thư mục chính

```text
backend/
  app/
    main.py
    models.py
    psd_service.py
    storage.py
  requirements.txt

frontend/
  app/
    globals.css
    layout.tsx
    page.tsx
  package.json
```

## API chính

- `POST /api/projects`
  - upload PSD, trả về `project_id`, `preview_url`, `layers`
- `POST /api/projects/{project_id}/csv`
  - upload CSV và ZIP assets tùy chọn
- `POST /api/projects/{project_id}/generate`
  - gửi mappings + format để generate batch
- `GET /api/projects/{project_id}`
  - lấy lại manifest project
- `GET /health`

## Lưu ý hiện tại

- Text styling được lấy một phần từ PSD nếu `psd-tools` đọc được: font name, size, màu, canh lề. Đây là MVP nên chưa cover đầy đủ mọi hiệu ứng text của Photoshop.
- Image replacement đang fit theo bbox hoặc alpha mask của layer gốc. Vector mask/phức tạp có thể cần xử lý sâu hơn nếu bạn muốn fidelity rất cao.
- Dự án đang lưu file cục bộ, chưa có auth, queue hoặc storage cloud.

## Kiểm tra đã chạy

- `python3 -m compileall backend/app`
- `python3 - <<'PY' ... TestClient(app) ... PY`
- `cd frontend && npm run build`
