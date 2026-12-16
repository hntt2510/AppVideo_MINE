# Kiến Trúc & Công Dụng Hệ Thống App_Video Studio

> Tài liệu này giúp bạn nhanh chóng hiểu **hệ thống dùng để làm gì**, **từng thư mục trên Google Drive đóng vai trò gì**, và **một video đi từ lúc tìm nguồn đến khi tự động đăng lên các kênh** diễn ra như thế nào — giải thích theo ngôn ngữ dễ hiểu, không cần đọc code.

---

## 1. Tóm tắt trong 30 giây: Hệ thống này làm gì?

Hãy tưởng tượng **App_Video Studio** giống như một **dây chuyền sản xuất & phát sóng video ngắn tự động (9:16)** cho nhiều Page cùng lúc (Facebook Reels, Threads, YouTube Shorts, TikTok):

1. **Tìm nguồn hay**: Quét các bài/video đang viral từ Douyin, Bilibili hoặc Threads (nhờ trợ lý AI **Muse** hoặc tự dán link).
2. **Tự động Việt hóa & Dựng lại (Reup / Remake)**:
   - Tải video về máy, dùng **AI OCR** nhận diện chỗ có chữ Trung để che mờ gọn gàng (hoặc bỏ qua nếu video không có sub).
   - Dùng **Gemini AI** bóc lời thoại và dịch lại **đúng chất giọng riêng của từng Page** (Page nấu ăn thì ấm áp như chị/mẹ trong bếp, Page game thì tấu hài cà khịa, Page ảo thuật thì dẫn chuyện tò mò, không bị trùng mở bài giữa các video).
   - Đọc thành tiếng bằng **giọng AI (TTS)**, tự động chọn **nhạc nền (BGM)** khớp nội dung (nhạc game không bị lọt sang nấu ăn), ghép phụ đề Việt, gắn logo/watermark của Page, áp dụng chống trùng lặp (Anti-Reup) rồi xuất video MP4 bằng GPU.
3. **Đẩy lên kho Google Drive dùng chung**: Chỉ những video **đã làm xong hoàn chỉnh (DONE)** mới được đẩy gọn gàng lên Drive.
4. **Hẹn giờ tự động đăng & Đọc số liệu**: Hệ thống Cloud (**AutoPub**) tự lấy video từ Drive đăng nhỏ giọt mỗi ngày lên Facebook, Threads, YouTube... kể cả khi **bạn đã tắt máy tính**, sau đó gom số liệu lượt xem/tương tác về để biết khung giờ nào đăng ngon nhất.

---

## 2. Sơ đồ đường đi của một video (Từ đầu vào tới lúc lên sóng)

```mermaid
flowchart LR
    A["1. Săn nguồn & Đặt luật\nMuse Crawler + Sheet AI TASK"] --> B["2. Kho đầu vào chung\n01_Market_Data & Creator_Crawler"]
    B --> C["3. Xưởng sản xuất trên PC\nApp_Video Studio (cổng 5000)\nChe sub OCR · Dịch AI · TTS · Render"]
    C --> D["4. Kho chờ đăng sạch\n06_Approved (4 file mỗi video)"]
    D --> E["5. Tự động đăng đa kênh\nAutoPub Cloud (chạy cả khi tắt PC)"]
    E --> F["6. Lưu kho đã đăng & Đo chỉ số\n07_Published + 08_Analytics"]
    G["Tài nguyên & Cấu hình chung\n09_Page_Profiles + Supabase Vault\n(Nhạc BGM · Meme · Video nền · Key)"] -. đồng bộ 2 chiều .-> C
```

### Nguyên tắc vàng giúp team chạy nhiều máy mà không rối:
- **Máy tính cá nhân (Local PC)** là **nhà xưởng**: tải video thô, dịch nháp, chỉnh sửa khung chữ, test giọng, render… Tất cả file nháp/rác nằm ở PC.
- **Google Drive (`AI_WORKSPACE`)** là **kho sạch dùng chung**: chỉ đẩy lên những gì **đã hoàn chỉnh** hoặc **tài nguyên chuẩn** cho cả team (và cho Muse/Cloud) đọc chung.

