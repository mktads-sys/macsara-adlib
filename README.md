# Macsara Ad Library — Phase 1

Kho lưu quảng cáo Meta của đối thủ US (hair extensions). Mỗi tuần tự động quét, giữ lại cả ad đã tắt, lưu ảnh/video về Supabase và chấm điểm "đang thắng".

```
GitHub Actions (thứ Hai 01:00 VN)
   └─ sync_ads.py
        ├─ Apify: Facebook Ad Library Scraper (country = US)
        └─ Supabase: bảng ads + ảnh/video trong bucket ad-media
                     └─ view ads_scored (days_running, win_score, is_winning)
```

Chi phí ước tính: Supabase free tier; GitHub Actions free; Apify trả theo số ad quét (xem giá trên trang actor trước khi chạy).

---

## Step 1 — Tạo Supabase project

1. Vào https://supabase.com → **Sign in** → **New project**.
2. Name: `macsara-adlib`. Region: chọn **US East** hoặc **Singapore**. Đặt Database password và lưu lại.
3. Đợi khoảng 2 phút cho project khởi tạo xong.
4. Vào **SQL Editor** → **New query** → dán toàn bộ file `supabase/schema.sql` → **Run**.
   Kết quả đúng: `Success. No rows returned`.
5. Kiểm tra: **Table Editor** phải có `brands`, `ads`, `ad_snapshots`, `scan_runs`. **Storage** phải có bucket `ad-media`.
6. Lấy 2 giá trị:
   - `SUPABASE_URL` = `https://<project-ref>.supabase.co`. Project ref là chuỗi sau `/project/` trên URL dashboard (hoặc bấm nút **Connect** / **Settings → Data API** để xem).
   - `SUPABASE_SERVICE_KEY` = **Settings → API Keys → Secret keys → default** → bấm 👁 rồi copy (`sb_secret_...`). Key legacy `service_role` (`eyJ...`) cũng chạy được.
   ⚠️ Không dùng `sb_publishable_...`. Không dán secret key vào frontend, Google Sheets hay chỗ public nào.

## Step 2 — Tạo Apify account

1. Vào https://apify.com → Sign up.
2. Mở actor: https://apify.com/curious_coder/facebook-ads-library-scraper → xem pricing.
3. Vào **Settings → API & Integrations** → copy **Personal API token** → dùng cho `APIFY_TOKEN`.

## Step 3 — Lấy Page ID của đối thủ

Cách nhanh nhất:
1. Mở https://www.facebook.com/ads/library/
2. Country: **United States**, Ad category: **All ads**.
3. Gõ tên brand (vd: `Luxy Hair`) → chọn đúng **page** trong dropdown (có avatar), không bấm Enter search keyword.
4. Nhìn URL trên thanh địa chỉ, copy số sau `view_all_page_id=`
   Ví dụ: `...&view_all_page_id=123456789012345` → Page ID = `123456789012345`.

Mở file `supabase/seed_brands.sql`, thay các ID `0000...` bằng ID thật, thêm/bớt brand tùy ý. Sau đó dán vào **SQL Editor** → **Run**.

Gợi ý: bắt đầu với 10–20 brand. Thêm brand sau này chỉ cần chạy lại câu `insert` cho brand mới.

## Step 4 — Test chạy trên máy (tùy chọn nhưng nên làm)

```bash
cd macsara-adlib
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
```

Mở `.env`, điền 3 giá trị ở Step 1–2, đặt `ONLY_PAGE_IDS=<1 page id>` để test 1 brand trước:

```bash
python sync_ads.py
```

Kết quả đúng: log kết thúc bằng `DONE {...}`. Kiểm tra trong Supabase:
- **Table Editor → ads**: có dữ liệu
- **Storage → ad-media**: có folder theo page_id
- **SQL Editor**: `select brand_name, days_running, win_score, is_winning, body from ads_scored order by win_score desc limit 20;`

## Step 5 — Đưa lên GitHub và bật lịch chạy hằng tuần

1. Tạo repo **Private** mới trên GitHub, tên `macsara-adlib`.
2. Upload toàn bộ folder (trừ `.env`). Cách đơn giản: trên trang repo → **Add file → Upload files** → kéo thả. Lưu ý folder `.github/workflows/` phải được upload (trên Mac bấm `Cmd+Shift+.` để hiện folder ẩn).
3. Repo → **Settings → Secrets and variables → Actions → New repository secret**, tạo 3 secret:
   - `APIFY_TOKEN`
   - `SUPABASE_URL`
   - `SUPABASE_SERVICE_KEY`
4. Lần chạy đầu: tab **Actions** → **Weekly ad sync** → **Run workflow** → chọn `mode = all` → **Run**.
   `all` kéo cả ad đã tắt để có lịch sử ngay từ đầu (tốn credit Apify hơn).
5. Từ tuần sau workflow tự chạy mỗi **thứ Hai 01:00 sáng giờ VN** với `mode = active`.

## Cách dữ liệu được cập nhật

| Tình huống | Hệ thống làm gì |
|---|---|
| Ad mới xuất hiện | Insert, `first_seen = now`, tải ảnh/video về Storage |
| Ad vẫn đang chạy | Update `last_seen`, `collation_count` |
| Ad tuần trước còn, tuần này mất | `is_active = false`, `end_date = hôm nay` (ad vẫn nằm trong kho) |
| Mỗi lần quét | Ghi 1 dòng vào `ad_snapshots` để xem lịch sử biến thể |
| Mỗi lần chạy | Ghi log vào `scan_runs` (status ok/error) |

## Query hay dùng

```sql
-- Ad đang thắng của từng brand
select brand_name, days_running, collation_count, win_score, media_type, body, ad_library_url
from ads_scored where is_winning order by win_score desc;

-- Ad mới tuần này
select brand_name, media_type, body, link_url from ads_scored
where is_new_this_week order by brand_name;

-- Tổng quan đối thủ
select * from brand_weekly;

-- Ảnh/thumbnail public URL
select '<SUPABASE_URL>/storage/v1/object/public/ad-media/' || thumbnail_path from ads limit 5;
```

## Lỗi thường gặp

| Lỗi | Cách xử lý |
|---|---|
| `No active brands` | Chưa chạy `seed_brands.sql` hoặc page_id sai |
| `Upsert ads failed ... foreign key` | page_id trong `brands` khác page_id Apify trả về → kiểm tra lại ID ở Step 3 |
| Apify run `FAILED` | Mở Apify Console → Runs → xem log. Thường do Facebook rate-limit, chạy lại sau |
| Brand ra 0 ad | Brand không chạy ad ở US lúc này, hoặc page_id là page phụ |
| Video bị skip | Video lớn hơn 45MB (gói Free Supabase giới hạn 50MB/file) |

## Ghi chú

- Scrape Meta Ad Library vi phạm ToS của Meta. Đây là tool nội bộ, giữ tần suất quét thấp (1 lần/tuần).
- Ad DCO/catalog có body dạng `{{product.brand}}` → script tự lấy text từ card đầu tiên.
- Phase 2 sẽ thêm AI decode (cột `ai` đã có sẵn trong bảng `ads`).
