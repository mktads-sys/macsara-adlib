# Macsara Ad Library

Kho lưu quảng cáo Meta của đối thủ US (hair extensions). Mỗi tuần tự quét, giữ lại cả ad đã tắt, gộp các ad trùng creative, chấm điểm "đang thắng" và "đang test", rồi Claude decode hook, góc tiếp cận, ưu đãi cho từng creative.

```
GitHub Actions (thứ Hai 01:00 VN)
  ├─ sync_ads.py     Apify (Ad Library, US) → Supabase (dữ liệu) + Cloudflare R2 (ảnh/video, 1 bản/creative)
  └─ decode_ads.py   Claude Haiku 5.5 (Batch API) → ads.ai
Supabase views: creatives · brand_weekly · formulas
  ├─ dashboard/index.html         xem creative, lọc, công thức thắng
  ├─ tools/adlib_query.py + skill hỏi Claude "Googoo tuần này tung gì?"
  └─ discover.py                  tìm đối thủ mới theo từ khóa
Thứ Năm: keepalive (Supabase Free tự tạm dừng sau 7 ngày không hoạt động)
```

| File | Việc |
|---|---|
| `sync_ads.py` | Quét Ad Library, lưu ad, đánh dấu ad đã tắt, tải media |
| `decode_ads.py` | AI decode mỗi creative 1 lần |
| `discover.py` | Tìm page đối thủ mới theo từ khóa, xuất CSV + SQL |
| `cleanup_media.py` | Dọn storage: bỏ bản trùng và video của creative yếu (chạy 1 lần khi lên v2) |
| `migrate_media_to_r2.py` | Chuyển ảnh/video cũ từ Supabase Storage sang Cloudflare R2 (chạy 1 lần) |
| `tools/adlib_query.py` | Truy vấn kho (chỉ đọc), dùng cho Claude skill |
| `.claude/skills/macsara-adlib/SKILL.md` | Skill để Claude Code tự phân tích đối thủ |
| `supabase/schema.sql` → `dashboard_access.sql` → `schema_v2.sql` | Chạy theo thứ tự |
| `dashboard/index.html` | Dashboard, mở bằng trình duyệt |

---

## Nâng cấp lên v2 (nếu đã chạy Phase 1)

1. **Supabase SQL Editor** → dán toàn bộ `supabase/schema_v2.sql` → **Run**.
2. **Dọn storage** (một lần, trên máy):
   ```
   .venv\Scripts\activate
   python cleanup_media.py            # xem trước sẽ xoá gì
   python cleanup_media.py --apply    # xoá thật
   ```
   Xem dung lượng trước/sau trong SQL Editor:
   ```sql
   select count(*), round(sum((metadata->>'size')::bigint)/1e6) as mb from storage.objects where bucket_id = 'ad-media';
   ```
3. **Anthropic API key**: vào https://console.anthropic.com → **API Keys** → **Create Key**. Nạp credit tối thiểu ($5 là dùng rất lâu, xem phần chi phí).
4. **GitHub** → repo → **Settings → Secrets and variables → Actions → New repository secret**: `ANTHROPIC_API_KEY`.
5. Thêm vào `.env` trên máy: `ANTHROPIC_API_KEY=...` và `SUPABASE_PUBLISHABLE_KEY=sb_publishable_...`.
6. **Test AI decode 3 creative** (tức thì, tốn chưa tới 1 cent):
   ```
   set DECODE_MODE=sync
   set DECODE_LIMIT=3
   python decode_ads.py
   ```
   Thấy `Sync decode: 3 decoded` là ổn. Sau đó chạy toàn bộ trên GitHub: **Actions → AI decode (manual) → Run workflow**.
7. Thay `dashboard/index.html` bằng bản mới, F5. Tab **Công thức thắng** có dữ liệu sau khi decode xong.

## Cài từ đầu