---

## 3. Giải nghĩa chi tiết từng mục trên Google Drive (`AI_WORKSPACE`)

Dưới đây là công dụng thực tế của **toàn bộ các thư mục và file Google Sheet** bạn nhìn thấy trong thư mục Drive của nhóm:

| Biểu tượng & Tên | Vai trò trong dây chuyền | Hiểu nhanh bằng 1 câu |
|---|---|---|
| `_POC` | Thử nghiệm (Sandbox) | Chỗ để test thử tính năng/nguồn mới trước khi đưa vào chạy thật, tránh làm bẩn kho chính. |
| `01_Market_Data` | Đầu vào xu hướng thị trường | Nơi Muse đổ JSON bài Threads & báo cáo xu hướng để phần mềm tự kéo về phân tích. |
| `06_Approved` | **Kho thành phẩm CHỜ ĐĂNG** | Chứa các video đã render hoàn chỉnh & duyệt OK, sẵn sàng để đăng lên mạng xã hội. |
| `07_Published` | **Kho lưu trữ ĐÃ ĐĂNG** | Video nào đăng xong thì chuyển thư mục từ `06_Approved` sang đây để tránh đăng lại. |
| `08_Analytics` | Báo cáo tồn kho & hiệu suất | Chứa file tổng hợp xem mỗi Page còn đủ video đăng mấy ngày và bài nào đang kéo view tốt. |
| `09_Page_Profiles` | **Danh bạ & Cấu hình các Page** | Lưu chuẩn cài đặt của từng Page (giọng, tone AI, lịch đăng…) cho cả team & Muse cùng biết. |
| `Creator_Crawler` | **Kho nguyên liệu dùng chung** | Chứa danh sách kênh nguồn, nhạc nền (BGM), video nền (ASMR/Game) và Meme cho toàn đội. |
| `AI TASK` (Sheet) | **Bảng luật & điều phối AI** | Ghi chuẩn văn phong từng Page (xưng hô, hook mở bài, từ cấm) và giao/duyệt task cho Muse. |
| `Quản Lý Công Việc - Dự Án Affiliate (Tâm & Đạt)` | **Bảng điều hành dự án** | Theo dõi tổng quan tiến độ, danh sách Page, phân công việc và mục tiêu Affiliate của nhóm. |

---

### Chi tiết sâu hơn từng thư mục để biết lúc nào cần đụng tới:

#### 1) `_POC`
- **Dùng khi nào?** Khi nhóm muốn thử một nguồn crawl mới, định dạng dữ liệu mới hoặc kịch bản thử nghiệm (Proof of Concept).
- **Lợi ích:** Tách biệt hoàn toàn đồ thử nghiệm với kho vận hành thật (`01` → `09`), test xong xóa đi cũng không ảnh hưởng gì tới các Page đang chạy.

#### 2) `01_Market_Data`
- **Bên trong có gì?** Các file JSON thống kê bài hot trên Threads và báo cáo phân tích thị trường do Muse cào về (được **Cloudflare Worker** làm cầu nối đồng bộ tự động vào phần mềm).
- **Ai dùng?** Tab **Market Intelligence** trong `App_Video` tự đọc mục này để gợi ý cho bạn những bài đang lên xu hướng mà không cần tự lướt tay tìm.

