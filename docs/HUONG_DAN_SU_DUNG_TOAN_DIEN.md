# 📖 CẨM NANG HƯỚNG DẪN SỬ DỤNG TOÀN DIỆN — APP_VIDEO STUDIO (ALL-IN-ONE)

> [!NOTE]
> Tài liệu này là **Sổ tay Vận hành & Quản trị Hệ thống (SOP + SysAdmin Handbook)** cho toàn bộ nền tảng **App_Video Studio**: bao gồm cài đặt từ con số 0, quản trị Key/Token/Cookie/Proxy/Supabase, kiến trúc Google Drive `AI_WORKSPACE` tinh gọn, quy trình Reup Douyin/Bilibili V5, Threads Studio & Nhà máy Nội dung, đẩy Drive trọn gói hàng loạt và AutoPub đăng đa kênh.

---

## 📑 Mục lục Nhanh

- [Chương 1 — Tổng quan Kiến trúc Hệ sinh thái Toàn diện](#chương-1--tổng-quan-kiến-trúc-hệ-sinh-thái-toàn-diện)
- [Chương 2 — Cài đặt Môi trường từ Con số 0 (Local & Remote Web)](#chương-2--cài-đặt-môi-trường-từ-con-số-0)
- [Chương 3 — Quản trị Toàn bộ Key, Token, Supabase, Proxy & Cookie](#chương-3--quản-trị-toàn-bộ-key-token-supabase-proxy--cookie)
- [Chương 4 — Kiến trúc Google Drive AI_WORKSPACE Tinh gọn & Tài nguyên Dùng chung](#chương-4--kiến-trúc-google-drive-ai_workspace-tinh-gọn--tài-nguyên-dùng-chung)
- [Chương 5 — Luồng 2 (Chủ lực): Reup Video Douyin / Bilibili từ A đến Z](#chương-5--luồng-2-chủ-lực-reup-video-douyin--bilibili-từ-a-đến-z)
- [Chương 6 — Luồng 1: Threads Studio, Market Intelligence & Content Factory](#chương-6--luồng-1-threads-studio-market-intelligence--content-factory)
- [Chương 7 — Quản trị Kho Thành Phẩm, Đẩy Drive Trọn Gói & Chống Trùng 3 Lớp](#chương-7--quản-trị-kho-thành-phẩm-đẩy-drive-trọn-gói--chống-trùng-3-lớp)
- [Chương 8 — Luồng 3: AutoPub Đa Kênh, Stock Runway & Lịch Nhỏ Giọt](#chương-8--luồng-3-autopub-đa-kênh-stock-runway--lịch-nhỏ-giọt)
- [Chương 9 — Quy trình Vận hành Thực chiến Hàng Ngày (Daily SOP)](#chương-9--quy-trình-vận-hành-thực-chiến-hàng-ngày-daily-sop)
- [Chương 10 — Cẩm nang Xử lý Sự cố Thường gặp (Troubleshooting A–Z)](#chương-10--cẩm-nang-xử-lý-sự-cố-thường-gặp-troubleshooting-az)

---

## Chương 1 — Tổng quan Kiến trúc Hệ sinh thái Toàn diện

### 1.1 Sơ đồ Liên kết 6 Thành phần Hệ thống

```mermaid
flowchart TB
  Muse["Muse AI Crawler<br/>(Chrome / Cloud)"] -->|"01_Market_Data JSON"| Worker["Cloudflare Worker<br/>(app-video-scheduler)"]
  Muse -->|"Creator JSON v1.1"| ReupHub["App_Video Local Studio<br/>(Flask UI :5000 + FFmpeg)"]
  Worker -->|"Market Sync"| ReupHub
  Supabase["Supabase Cloud Vault<br/>(Keys / Proxies / Profiles / Settings)"] <-->|"Tự đồng bộ 2 chiều"| ReupHub
  ReupHub -->|"1. Render + OCR + TTS + Watermark"| LocalPC["Kho Thành Phẩm PC<br/>(output/final/reup|threads)"]
  LocalPC -->|"2. Video DONE -> Push Bundle (4 files)"| Drive["Google Drive AI_WORKSPACE<br/>(06_Approved / 07_Published / 08 / 09)"]
  ReupHub <-->|"OAuth / Đăng bài / Lịch nhỏ giọt"| AutoPub["AutoPub Backend (Railway)<br/>(Postgres + Redis + BullMQ)"]
  AutoPub -->|"Publish"| Social["Facebook · Threads · TikTok · YouTube"]
```

### 1.2 Nguyên tắc Cốt lõi của Kiến trúc Mới
1. **Local PC là nơi sản xuất, lọc và duyệt**: Nháp, biên tập câu thoại, chỉnh khung che OCR, thử giọng/nhạc và kiểm duyệt đều chạy ở PC — **không đẩy file rác hoặc bản đang dở lên Drive**.
2. **Google Drive (`AI_WORKSPACE`) chỉ chứa đồ "sạch & sẵn sàng"**: Chỉ video **DONE** mới đẩy lên **`06_Approved`** (trọn gói 4 file/thư mục gồm `*.mp4`, `thumbnail.jpg`, `caption.txt`, `meta.json`). Đăng xong chuyển tức thì folder sang **`07_Published`**.
3. **1 Profile = 1 Bộ Cấu hình & Kho Độc lập**: Mỗi Page/Kênh (vd: *Hay Ho Mỗi Ngày*, *Sắm Đồ Mới*...) có giọng đọc, tốc độ, tone AI, nhạc nền BGM, watermark/logo tròn và kho thành phẩm tách riêng hoàn toàn.

### 1.3 Bản đồ 13 Tab Giao diện Chính (`app_ui.py`)

| Nhóm | Tên Tab trên UI | ID Tab | Công dụng chính |
|---|---|---|---|
| **Tổng Quan** | **Dashboard** | `dashboard` | Theo dõi tổng số video Threads/Reup, task đang chạy ngầm, trạng thái AutoPub & Drive. |
| **Tổng Quan** | **Insights & Hiệu Suất** | `insights` | Đo Views/Reach/ER%/Watch Time đa kênh (Facebook Pages & Reels, Threads, YouTube), cảnh báo tụt reach, gợi ý khung giờ vàng UTC+7 & xuất `08_Analytics/insights_snapshot.json`. |
| **Luồng 1 · Threads** | **Market Intelligence** | `market` | Nhận báo cáo xu hướng từ Muse/Cloudflare Worker, lọc bài Threads hot, tạo yêu cầu crawl. |
| **Luồng 1 · Threads** | **Sản xuất Threads** | `studio` | Tạo video Threads 60 FPS từ chủ đề hoặc bài Market (Sandwich ASMR/Gameplay + Cutaway Meme). |
| **Luồng 1 · Threads** | **Viết & Đăng Bài Threads** | `threads_writer` | Content Factory Human-in-the-loop: Bắt trend -> AI viết nháp chữ + ảnh -> Người duyệt/học giọng -> Đăng Threads. |
| **Luồng 1 · Threads** | **Giám sát & Kho Threads** | `pipeline` | Tiến trình render 6 bước Realtime, Hàng đợi đa luồng Threads & Kho Thành Phẩm Threads theo Profile. |
| **Luồng 1 · Threads** | **Cài đặt Threads** | `config` | Thiết lập AI Director, giọng đọc, nền gameplay, logo/watermark kênh cho luồng Threads. |
| **Luồng 2 · Reup** | **Tạo Job & Crawl Nguồn** | `reup` | Smart Reup Hub: Import JSON Muse vào đúng Profile Page, dán link Video/Creator, lọc Kho Video Creator. |
| **Luồng 2 · Reup** | **Biên tập & Hàng đợi Reup** | `reup_editor` | Hàng đợi đa luồng (1–3 luồng), biên tập từng câu thoại/OCR/Meme, thao tác hàng loạt & Kho Thành Phẩm Reup. |
| **Luồng 2 · Reup** | **Cài đặt Reup Studio** | `reup_settings` | Cấu hình độc lập từng Profile (Voice, BGM Drive, Che sub OCR, Sub 1 dòng TTS, Thumbnail, Logo tròn/Watermark). |
| **Luồng 3 · Đăng bài** | **Account Pool & Đăng Đa Kênh** | `autopub` | Hợp nhất 9 sub-tab: Tổng quan, Soạn & Đăng bài, Account Pool, Kho Nội dung, Media, Lịch đăng, BullMQ, Lịch sử, OAuth/DB. |
| **Hệ Thống** | **Member Tool & Cookie Crawl** | `accounts` | Nạp/kiểm tra Cookie Douyin, Bilibili, TikTok, Facebook; mở Chrome đăng nhập tự lấy cookie sạch. |
| **Hệ Thống** | **API Keys, Proxy & Workers** | `system` | Đăng nhập tài khoản kéo toàn bộ Key từ Supabase Cloud, quản lý Gemini Key Pool, Proxy Pool, Cloudflare Worker Token. |

---

## Chương 2 — Cài đặt Môi trường từ Con số 0

### 2.1 Yêu cầu Hệ thống (Windows)
- **Hệ điều hành**: Windows 10 / 11 (64-bit).
- **Python**: Python `3.11` – `3.14` (trong workspace hiện tại đang dùng `C:\Python314\python.exe`).
- **Node.js**: Khuyến nghị `v18+` (cần cho kiểm tra JS/cài đặt công cụ phụ trợ).
- **FFmpeg**: Thư viện `imageio-ffmpeg>=0.5.0` tự tải binary FFmpeg nội bộ — **không bắt buộc cài thủ công vào `PATH`** (tuy nhiên vẫn ưu tiên FFmpeg có hỗ trợ `libass` để đốt phụ đề ASS & `frosted_white`).
- **Playwright Chromium**: Dùng để xác thực link Douyin/Bilibili và mở Chrome lấy Cookie.

### 2.2 Các Bước Cài đặt Lần Đầu (PowerShell)

```powershell
# 1. Di chuyển vào thư mục dự án
cd "D:\Tool MMO\CrawlVIDEO_ALLIN1\App_Video"

# 2. Cài toàn bộ thư viện Python từ requirements.txt
C:\Python314\python.exe -m pip install -r requirements.txt

# 3. Cài thêm các package mạng/Supabase/Excel nếu máy mới hoàn toàn
C:\Python314\python.exe -m pip install requests python-dotenv playwright beautifulsoup4

# 4. Cài trình duyệt Chromium cho Playwright (bắt buộc cho Douyin/Bilibili)
C:\Python314\python.exe -m playwright install chromium

# 5. Tạo file .env từ mẫu (nếu chưa dùng chế độ kéo từ Supabase)
Copy-Item .env.example .env

# 6. Khởi động Web Studio
C:\Python314\python.exe app_ui.py
```

Sau khi chạy xong, mở trình duyệt tại: **`http://127.0.0.1:5000`**.

> [!TIP]
> **Không nên mở 2 bản `app_ui.py` chạy song song trên cùng 1 cổng `5000`**. Nếu đổi code hoặc kéo `git pull`, hãy bấm `Ctrl + C` ở terminal đang chạy rồi khởi động lại `C:\Python314\python.exe app_ui.py`.

### 2.3 Dùng Giao diện Từ xa (Vercel Static UI) & Vai trò của Cloudflare Tunnel
- **Giao diện tĩnh (`web/index.html`)**: Được xuất tự động từ `app_ui.py` bằng lệnh:
  ```powershell
  C:\Python314\python.exe scripts\export_vercel_web.py
  ```
- **Khi chạy trực tiếp trên máy cá nhân**: Chỉ cần mở `http://127.0.0.1:5000`, **không cần Cloudflare Tunnel**.
- **Khi mở link Vercel ở máy khác để điều khiển máy ở nhà**: Trên bản Vercel, tab `AutoPub` / `Supabase` kết nối thẳng tới Cloud (Railway & Supabase) hoàn toàn miễn phí; chỉ khi bạn cần máy Vercel ra lệnh render FFmpeg tại PC ở nhà thì mới cần trỏ `Studio Backend URL` qua `cloudflared tunnel --url http://127.0.0.1:5000`.

---

## Chương 3 — Quản trị Toàn bộ Key, Token, Supabase, Proxy & Cookie

### 3.1 Cách Nhanh Nhất: Đăng nhập 1 Lần Kéo Trọn Bộ Key từ Supabase Cloud Vault
Để thành viên mới **không cần xin file `.env` hay copy tay từng key**, hệ thống hỗ trợ cơ chế Cloud Vault (`src/supabase_store.py`):

1. Mở tab **`Hệ Thống -> API Keys, Proxy & Workers`** (`system`).
2. Cuộn tới khung **Supabase Cloud Storage & Tài khoản**.
3. Nhập Email + Mật khẩu tài khoản AutoPub do Admin cấp -> bấm **Đăng nhập**.
4. Tool sẽ tự động lấy thông tin kết nối workspace và kéo thẳng toàn bộ:
   - Pool **Gemini API Keys**
   - Pool **Proxy**
   - **Cookie Nền tảng** (`Douyin`, `Bilibili`, `TikTok`, `Facebook`)
   - Toàn bộ cấu hình **Reup Settings theo từng Profile** và **Cài đặt Threads** về sử dụng an toàn.

---

### 3.2 Bảng Tra cứu Đầy đủ Các Biến Môi trường (`.env`)

#### A. Nhóm Bắt buộc để Chạy Engine Sản xuất Video

| Biến | Vai trò | Lấy ở đâu / Ví dụ |
|---|---|---|
| `GEMINI_API_KEY` | Dịch thoại Trung->Việt, AI OCR Vision, sinh kịch bản Threads, viết SEO Title/Hashtag | [Google AI Studio](https://aistudio.google.com/apikey) (`AIza...`). *Có thể thêm nhiều key vào DB ngay trên UI để tự xoay vòng.* |
| `AUTOPUB_API_URL` | Endpoint backend AutoPub (đăng bài, OAuth Facebook/YouTube/Threads/TikTok, Google Drive Token) | URL Railway deployment, kết thúc bằng `/api` (vd: `https://appvideomine-production.up.railway.app/api`). |
| `DRIVE_WORKSPACE_FOLDER_ID` | ID thư mục gốc `AI_WORKSPACE` trên Google Drive | `1F5m2t3uPxSlicE8PQW70xjf7FSC6345g` (nhân bản nếu dùng Drive riêng). |
| `MARKET_DATA_SUBFOLDER` | Tên thư mục con chứa báo cáo Market trên Drive | Mặc định `01_Market_Data`. |
| `MARKET_SYNC_INTERVAL_SEC` | Chu kỳ tự đồng bộ Market Data (giây) | Mặc định `300`. |

#### B. Nhóm Cloudflare Worker & Multi-Device Onboarding

| Biến | Vai trò | Ghi chú |
|---|---|---|
| `CLOUDFLARE_WORKER_URL` | Gateway đọc dữ liệu Market/Creator từ Drive | Mặc định `https://app-video-scheduler.doctortphat.workers.dev`. |
| `CLOUDFLARE_APP_TOKEN` / `APP_VIDEO_API_TOKEN` | Token gốc của Admin để cấp/thu hồi token riêng cho từng thành viên | **Không chia sẻ token admin cho member**. Dùng UI **`Credential thành viên`** để cấp token riêng lưu vào Windows Credential Manager. |
| `CLOUDFLARE_CLIENT_ID` | Định danh máy client khi gọi Worker | Có thể để trống (tự sinh theo máy) hoặc đặt vd: `app-video-desktop`. |

#### C. Nhóm Supabase Cloud & Remote Control

| Biến | Vai trò |
|---|---|
| `RAILWAY_BOOTSTRAP_URL` | URL AutoPub gốc (không có `/api`) để app tự kéo cấu hình Supabase & tài khoản lúc đăng nhập. |
| `SUPABASE_WORKSPACE` | Mã định danh workspace theo User ID (vd: `user_<uuid>`). |
| `STUDIO_API_TOKEN` | Bearer token bảo vệ API Studio khi kết nối từ xa qua Cloudflare Tunnel / Vercel. |

#### D. Nhóm OAuth Kết nối Mạng Xã Hội (Cấu hình trên AutoPub Railway Backend / `.env.example`)

| Nền tảng | Biến bắt buộc | Redirect URI chuẩn | Quyền (Scopes) tối thiểu |
|---|---|---|---|
| **Facebook Pages** | `META_APP_ID`, `META_APP_SECRET`, `META_API_VERSION=v21.0` | `<BACKEND>/api/social-accounts/facebook/callback` | `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`, `read_insights` |
| **Google / YouTube & Drive** | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | `<BACKEND>/api/social-accounts/youtube/callback` & Google Drive callback trên AutoPub | `youtube.upload`, `youtube.readonly`, `userinfo.profile`, **`drive.file` / `drive`** (bắt buộc để không bị 403 khi đẩy video lên `AI_WORKSPACE`) |
| **Meta Threads** | `THREADS_APP_ID`, `THREADS_APP_SECRET` | `<BACKEND>/api/social-accounts/threads/callback` | `threads_basic`, `threads_content_publish`, `threads_manage_insights` |
| **TikTok** | `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET` | `<BACKEND>/api/social-accounts/tiktok/callback` | `user.info.basic`, `video.upload`, `video.publish` |

> [!WARNING]
> **Nhớ sửa Callback URL mỗi khi đổi domain deploy!** Nếu vừa đổi URL Railway hoặc localhost, phải cập nhật lại đúng **Authorized Redirect URIs** trong Meta Developers / Google Cloud Console / TikTok Portal và cập nhật biến môi trường trên Railway.

---

### 3.3 Quản trị Gemini Key Pool & Proxy Pool
- **Gemini Key Pool**: Vào `Hệ Thống -> API Keys, Proxy & Workers -> Quản lý Gemini API Keys` -> dán nhiều key AIza khác nhau. Nếu 1 key bị `429 RESOURCE_EXHAUSTED`, engine tự xoay sang key tiếp theo.
- **Proxy Pool**:
  - Hỗ trợ định dạng `http://user:pass@ip:port` hoặc `socks5://user:pass@ip:port`.
  - Nhấn **`Test`** để kiểm tra độ sống trước khi **`+ Thêm`**.
  - Proxy được dùng cho cả **luồng Crawl/TTS/Tìm ảnh** (`src/proxy_manager.py`) lẫn **gắn Proxy theo cụm tài khoản AutoPub** để tránh checkpoint/khóa khi nuôi nhiều Page.

### 3.4 Quản trị Cookie Nền tảng (`Douyin / Bilibili / TikTok / Facebook`)
Khi tải video Douyin gặp lỗi `blocked_authorized_source` hoặc `403 Forbidden`:
1. Vào **`Hệ Thống -> Member Tool & Cookie Crawl`** (hoặc bấm `🍪 Cookie nền tảng` ngay trên tab `Tạo Job & Crawl Nguồn`).
2. **Cách khuyến nghị**: Bấm **`🌐 Mở Chrome đăng nhập Douyin`** (hoặc Bilibili). Một cửa sổ Chrome thật hiện ra -> bạn đăng nhập / giải captcha (nếu nền tảng yêu cầu) -> tool tự trích xuất cookie chuẩn lưu vào DB.
3. **Cách dán thủ công**: Nếu dán cookie xuất từ Cookie-Editor (`JSON`), Netscape `.txt`, hoặc chuỗi `a=b; c=d`:
   - Bấm **`🗑️ Xóa cookie cũ`** trước khi dán bộ cookie mới để loại bỏ triệt để token hết hạn.
   - Bấm **`💾 Lưu Cookie Nền tảng`** và kiểm tra thẻ trạng thái chuyển sang **`✅ Đã có Cookie`**. Hệ thống có cơ chế tự phát hiện cookie giả (`⚠️ Cookie lỗi / giả`) và chặn chạy lãng phí.

---

## Chương 4 — Kiến trúc Google Drive `AI_WORKSPACE` Tinh gọn & Tài nguyên Dùng chung

### 4.1 Cấu trúc Cây Thư mục Chuẩn trên `AI_WORKSPACE`
Thư mục gốc `AI_WORKSPACE` ([`1F5m2t3uPxSlicE8PQW70xjf7FSC6345g`](https://drive.google.com/drive/folders/1F5m2t3uPxSlicE8PQW70xjf7FSC6345g)) được quy hoạch gọn gàng chỉ giữ đúng các thư mục có nhiệm vụ rõ ràng:

```text
AI_WORKSPACE (1F5m2t3uPxSlicE8PQW70xjf7FSC6345g)
├── 01_Market_Data/                       # [INPUT] Báo cáo thị trường & bài Threads từ Muse/Worker
├── 06_Approved/                          # [OUTPUT SẴN SÀNG ĐĂNG] Video DONE đẩy từ Studio PC
│   ├── Reup/
│   │   └── <Tên Profile>/                # Vd: Hay Ho Mỗi Ngày, Sắm Đồ Mới...
│   │       └── <YYYY-MM-DD_HHhMM_slug>/  # MỖI VIDEO 1 THƯ MỤC ĐỘC LẬP (Bundle 4 files):
│   │           ├── <tên_video>.mp4       # Video thành phẩm 1080x1920
│   │           ├── thumbnail.jpg         # Ảnh bìa (Yellow Pill / Frame)
│   │           ├── caption.txt           # Caption + Hashtag đầy đủ
│   │           └── meta.json             # Manifest chuẩn JSON cho Muse đọc lấy đăng
│   └── Threads/
│       └── <Tên Profile>/
│           └── <tên_video_folder>/       # Đủ 4 file tương tự
├── 07_Published/                         # [LƯU TRỮ ĐÃ ĐĂNG] Chuyển folder từ 06 -> 07 (< 1s, 0 up lại)
├── 08_Analytics/                         # workspace_inventory_snapshot.json & insights_snapshot.json (Runway, Tồn kho, Views/Reach/Khung giờ vàng)
├── 09_Page_Profiles/                     # profiles_registry.json (Profile + Settings sạch cho Muse, đã lọc mật khẩu/cookie)
└── Creator_Crawler/                      # [TÀI NGUYÊN & NGUỒN CRAWL]
    ├── Background_Library/               # Kho video nền (1EQRLENRmDnEZvpBH-wUnvXG-WKgJ2Bk4)
    ├── Meme_Library/                     # Kho Meme GIF/MP4 (1-IVf-pMDR2vUjNGDPGTZvi2qzg-GN4tC)
    ├── Music_Library/                    # Kho nhạc nền BGM live (1Uuv6Mw_-7FvVzeS5pd1rpUALPHIHiddH)
    ├── Douyin/ · Bilibili/ · Threads/    # Dữ liệu crawl lưu trữ
```

> [!IMPORTANT]
> **Không còn thư mục rác/nháp trên Drive!** Toàn bộ bản nháp, chờ duyệt, chỉnh sửa đều thực hiện ở local PC. Chỉ bài **DONE** mới lên `06_Approved`.

### 4.2 Kết nối Google Drive Đủ Quyền Ghi (Tránh lỗi 403 `Insufficient Permission`)
Nếu gặp lỗi `Google Drive init upload failed (403): insufficientPermissions`:
1. Mở tab **`AutoPub Studio`** (`autopub`).
2. Bấm nút **`Drive OK`** ở góc trên bên phải để **ngắt kết nối Google Drive** cũ.
3. Bấm **`Kết nối Drive`** để cấp quyền lại, nhớ **tick chọn đầy đủ quyền quản lý tệp Google Drive** trên màn hình Google OAuth Consent.
4. Quay lại Kho Thành Phẩm bấm **`☁️ Đẩy Drive (N)`** để đẩy bù toàn bộ video chưa lên Drive trong 1 lượt.

### 4.3 Đồng bộ Nhạc nền (BGM), Meme & Background từ Drive
- **Nhạc nền BGM (`Music_Library`)**: Hệ thống lấy trực tiếp danh sách file `.m4a` / `.mp3` thực tế trong thư mục `Music_Library` làm nguồn sự thật (`live_synced = True`), tự động loại bỏ bài đã xóa khỏi Drive và làm sạch tên hiển thị (loại bỏ tiền tố rác từ tool tải YouTube).
- **Cách cập nhật khi bạn thêm/xóa nhạc hoặc meme trên Drive**:
  - Vào **`Cài đặt Reup Studio -> Mục 2. Âm thanh 3 kênh & BGM -> bấm 🔄 Đồng bộ Drive`** (hoặc nút **`🔄 Đồng bộ Meme/BG`** tương ứng).
  - Tool tải nhạc on-demand khi bạn bấm **`🎵 Nghe thử`** hoặc khi render video.

---

## Chương 5 — Luồng 2 (Chủ lực): Reup Video Douyin / Bilibili từ A đến Z

Đây là quy trình chuẩn 4 bước khép kín để sản xuất video Reup chuẩn cho nhiều Page cùng lúc mà **không bị trùng lặp cài đặt giữa các Page**.

### Bước 1: Tạo & Thiết lập Riêng cho Từng Profile / Page
1. Mở **`Biên tập & Hàng đợi Reup`** -> cuộn xuống **`Kho Thành Phẩm Reup theo Profile`** -> bấm **`+ Tạo Profile Reup`**.
2. Điền **Tên Profile** (vd: *Hay Ho Mỗi Ngày*), **Số bài đăng/ngày** (vd: `2`), **Khung giờ vàng** (`09:00, 18:00`), và **tick chọn các Page/Kênh đích** thuộc Profile đó (Facebook Page, YouTube, TikTok, Threads).
3. Chuyển sang tab **`Cài đặt Reup Studio`** (`reup_settings`):
   - Trên thanh **`🎯 Đang cài đặt cho Profile`**, chọn đúng tên Profile vừa tạo (hoặc bấm `📋 Áp dụng` để copy cấu hình từ `Global` sang rồi chỉnh lại).
   - Sau khi chỉnh xong, bấm **`💾 Lưu Cho Profile: <Tên Profile>`**. Kể từ đây Profile này mang dấu chấm xanh độc lập (lưu tại `data/reup_profile_settings.json`) — khi bấm Reup cho Profile nào, hệ thống **luôn áp dụng đúng cài đặt riêng của Profile đó**.

### Bước 2: Tinh chỉnh Bộ Thông số Chuẩn trong `Cài đặt Reup Studio`

| Mục | Thông số quan trọng | Khuyến nghị tối ưu |
|---|---|---|
| **1. Giọng & Dịch** | **Giọng mặc định** | Chọn CapCut TTS hoặc VieNeu-TTS, bấm **`🔊 Nghe thử`** để kiểm âm thực tế trước khi lưu. |
| | **Tốc độ nói & Auto-fit** | Để `+15%`, bật **`Tự động co tốc độ TTS khớp thời lượng câu gốc (max 1.35x)`** để giọng đọc không bị trễ nhịp hình. |
| | **Tone dịch AI & Ghi chú** | Chọn `🔥 Gen Z Việt Nam (Thoát ý, lách tục mượt)` hoặc theo ngách; có thể mở trình chỉnh sửa JSON để sửa Prompt Persona/Từ điển mà không sửa code. |
| **2. Âm thanh 3 kênh** | `Tiếng gốc` / `Giọng TTS` / `BGM` | Tham khảo: Tiếng gốc `0.25–0.40` (giữ tiếng động hiện trường/SFX gốc), TTS `1.0`, BGM `0.10–0.25`. Bấm **`🎵 Nghe thử`** / **`🔀 Bài khác`** để chọn đúng nhạc Drive hợp vibe. |
| **3. Che Sub, Sub Mới & Bìa** | **Chế độ che sub cũ** | **`⬜ Mờ trắng mịn (Frosted White)`** (khuyên dùng — tạo lớp sương trắng dịu mắt, giữ thẩm mỹ) hoặc `Mờ mềm giữ màu gốc (Feathered Blur)`. |
| | **Xác định vị trí chữ & Cao tối đa OCR** | **`🤖 Tự động AI OCR`** + **`Tự động (Gemini Vision + EasyOCR)`** + **`Quét 1 lần che cố định dải sub`**. Giới hạn **`Cao tối đa OCR`** mặc định `11.5%` giúp OCR **chỉ che đúng dải sub ngang bên dưới**, tự bỏ qua chữ dọc trang trí to trên thân hình. Với kênh luôn đặt sub ở 1 chỗ cố định 100%, bạn có thể chuyển sang `Thủ công` và bấm `💾 Lưu cho Profile`. |
| | **Kiểu Sub Việt & Vị trí** | Chọn **`⚡ 1 dòng — TTS đọc tới đâu hiện tới đó`** (`progressive_1line`, căn giữa) để khớp nhịp nói tự nhiên, không bị tràn chữ. Vị trí để **`✨ Tự động (Dọc đè khung mờ / Ngang dưới video)`**. |
| | **Tiêu đề vàng trên đầu & Ảnh bìa** | Để Tiêu đề vàng **Tắt** (`off`) cho khung hình sạch sẽ; **Ảnh bìa** dùng **`yellow_pill`** (tự cắt frame đẹp nhất + gắn nhãn vàng chữ đen nổi bật). |
| **4. Anti-Reup & Meme** | `Khung hình`, `Zoom`, `Meme`, `CTA` | Video ngang tự động đặt vào khung **9:16 Nền mờ** (`blur_bg`), Zoom chống quét `102%–105%`. Bật Meme / Voice CTA tùy kênh. |
| **5. Watermark Kênh** | **Logo tròn & Chữ mờ giữa màn hình** | Bật **`Tự động lấy Tên Kênh & Logo từ Database`**, bật **`Bo tròn Logo kênh`** và bật **`Hiện thêm chữ mờ giữa màn hình`** (`18%–25%` opacity) để chống reup chéo. |

### Bước 3: Nạp Nguồn Video bằng JSON từ Muse (hoặc Dán Link Trực tiếp)
Mở tab **`Tạo Job & Crawl Nguồn`** (`reup`):

1. **Cách 1 (Ổn định nhất): Import File JSON từ Muse**
   - Ở khung **`📤 Nhập JSON gắn cho Profile Page`**, chọn đúng **Profile Page đích** (vd: *Hay Ho Mỗi Ngày*).
   - Bấm **`Import JSON vào Page này`** và chọn file `.json` do Muse xuất ra.
   - Toàn bộ video hợp lệ trong file sẽ tự gắn vào đúng Profile đó, loại bỏ note/ảnh không phải video và tính trạng thái lọc ngay.
2. **Cách 2: Dán Link Trực tiếp vào Hộp Thông minh**
   - Dán **1 hoặc nhiều link Video Douyin / Bilibili / TikTok** (mỗi dòng 1 link) -> bấm **`Chạy Reup Tự Động`** (tạo xong render luôn) hoặc **`Tạo Job & Biên Tập Từng Câu`** (dừng lại bước `Chờ biên tập` để bạn sửa từng câu).
   - Hoặc dán **1 link Kênh Creator** -> bấm **`Crawl Kênh & Lưu Kho`**.

#### Mẫu JSON Schema v1.1 Chuẩn để Import từ Muse
*(Đã kiểm chuẩn theo bộ parser tại [src/creator_reup/parser.py](file:///d:/Tool%20MMO/CrawlVIDEO_ALLIN1/App_Video/src/creator_reup/parser.py))*

```json
{
  "schema_version": "1.1",
  "platform": "douyin",
  "request_id": "req_20261211_hayho_01",
  "crawl_id": "ccrawl_20261211_hayho_01",
  "creator": {
    "creator_id": "MS4wLjABAAAA_EXAMPLE_SEC_UID",
    "creator_name": "江能能",
    "profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_EXAMPLE_SEC_UID",
    "followers_display": "125.4万",
    "followers": 1254000
  },
  "crawl": {
    "crawled_at": "2026-12-11T04:00:00Z",
    "method": "douyin_web_ui",
    "stop_reason": "target_reached"
  },
  "stats": {
    "target_count": 20,
    "listed_count": 20,
    "qualified_count": 20,
    "stop_reason": "target_reached"
  },
  "items": [
    {
      "creator_id": "MS4wLjABAAAA_EXAMPLE_SEC_UID",
      "video_id": "7400000000000000001",
      "content_type": "video",
      "video_url": "https://www.douyin.com/video/7400000000000000001",
      "title": "Mẹo vệ sinh máy giặt cực sạch tại nhà",
      "likes": 2095,
      "likes_display": "2095",
      "duration_seconds": 62,
      "published_at": "2026-12-08T10:30:00Z"
    }
  ]
}
```

### Bước 4: Lọc Video Đạt Chuẩn & Bắn Sang Hàng Đợi Sản Xuất
Trong **`Kho Video Creator`** (tầng dưới của tab `reup`):
1. Dùng thanh lọc 2 hàng: Chọn **Lượt Crawl**, **Profile đích**, **Nền tảng**, **Trạng thái lọc**, **`Chưa Reup`** (`dedup_status=new`), đặt **Top Likes**, **Min Likes** (vd: `1000`), **Thời lượng** (vd: `30–90s`).
2. Tick các video ưng ý (hoặc bấm `Chọn trang này`) -> chọn số luồng render (`2 luồng (Khuyên dùng)`) -> bấm **`🚀 Reup Đã Chọn (N)`**.

> [!TIP]
> Nếu video báo `Đã lọc / Quá hạn` nhưng bạn vẫn thích nội dung đó, cứ bấm **`Duyệt`** (chuyển sang `approved`) — hệ thống vẫn cho phép bấm **`Reup`** bình thường (tự bật `bypass_filter`).

### Bước 5: Biên tập Chi tiết, Sửa Lỗi Tại Chỗ & Render (Tab `reup_editor`)
Chuyển sang tab **`Biên tập & Hàng đợi Reup`**:
- **Cột Trái (`Hàng đợi Job Reup`)**:
  - Lọc theo `Tất cả | Đang chạy | Chờ biên tập | Hoàn thành | Lỗi`.
  - **Chọn hàng loạt**: Tick checkbox trên từng thẻ (hoặc **`Chọn tất cả`**) để dùng bộ 3 nút hàng loạt:
    - **`🔄 Chạy lại (N)`**: Chạy lại **đúng `job_id` đó tại chỗ — TUYỆT ĐỐI KHÔNG tạo thêm Job trùng lặp**. Tự động tải lại nếu lỗi từ bước đầu, hoặc render lại từ TTS nếu đã có source.
    - **`☁️ Drive (N)`**: Đẩy thẳng các Job `Hoàn thành` đã chọn lên `06_Approved` trên Google Drive.
    - **`🗑️ Xóa (N)`**: Dọn các job thừa/hỏng khỏi hàng đợi.
- **Cột Phải (Trình Biên tập Khớp Pixel FFmpeg)**:
  - **Preview Frame 9:16**: Chọn **`🤖 AI OCR`** + bấm `🔍 Quét AI OCR phát hiện chữ ngay`, HOẶC chuyển **`✋ Thủ công`** để kéo/resize hộp che 8 tay nắm -> bấm `💾 Lưu cho Profile` nếu muốn nhớ cố định vị trí sub cho Page đó.
  - Tinh chỉnh 4 ô số ngay dưới Preview: **`Che Y`** (mép trên vùng che), **`Cao H`** (độ cao vùng che), **`Cỡ Sub`** (px), **`Sub Y`** (vị trí phụ đề Việt).
  - Sửa trực tiếp từng câu thoại bên phải, thêm/sửa Meme ở timestamp cụ thể, hoặc bấm `✨ AI Tạo Title & Hashtag`.
  - **Phân biệt 2 nút Render cho video đang mở**:
    - **`🎬 Lưu & Render Từ TTS`**: Dùng lại video gốc đang có + kịch bản bạn vừa sửa/tọa độ `Che Y / Cao H / Sub Y` mới -> xuất MP4 rất nhanh (kể cả với video đã `Hoàn thành`).
    - **`🔁 Tạo lại từ đầu`**: Chạy lại toàn bộ từ tải video -> AI OCR -> AI dịch mới -> TTS -> FFmpeg bằng cấu hình Profile hiện tại (dùng khi bạn vừa đổi Voice/Tone/BGM ở `Cài đặt Reup Studio` và muốn áp lại cho video cũ).

---

## Chương 6 — Luồng 1: Threads Studio, Market Intelligence & Content Factory

### 6.1 Market Intelligence (`market`)
- Hệ thống tự đồng bộ JSON phân tích từ `01_Market_Data` (qua Cloudflare Worker Gateway).
- Lọc nhanh theo nền tảng (`Threads`, `TikTok`, `Shopee`), cấp độ hot (`Very Hot`, `Hot`), ý định mua hàng / gắn affiliate (`affiliate_only`).
- Từ 1 bài viết đạt chuẩn, bấm chuyển thẳng sang **Sản xuất Threads** (dựng video 60 FPS) hoặc **Viết & Đăng Bài Threads** (viết bài chữ/ảnh).

### 6.2 Sản xuất Video Threads 60 FPS (`studio` & `pipeline`)
- Nhập chủ đề (hoặc lấy từ Market) + chọn `duration_mode` (`fast_30s`, `deep_60s`, `viral_story_90s`, `auto`).
- AI Director tạo hội thoại đối đáp nhiều nhân vật + tự phân vai giọng Nam/Nữ Bắc + ghép:
  - Nền Gameplay (`Minecraft`, `GTA5`, `Subway`, `Satisfying ASMR`, `Split Screen`) hoặc **Bố cục Sandwich Kẹp Video Thỏa Mãn Ở Giữa**.
  - **Cutaway Gag 780px** bật ra giữa màn hình ở đúng câu punchline + âm thanh Foley (`whoosh`, `pop`, `camera`) + **Outro CTA**.
- Có thể thêm nhiều chủ đề vào **Hàng đợi Đa Luồng Threads** tại tab **`Giám sát & Kho Threads` (`pipeline`)**, sau đó quản lý thành phẩm trong **Kho Thành Phẩm Threads theo Profile**.

### 6.3 Nhà máy Viết & Đăng Bài Threads (`threads_writer`)
Quy trình Human-in-the-loop (AI + Người dùng cùng duyệt):
1. **Cột 1 — Radar Trend Threads Crawl**: Tìm kiếm theo từ khóa/ngách/Hot Tier -> chọn vài bài mẫu -> bấm **`🔍 Bắt Trend`** để AI chắt lọc góc nhìn mới -> bấm **`✨ Viết bài`**.
2. **Cột 2 — Trình Biên Tập & Học Giọng**: Chỉnh lại câu từ cho đúng chất Gen Z Việt thật tự nhiên, đính kèm ảnh nếu cần, bấm **Lưu / Đánh dấu Mẫu Hay ⭐** để AI học văn phong của chính bạn cho các bài sau.
3. **Cột 3 — Đăng Bài / Rải Lịch Threads**: Chọn nhiều bài nháp -> chọn nick Threads trong danh sách -> chọn **Đăng ngay** hoặc **Hẹn giờ nhỏ giọt** (tự rải giãn cách phút + jitter ngẫu nhiên để bảo vệ nick).

---

## Chương 7 — Quản trị Kho Thành Phẩm, Đẩy Drive Trọn Gói & Chống Trùng 3 Lớp

### 7.1 Thanh KPI & Bộ lọc Dữ liệu (Data Analyst View)
Tại **`Kho Thành Phẩm Reup`** (`reup_editor`) bạn có sẵn các nút lọc kiêm thống kê trực tiếp:
- **`Tất cả (N) · X MB`**: Tổng video và dung lượng ổ cứng PC đang chiếm.
- **`💾 Chưa lên Drive (Y)`**: Lọc ra các bài đang chỉ nằm ở PC cần đẩy lên Drive.
- **`☁️ Đã lên Drive (Z)`**: Các bài đã có bản sao an toàn trong `06_Approved` / `07_Published`.
- **`✅ Đã đăng (W)`**: Các bài đã xuất bản thành công lên Facebook / YouTube / TikTok / Threads.
- **`☁️ Nhẹ PC (K)`**: Các bài đã dọn file `.mp4` khỏi ổ cứng PC nhưng vẫn giữ nguyên thư mục trên Drive & lịch sử chống trùng.

### 7.2 Đẩy Google Drive Hàng Loạt & Đóng gói 4 File
1. Muốn đẩy tất cả bài còn thiếu trên PC: Bấm pill **`💾 Chưa lên Drive`** -> bấm **`☁️ Đẩy Drive (N)`** (hoặc tick chọn vài thẻ cụ thể rồi bấm).
2. Hệ thống mở **Banner Tiến trình Live** (chạy nền, không treo trình duyệt):
   - Tự **bỏ qua** các video đã có `drive_meta.json`.
   - Tự **ngắt ngay lập tức (Fail-Fast)** nếu gặp lỗi quyền Google Drive 401/403 thay vì spam API vô ích.
   - Mỗi video được tạo thành 1 thư mục riêng trong `06_Approved/<Reup|Threads>/<Profile Name>/<video_folder>/` chứa đủ **4 file**: `*.mp4`, `thumbnail.jpg`, `caption.txt`, `meta.json`.
   - Ngay trên thẻ có link **`📁 Thư mục Drive ↗`** (mở thẳng cả bộ 4 file) và **`☁️ Drive ↗`** (mở video).
3. Sau khi hoàn tất một đợt làm việc hoặc thêm/sửa Profile: Bấm **`📊 Đồng bộ 08/09 Drive`** để cập nhật `profiles_registry.json` (`09_Page_Profiles`) và `workspace_inventory_snapshot.json` (`08_Analytics`).

### 7.3 Phân biệt Sống Còn: `🧹 Dọn PC` vs `🗑️ Xóa`

| Hành động | Nút bấm | Tác động trên PC | Tác động trên Google Drive | Tác động Chống Trùng (Dedup) | Dùng khi nào? |
|---|---|---|---|---|---|
| **Dọn nhẹ PC (An toàn)** | **`🧹 Dọn PC`** hoặc **`🧹 Dọn nhẹ PC (Giữ Drive)`** | **Chỉ xóa file `.mp4` nặng** (vẫn giữ `meta.json`, `drive_meta.json`, `thumbnail.jpg`). *Từ chối chạy nếu chưa lên Drive!* | **Giữ nguyên 100%** thư mục 4 file trên Drive (`06_Approved` / `07_Published`). | **KHÓA NGUYÊN VẸN**. Vẫn nhớ video nào đã Reup và video nào đã Đăng. | Video đã lên Drive / đã đăng xong, muốn **giải phóng dung lượng ổ cứng PC**. |
| **Xóa hẳn (Rác / Bỏ)** | **`🗑️ Xóa`** hoặc **`🗑️ Xóa hẳn đã chọn`** | Xóa sạch toàn bộ thư mục video trên PC. | Chuyển **nguyên thư mục video** trên Drive vào **Thùng rác Drive** (`trashed=true`). | **MỞ KHÓA DEDUP** để có thể Reup lại video nguồn gốc. *(Bật cảnh báo đỏ nếu video đã `published`!)* | Video bị **lỗi / hỏng / sai giọng / muốn bỏ hoàn toàn**. |

---

## Chương 8 — Luồng 3: AutoPub Đa Kênh, Stock Runway & Lịch Nhỏ Giọt

### 8.1 Quản lý Tài khoản & Proxy Cụm (`Account Pool`)
1. Vào **`AutoPub Studio -> Tài khoản / Account Pool`**.
2. Kết nối các kênh: **Facebook Page**, **Threads**, **TikTok**, **YouTube** bằng OAuth hoặc token hợp lệ.
3. Có thể **gắn Proxy theo từng cụm/tài khoản** ngay tại đây (Fail-closed routing: nếu proxy chết, worker tự khóa bảo vệ tài khoản thay vì rò IP thật).

### 8.2 Theo dõi Stock Runway theo Profile
Trên từng nút Profile trong Kho Thành Phẩm hiển thị chỉ số sức khỏe kho, ví dụ: `🟢 4.5d (9 kho)`:
- `stock_count`: Số video chưa đăng còn sẵn sàng cho Profile đó.
- `runway_days = stock_count / posts_per_day`: Số ngày tồn kho còn đủ đăng theo lịch.
  - **`🟢 Đủ (>= 2 ngày)`** · **`🟠 Sắp cạn (< 2 ngày)`** · **`🔴 Hết kho (0 bài)`**.

### 8.3 Hai Cách Đăng Bài Nhanh Nhất
- **Cách 1 — `🚀 Đăng 1-Click` (Đăng ngay / Chọn kênh nhanh)**:
  - Bấm ngay tại dòng `Video xuất` của Job hoặc trên thẻ video trong Kho. Hệ thống tự điền sẵn Title, Caption, Hashtags, Thumbnail và danh sách Page của Profile -> bấm Đăng ngay hoặc chọn giờ cụ thể.
- **Cách 2 — `📅 Lên lịch nhỏ giọt` (Drip Scheduling — Khuyên dùng để nuôi Page)**:
  - Tick các video muốn rải lịch (hoặc không tick để lấy toàn bộ video chưa đăng trong Profile đang chọn) -> bấm **`📅 Lên lịch nhỏ giọt (N)`**.
  - Kiểm tra **Khung giờ mỗi ngày** (vd: `09:00, 18:00`) và **Ngày bắt đầu** -> Xác nhận. Hệ thống tự rải lần lượt từng video vào đúng khung giờ vàng nhiều ngày liên tiếp qua **BullMQ Queue**.
- Khi video đã đăng xong (hoặc Muse đã lấy đăng): Bấm **`📦 Đã đăng → 07`** trên thẻ để chuyển thư mục trên Drive từ `06_Approved` sang `07_Published` trong 1 giây.

---

## Chương 9 — Quy trình Vận hành Thực chiến Hàng Ngày (Daily SOP)

```text
[15 phút đầu ngày]
 1. Mở Studio (python app_ui.py) -> Kiểm tra tab Dashboard & AutoPub "Drive OK / Supabase Connected"
 2. Kiểm tra Runway từng Profile trong Kho Reup (Profile nào 🔴/🟠 ưu tiên nạp nguồn trước)

[Sản xuất Hàng loạt — Luồng Reup]
 3. Tab "Tạo Job & Crawl Nguồn" -> Chọn Profile đích -> "Import JSON vào Page này"
 4. Lọc: "Chưa Reup" + Min Likes + 30–90s -> Tick 5–10 vid -> "Reup Đã Chọn" (2 luồng)
 5. Tab "Biên tập & Hàng đợi Reup":
    - Job "Lỗi" (do Cookie) -> Vào tab Cookie lấy lại Cookie Chrome -> Tick chọn hết tab Lỗi -> "🔄 Chạy lại (N)"
    - Job "Hoàn thành" cần chỉnh nhẹ sub/vị trí -> Mở edit Che Y / Cao H / Sub Y -> "🎬 Lưu & Render Từ TTS"
    - Video làm hỏng cần bỏ -> "🗑️ Xóa" (vào Kho hoặc Hàng đợi) để mở khóa dedup

[Đồng bộ Drive & Lên lịch]
 6. Trong Kho Thành Phẩm Reup -> Lọc "💾 Chưa lên Drive" -> Bấm "☁️ Đẩy Drive (N)" lên 06_Approved
 7. Bấm "📊 Đồng bộ 08/09 Drive" để Muse đọc inventory & profile mới nhất
 8. Chọn từng Profile -> Bấm "📅 Lên lịch nhỏ giọt" rải lịch đăng đều đặn cho cả tuần
 9. Cuối ngày: Bấm "🧹 Dọn nhẹ PC (Giữ Drive)" để ổ cứng máy luôn trống >20 GB mà Drive vẫn nguyên vẹn
```

---

## Chương 10 — Cẩm nang Xử lý Sự cố Thường gặp (Troubleshooting A–Z)

| Triệu chứng / Lỗi gặp phải | Nguyên nhân gốc | Cách xử lý chuẩn |
|---|---|---|
| **`blocked_authorized_source`** hoặc **`403`** khi tải Douyin | Cookie Douyin hết hạn, bị cookie rác/giả hoặc IP yêu cầu xác minh | Vào hộp Cookie -> bấm **`🗑️ Xóa cookie cũ`** -> bấm **`🌐 Mở Chrome đăng nhập Douyin`** -> đăng nhập/kéo trượt captcha (nếu có) -> Lưu cookie -> Filter `Lỗi` -> **`Chọn tất cả`** -> **`🔄 Chạy lại (N)`**. |
| **`Google Drive init upload failed (403): Insufficient Permission`** | OAuth Google Drive cũ bên AutoPub thiếu scope ghi file | Vào tab **`AutoPub Studio`** -> bấm **`Drive OK`** (ngắt kết nối) -> bấm **`Kết nối Drive`** -> cấp đủ quyền Google Drive -> quay lại Kho Thành Phẩm bấm **`☁️ Đẩy Drive (N)`**. |
| **Bấm Import JSON báo lỗi hoặc mặc định 20 bài** | File JSON thiếu trường bắt buộc Schema 1.1 hoặc sai `request_id`/`crawl_id` | Đảm bảo file JSON khớp mẫu Schema 1.1 ở [Chương 5](#mẫu-json-schema-v11-chuẩn-để-import-từ-muse). Nếu dùng Crawl trực tiếp, kiểm tra ô **`Số bài Crawl`** trong mục `Nâng cao`. |
| **Chạy lại Job lỗi bị sinh thành 2 Job giống nhau** | Bản cũ tạo job mới | Đã nâng cấp triệt để: dùng nút **`🔄`** trên thẻ, **`🔄 Thử Lại`**, **`🔄 Chạy lại (N)`** hoặc **`🔁 Tạo lại từ đầu`** — luôn chạy tại chỗ trên đúng `job_id`. |
| **Nhạc nền BGM vừa thêm/xóa trên Drive chưa cập nhật vào dropdown** | Cache manifest chưa làm mới | Vào **`Cài đặt Reup Studio`** -> bấm **`🔄 Đồng bộ Drive`** cạnh mục chọn BGM. |
| **Khung che OCR che luôn chữ trang trí dọc to trên video** | Chữ trang trí lớn nằm dọc làm OCR gộp box cao | Hạ **`Cao tối đa OCR`** về `0.09–0.115`, giữ **`Quét 1 lần che cố định dải sub`** (`static_sub_only`), hoặc chuyển sang **`✋ Thủ công`** -> kéo đúng dải sub ngang -> **`💾 Lưu cho Profile`**. |
| **Chữ Việt 1 dòng bị xuống dòng cụt chữ hoặc lệch vị trí** | Giới hạn ký tự quá thấp hoặc chưa bật `auto_by_aspect` | Kiểm tra **Kiểu Sub Việt** là **`⚡ 1 dòng — TTS đọc tới đâu hiện tới đó`**, **Giới hạn ký tự/dòng** `28–32`, **Vị trí Sub** là **`✨ Tự động`**. |
| **Logo / Watermark kênh không tự hiện trên video** | Profile chưa gắn Page đích trong AutoPub hoặc tắt `use_db_channel_watermark` | Kiểm tra trong `Cài đặt Reup Studio -> 5. Watermark Kênh`: bật **`Tự động lấy Tên Kênh & Logo từ Database`**, bấm **`Lấy lại từ DB`** hoặc nhập **Tên kênh dự phòng**. |
| **`429 RESOURCE_EXHAUSTED` (Gemini AI hết quota)** | 1 key Gemini vượt hạn mức phút/ngày | Thêm thêm 2–3 `GEMINI_API_KEY` từ các project Google Cloud khác nhau vào tab **`Hệ Thống -> Quản lý Gemini API Keys`**. |
| **File MP4 chiếm đầy ổ C/D** | Giữ nhiều video đã render xong trên PC | Kiểm tra video đã có nhãn `06_Approved` / `07_Published` -> bấm **`🧹 Dọn nhẹ PC (Giữ Drive)`** (hoặc chọn chế độ **`Giữ 5 video mới nhất`** trong cấu hình Drive ở AutoPub). |
| **AutoPub báo `DB Chưa Migrate` hoặc `Offline`** | AutoPub Backend chưa khởi động hoặc thiếu `DATABASE_URL` | Kiểm tra URL Railway ở `.env` (`AUTOPUB_API_URL`) hoặc mở log server Node để chạy Prisma migration. |
| **Thấy lỗi hoặc khác giao diện trên Web Vercel sau khi cập nhật** | Quên export lại `web/index.html` hoặc trình duyệt cache | Chạy `C:\Python314\python.exe scripts\export_vercel_web.py`, push git để Vercel deploy lại, rồi bấm `Ctrl + F5` trên trình duyệt. |