1. **Supabase**: tạo project → SQL Editor chạy lần lượt `schema.sql`, `dashboard_access.sql`, `schema_v2.sql`. Lấy `Project URL`, **Secret key** (`sb_secret_...`) và **Publishable key** (`sb_publishable_...`) ở **Settings → API Keys**.
2. **Apify**: tạo tài khoản → **Settings → API & Integrations** → copy token.
3. **Brand cần theo dõi**: mở https://www.facebook.com/ads/library/ (Country: United States) → chọn page trong dropdown → copy số sau `view_all_page_id=`. Thêm vào `supabase/seed_brands.sql` rồi chạy. Hoặc dùng `discover.py` (bên dưới).
4. **Chạy thử trên máy (Windows cmd)**:
   ```
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   copy .env.example .env
   notepad .env
   python sync_ads.py
   ```
5. **GitHub**: repo private, upload code (trừ `.env`, `.venv`), thêm secrets `APIFY_TOKEN`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `ANTHROPIC_API_KEY`. Lần đầu: **Actions → Weekly ad sync → Run workflow** với `mode = all` để kéo lịch sử ad đã tắt.

## Lưu media trên Cloudflare R2

Supabase Free chỉ có 1 GB storage. R2 cho **10 GB miễn phí và không tính phí băng thông**, nên ảnh/video để ở R2, Supabase chỉ giữ dữ liệu. Chưa cấu hình R2 thì script tự dùng Supabase Storage như cũ. Dashboard đọc được cả hai.

### Tạo R2 (một lần, khoảng 10 phút)
1. https://dash.cloudflare.com → đăng ký / đăng nhập → menu trái **R2 Object Storage** → **Get started / Purchase R2** (gói free; Cloudflare có thể yêu cầu thêm thẻ hoặc PayPal).
2. **Create bucket** → tên `macsara-adlib-media`, Location **Automatic** → **Create bucket**.
3. Trong bucket → tab **Settings** → mục **Public Development URL** (r2.dev) → **Enable** → gõ `allow` → copy URL dạng `https://pub-xxxx.r2.dev` → đây là `R2_PUBLIC_URL`.
4. Quay về trang **R2 Object Storage** → **Account Details** bên phải: copy **Account ID** → `R2_ACCOUNT_ID`.
5. Cũng ở trang đó → **Manage** (API Tokens) → **Create Account API token** (hoặc User API token):
   - Permissions: **Object Read & Write**
   - Specify bucket(s): **Apply to specific buckets only** → chọn `macsara-adlib-media`
   - **Create API Token** → copy **Access Key ID** và **Secret Access Key** (chỉ hiện 1 lần) → `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`.
6. Điền 5 biến `R2_*` vào `.env` trên máy (`R2_BUCKET=macsara-adlib-media`), và thêm 5 secret cùng tên trên GitHub (**Settings → Secrets and variables → Actions**).

### Chuyển file cũ sang R2
```
.venv\Scripts\activate
pip install -r requirements.txt
python migrate_media_to_r2.py                    # xem trước
python migrate_media_to_r2.py --apply            # copy sang R2 + trỏ DB sang link R2
```
Mở dashboard, F5, bấm vài creative xem ảnh/video có hiện không. Ổn rồi thì xoá bản cũ trên Supabase:
```
python migrate_media_to_r2.py --delete-supabase
```
Script chỉ xoá file đã có bản trên R2 và không còn được DB dùng. Chạy lại nhiều lần không sao.

Ghi chú: link `r2.dev` hợp cho tool nội bộ. Nếu sau này chia sẻ dashboard rộng, gắn custom domain cho bucket (Settings → Custom Domains).

## Tìm đối thủ mới — `discover.py`

Quét Ad Library theo từ khóa, gom theo page, xếp hạng, đánh dấu brand đã theo dõi.

**Cách 1: trên máy, miễn phí** (dùng IP nhà mạng nên ít bị Facebook chặn):
```
pip install -r requirements-discover.txt
python -m playwright install chromium
python discover.py --q "clip in hair extensions" --q "tape in hair extensions" --q "halo hair extension"
```
**Cách 2: trên GitHub, qua Apify**: **Actions → Discover competitors → Run workflow**, sửa từ khóa. Kết quả ở mục **Summary** và file tải về trong **Artifacts**.