#### 3) `06_Approved` — **Thư mục quan trọng nhất lúc sản xuất xong**
- **Cấu trúc bên trong:** Chia gọn theo nhánh `Reup/` hoặc `Threads/` → `<Tên Page>/` → `<Mỗi video 1 thư mục riêng>/`.
- **Mỗi thư mục video luôn có đủ bộ 4 file:**
  1. `*.mp4` — Video thành phẩm 1080×1920 sẵn sàng đăng.
  2. `thumbnail.jpg` — Ảnh bìa tự cắt kèm tiêu đề nổi bật.
  3. `caption.txt` — Caption + bộ hashtag chuẩn ngách của Page đó.
  4. `meta.json` — "Thẻ căn cước" của video (tiêu đề, thời lượng, lịch sử chống trùng, tag nhạc...) để AutoPub và Muse đọc được ngay.
- **Lưu ý:** Không bao giờ đẩy video đang render dở hay bị lỗi lên đây — chỉ bài **DONE** mới vào `06_Approved`.

#### 4) `07_Published` — **Dùng để chốt sổ bài đã lên sóng**
- Khi một video trong `06_Approved` đã được đăng lên Facebook/Threads/TikTok/YouTube: bấm nút **`Đã đăng → 07`** trong phần mềm (hoặc hệ thống tự chuyển).
- **Vì sao cần tách khỏi `06_Approved`?**
  - Google Drive chuyển thư mục trực tiếp trên mây trong **chưa tới 1 giây** (không phải tải về rồi up lại).
  - Nhìn vào `06_Approved` biết ngay mỗi Page **còn bao nhiêu bài tồn chưa đăng**.
  - Bài đã sang `07_Published` được đánh dấu **đã đăng** để không bao giờ đăng nhầm lại lần 2; đồng thời bạn có thể yên tâm xóa file `.mp4` nặng trên ổ cứng máy tính cho nhẹ máy.

#### 5) `08_Analytics` — **Mắt thần kiểm tra tồn kho & hiệu suất**
- Chứa 2 file JSON cập nhật tự động khi bạn bấm đồng bộ hoặc xuất báo cáo trong app:
  - `workspace_inventory_snapshot.json`: Thống kê **Stock Runway** — ví dụ Page *Ngon Như Mẹ Nấu* đang có bao nhiêu video chờ đăng, mỗi ngày đăng mấy bài, đủ chạy trong mấy ngày nữa (cảnh báo khi sắp cạn kho).
  - `insights_snapshot.json`: Tổng hợp Views, Reach, Tỷ lệ tương tác (ER%), thời gian xem và gợi ý **khung giờ vàng** dựa trên số liệu thực tế từ tab **Insights & Hiệu Suất**.

#### 6) `09_Page_Profiles` — **Hồ sơ chuẩn của toàn bộ hệ thống Page**
- Lưu file `profiles_registry.json` chứa cấu hình chuẩn của từng Page: tên hiển thị, số bài/ngày, khung giờ đăng, giọng đọc TTS, bộ văn phong AI, cỡ chữ phụ đề, vị trí che sub...
- **Điểm an toàn:** Khi xuất lên đây, phần mềm **tự động lọc bỏ toàn bộ mật khẩu, cookie, API key**, nên các thành viên trong nhóm hoặc Muse có thể đọc để hiểu chuẩn của từng Page mà không lộ bí mật tài khoản.

#### 7) `Creator_Crawler` — **Kho tài nguyên & nguồn crawl chung**
- **Nguyên liệu dựng video dùng chung cho mọi máy:**
  - Kho nhạc nền (`Music_Library`): Chứa file nhạc không lời theo từng thể loại (hài hước, hồi hộp, nhẹ nhàng, EDM game…). Phần mềm tự quét danh sách nhạc sống từ Drive này để AI chọn đúng nhạc theo nội dung video.
  - Kho Meme & Video nền (`Meme_Library`, `Background_Library`): Meme phản ứng pop-up và video gameplay/ASMR dùng để dựng video Threads.
- **Kho JSON nguồn kênh:** Lưu các file JSON danh sách video đã quét từ các kênh nguồn Douyin / Bilibili / Threads để team nạp vào App_Video sản xuất mà không cần quét lại.