Kết quả: `output/discover-<ngày>.csv` (mở bằng Excel) và `output/discover-<ngày>.sql`, mỗi dòng là 1 lệnh thêm brand. Xoá dòng không muốn, dán phần còn lại vào SQL Editor. Brand mới có tier `candidate`; tuần sau sẽ được quét.

## AI decode — `decode_ads.py`

Mỗi creative được phân tích **một lần** (ad trùng creative dùng chung kết quả): `hook_text`, `hook_type`, `angle`, `concept`, `awareness`, `product_type`, khách mục tiêu, nỗi đau, ưu đãi, giá, bằng chứng, ghi chú hình ảnh, vì sao hiệu quả, ý tưởng cho Macsara. Video: AI xem frame đầu + copy.

| Biến | Mặc định | Ghi chú |
|---|---|---|
| `DECODE_MODEL` | `claude-haiku-5-5` | `claude-sonnet-5-5` phân tích sâu hơn, đắt hơn ~20 lần |
| `DECODE_MODE` | `batch` | rẻ hơn 50%, thường xong trong 1 giờ; `sync` = tức thì |
| `DECODE_SCOPE` | `active` | `priority` = chỉ đang thắng/test/mới; `all` = cả ad đã tắt |
| `DECODE_LIMIT` | `400` | trần mỗi lần chạy |

Batch chưa xong trong 40 phút thì lần chạy sau tự lấy kết quả. Creative lỗi được thử lại 1 lần không kèm ảnh, sau đó bỏ qua.

## Hỏi Claude trực tiếp — skill `macsara-adlib`

Mở repo này trong Claude Code, hỏi bằng tiếng Việt: "Googoo tuần này tung gì?", "Đối thủ đang test góc nào?", "Cho anh 3 góc test từ công thức đang thắng". Skill gọi `tools/adlib_query.py` (chỉ đọc, dùng `SUPABASE_PUBLISHABLE_KEY`):
```
python tools/adlib_query.py brands
python tools/adlib_query.py report --brand "Googoo"
python tools/adlib_query.py top --testing
python tools/adlib_query.py formulas
```

## Định nghĩa

| Nhãn | Quy tắc |
|---|---|
| Creative | Các ad cùng `collation_id` (Meta nhóm là cùng creative) tính là 1 |
| Điểm (0–100) | ngày chạy (tối đa 180 ngày = 60đ) + biến thể (tối đa 10 = 30đ) + còn chạy (10đ) |
| ★ Đang thắng | chạy ≥ 30 ngày VÀ (top 20% điểm trong brand HOẶC ≥ 5 biến thể) |
| ⚑ Đang test | còn chạy, ≤ 14 ngày, ≥ 3 biến thể |
| Mới 7 ngày | lần đầu vào kho trong 7 ngày qua |

---

## Chi phí và tối ưu

Giá tham khảo tháng 11/2026: Apify actor `curious_coder` niêm yết $0.75/1.000 ad (trang FAQ ghi trung bình ~$0.2); Apify Free có $5 credit/tháng. Claude Haiku 5.5: $0.10/$0.50 mỗi triệu token vào/ra, Batch API giảm 50%. Supabase Free: 500 MB database, 1 GB storage, 5 GB egress, tự tạm dừng sau 7 ngày không hoạt động. Cloudflare R2 free: 10 GB storage, không tính egress. GitHub Actions: 2.000 phút/tháng cho repo private.

### Ước tính mỗi tháng

| Hạng mục | 5 brand (hiện tại) | 20 brand | Ghi chú |
|---|---|---|---|
| Apify sync hằng tuần (`active`) | ~350 ad/lần → ~$1.1 | ~1.500 ad/lần → ~$4.5 | Nằm trong $5 credit Free |
| Apify `mode=all` (1 lần) | ~$1–3 | ~$5–10 | Chỉ chạy 1 lần để lấy lịch sử |
| Claude decode | ~$0.05 | ~$0.15 | ~$0.0003/creative (Haiku, batch). Chỉ creative mới mỗi tuần |
| Supabase (chỉ dữ liệu) | $0 | $0 | DB còn xa mức 500 MB |
| Cloudflare R2 (media) | $0 | $0 nếu < 10 GB | Vượt: ~$0.015/GB/tháng |
| GitHub Actions | ~30–200 phút | ~60–250 phút | Trong hạn mức free |
| **Tổng** | **~$1–2** | **~$5** | |