#### 8) Hai file Google Sheet ở dưới cùng
- **`AI TASK`**: Nơi quy định **văn phong chuẩn của từng Page** (ví dụ: Page *Đừng Tin Đôi Mắt*, *Sắm Đồ Mới*, *Tám Chuyện*, *Ngon Như Mẹ Nấu*… xưng hô thế nào, hook mở đầu xoay vòng ra sao, từ nào bị cấm), kết hợp ghi chú QA kênh nguồn và giao việc cho Muse. Phần mềm có nút **parse trực tiếp từ Google Sheet này** để cập nhật giọng AI chỉ trong 1 click.
- **`Quản Lý Công Việc - Dự Án Affiliate (Tâm & Đạt)`**: Bảng quản trị tổng thể dự án giữa bạn và Tâm — phân công đầu việc, theo dõi danh sách Page, lịch vận hành và KPI Affiliate.

---

## 4. Bên trong phần mềm `App_Video`: 3 luồng làm việc chính

Khi bạn mở trình duyệt tại `http://127.0.0.1:5000`, hơn 10 tab trên giao diện thực chất xoay quanh **3 dây chuyền** này:

### Luồng 1 — Tự động Việt hóa & Reup Video (Chủ lực)
*Dùng ở 3 tab: **Tạo Job & Crawl Nguồn** → **Biên tập & Hàng đợi Reup** → **Cài đặt Reup Studio**.*
1. **Nạp nguồn:** Import file JSON của kênh nguồn vào đúng Profile Page (hoặc dán link Douyin / Bilibili trực tiếp). Hệ thống tự lọc video đạt sàn tim, giữ đúng thứ tự tập và chống trùng với những bài đã làm.
2. **Quét OCR thông minh (nếu cần):** Nếu video có phụ đề cứng tiếng Trung, AI tự tìm vùng chữ để che bằng lớp mờ trắng mịn; nếu video chỉ có dòng chú thích ngắn ở giữa hoặc không có sub thì tự bỏ qua lớp che để giữ màn hình sạch đẹp.
3. **Dịch & Lồng tiếng chuẩn Page:** Gemini AI nghe audio + xem khung hình video gốc để dịch theo đúng **Hồ sơ giọng (Persona)** của Page đó (có xoay vòng hook mở bài và nhớ 6–8 bài gần nhất của Page để không bị lặp câu mở đầu sáo rỗng), sau đó lồng giọng TTS + co tốc độ khớp thời lượng câu gốc.
4. **Dựng & Đẩy Drive:** Tự chọn nhạc nền BGM hợp ngữ cảnh từ `Creator_Crawler`, chèn Anti-Reup (đổi tốc độ nhẹ, chỉnh sáng nhẹ, xóa metadata gốc), gắn logo tròn + watermark Page, render bằng GPU rồi đẩy trọn bộ 4 file lên `06_Approved`.

### Luồng 2 — Sản xuất Nội dung & Video từ Threads (Content Factory)
*Dùng ở 4 tab: **Market Intelligence** → **Sản xuất Threads** / **Viết & Đăng Bài Threads** → **Giám sát & Kho Threads**.*
- Lấy dữ liệu bài hot từ `01_Market_Data`, chọn dựng thành video kể chuyện 9:16 (nền gameplay/ASMR + thẻ bình luận đối đáp + meme nhảy ra ở cú twist) **hoặc** dùng AI viết lại bài đăng Threads theo giọng tự nhiên để duyệt rồi đăng thẳng.

### Luồng 3 — Đăng bài tự động đa kênh & Đo hiệu suất
*Dùng ở 2 tab: **Account Pool & Đăng Đa Kênh (AutoPub)** và **Insights & Hiệu Suất**.*
- Kết nối tài khoản Facebook Page, Threads, TikTok, YouTube qua OAuth (có hỗ trợ Proxy riêng theo cụm tài khoản).
- Xếp lịch đăng nhỏ giọt từ kho `06_Approved` (hẹn giờ tự chạy trên Cloud Railway ngay cả khi PC đã tắt), sau đó theo dõi lại Reach/Views và tình trạng tồn kho (`08_Analytics`).

---

## 5. Vì sao hai người làm chung trên hai máy vẫn mượt?

| Vấn đề thường gặp khi làm team | Cách hệ thống xử lý |
|---|---|
| Máy mới phải xin lại `.env`, hàng loạt API Key, Proxy, cấu hình từng Page | Chỉ cần đăng nhập tài khoản AutoPub 1 lần trong tab **Hệ Thống** → **Supabase Cloud Vault** tự kéo đồng bộ Key, Proxy và Profile về máy. |
| Hai người lỡ làm trùng 1 video gốc hoặc đăng lại bài cũ | Có chống trùng 3 lớp: theo **ID nguồn gốc** khi nạp JSON, theo **mã SHA-256 file thành phẩm**, và theo **lịch sử `07_Published` / đã đăng**. |
| Máy tính bị đầy ổ cứng vì lưu hàng trăm video MP4 | Sau khi video đã lên an toàn ở `06_Approved` / `07_Published` trên Drive, bấm **Dọn nhẹ PC** để xóa riêng file `.mp4` nặng dưới máy mà vẫn giữ `meta.json` và dấu vết chống trùng. |
| Mỗi Page một kiểu giọng, một cỡ sub, dễ chỉnh nhầm sang Page khác | Mỗi Profile Page lưu thành 1 bộ cài đặt riêng biệt (`reup_profile_settings.json`), chuyển Page là tự nạp đúng giọng, nhạc, logo và kiểu che sub của Page đó. |
| Render một lúc nhiều Page dễ lag / treo máy | Hàng đợi Reup dùng **bộ điều phối luồng tổng toàn cục** (`1 / 2 / 3 luồng`): dù bấm Reup cho nhiều Page cùng lúc, tổng số video render song song vẫn giữ đúng giới hạn bạn chọn. |

---

## 6. Bản đồ nhanh thư mục trong code (Cho người cần tìm file kỹ thuật)

Nếu đồng đội của bạn có xem mã nguồn trong `App_Video/`, chỉ cần nhớ 6 khu vực chính:

```text
App_Video/
├── app_ui.py                         # Trái tim giao diện Web Studio (Flask API + HTML/Vue UI ở cổng 5000)
├── web/                              # Bản giao diện tĩnh để deploy Vercel từ xa
├── src/
│   ├── reup_pipeline.py              # Lõi xử lý Reup: tải nguồn, AI OCR che sub, Gemini dịch, TTS, render FFmpeg
│   ├── reup_translation_profiles.py  # Kho văn phong các Page, xoay vòng Hook, parse từ Google Sheet AI TASK
│   ├── reup_studio/                  # Hàng đợi đa luồng Reup, lưu job theo trạng thái, đồng bộ kho thành phẩm
│   ├── gdrive_uploader.py            # Đẩy bundle 4 file lên 06_Approved, chuyển 06 -> 07, xuất 08/09 Drive
│   ├── drive_sync_orchestrator.py    # Điều phối đồng bộ 01_Market_Data, BGM, Meme, Video nền từ Drive
│   ├── creator_reup/                 # Đọc/lọc JSON nguồn từ Muse, chống trùng, tải Playwright
│   ├── market_intelligence/          # Đồng bộ & phân tích dữ liệu thị trường từ Cloudflare Worker
│   └── supabase_store.py             # Đồng bộ Key/Proxy/Profile/Cấu hình đa máy qua Supabase
├── cloudflare-worker/                # Worker trung gian giữ cầu nối bảo mật với Google Drive & database D1
├── data/                             # Cấu hình & trạng thái chạy local (profile settings, hook rotation, logs)
└── docs/                             # Tài liệu chi tiết (xem thêm docs/HUONG_DAN_SU_DUNG_TOAN_DIEN.md)
```