### Đã tối ưu sẵn trong v2

1. **Một bản media cho mỗi creative**: ad trùng creative dùng chung file, không tải lại.
2. **Video chỉ cho creative mạnh** (`VIDEO_POLICY=strong`: chạy ≥ 14 ngày hoặc ≥ 3 biến thể). Video chiếm phần lớn dung lượng; creative còn yếu chỉ lưu thumbnail. Khi creative đủ mạnh ở tuần sau, video được tải bổ sung.
3. **Ghi dữ liệu ad trước, media sau**, tải song song 8 luồng, upload tự thử lại khi Supabase lỗi 5xx.
4. **AI decode 1 lần/creative**, Batch API, Haiku, ưu tiên creative đang thắng/test, thử lại tối đa 1 lần.
5. **Keepalive thứ Năm** để Supabase Free không bị tạm dừng.
6. **Discover miễn phí trên máy** bằng Playwright; Apify chỉ dùng khi chạy trên GitHub.

### Đòn bẩy khi cần cắt thêm

| Muốn | Làm |
|---|---|
| Giảm tiền Apify | Tắt brand ít giá trị: `update brands set active=false where name='...'`; giảm `MAX_ADS_PER_BRAND` (300 → 150) |
| Giảm storage | `VIDEO_POLICY=none` (chỉ thumbnail); chạy lại `cleanup_media.py --apply` (chạy được cả với R2) |
| Decode sâu hơn cho vài ad | Actions → AI decode → model `claude-sonnet-5-5`, scope `priority`, limit 50 (~$0.30) |
| Kho > 50.000 ad | Đổi view `creatives` thành materialized view, refresh cuối `sync_ads.py` |
| R2 > 10 GB | `VIDEO_POLICY=none` cho brand phụ, hoặc trả ~$0.015/GB/tháng phần vượt |

## Lỗi thường gặp

| Lỗi | Cách xử lý |
|---|---|
| `No active brands` | Chưa thêm brand hoặc page_id sai |
| Dashboard báo "Chưa có view mới" | Chạy `supabase/schema_v2.sql` |
| `Upsert ads failed ... foreign key` | page_id trong `brands` khác page_id Apify trả về |
| Apify run `FAILED` | Apify Console → Runs → xem log; thường do Facebook rate-limit, chạy lại sau |
| `discover.py` local ra 0 ad | Chạy `--headed` xem trang có hiện ad không; Facebook có thể đổi cấu trúc. Dùng `--engine apify` |
| Decode báo `Batch create failed 401` | Sai `ANTHROPIC_API_KEY` hoặc chưa nạp credit |
| Video bị skip | Lớn hơn 45 MB khi lưu Supabase, 100 MB khi lưu R2 (`MAX_VIDEO_MB`) |
| `migrate_media_to_r2.py` báo `R2 is not configured` | Thiếu 1 trong 5 biến `R2_*` trong `.env` |
| Ảnh R2 không hiện trên dashboard | Chưa bật Public Development URL của bucket, hoặc `R2_PUBLIC_URL` sai |

## Ghi chú

- Ad Library không công bố chi tiêu hay doanh thu. "Chạy lâu, nhiều biến thể" chỉ là tín hiệu gián tiếp.
- Tự động lấy dữ liệu từ Meta Ad Library có thể trái điều khoản của Meta. Đây là tool nội bộ, giữ tần suất thấp.
- Không sao chép nguyên văn quảng cáo của đối thủ: lấy cấu trúc và góc tiếp cận, viết lại cho Macsara.
- `discover.py` (engine local) port logic từ [meta-ads-library-skill](https://github.com/cuongbigdigi/meta-ads-library-skill) (MIT).
