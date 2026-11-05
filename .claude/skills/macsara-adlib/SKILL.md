---
name: macsara-adlib
description: Phân tích quảng cáo Meta của đối thủ Macsara Hair từ kho Macsara Ad Library (Supabase, có lịch sử theo tuần, đã gộp creative và AI decode). Dùng khi người dùng hỏi về đối thủ ngành hair extensions US, ad đang thắng, ad đang test, đối thủ tuần này tung gì, công thức creative đang thắng, hoặc cần góc test/brief cho Macsara.
---

# Macsara Ad Library — phân tích đối thủ

Kho này do pipeline `macsara-adlib` cập nhật hằng tuần: Apify quét Meta Ad Library (US) của các brand trong bảng `brands`, lưu cả ad đã tắt, gộp các ad cùng creative (`collation_id`), chấm điểm, và Claude decode hook/góc/ưu đãi cho từng creative.

## Lấy dữ liệu: chọn đường có sẵn

1. **Trong repo `macsara-adlib`** (có `tools/adlib_query.py` và `.env` chứa `SUPABASE_URL` + `SUPABASE_PUBLISHABLE_KEY`): chạy script từ thư mục gốc repo.
   ```bash
   python tools/adlib_query.py brands                                  # tổng quan từng brand
   python tools/adlib_query.py report --brand "Googoo"                 # 1 đối thủ: mới, đang test, đang thắng, landing, offer
   python tools/adlib_query.py top --winning --limit 20                # creative thắng toàn ngành
   python tools/adlib_query.py top --testing                           # đối thủ đang thử gì
   python tools/adlib_query.py top --new --brand "Luxy"
   python tools/adlib_query.py formulas --limit 20                     # công thức lặp lại ở nhiều brand
   python tools/adlib_query.py search "halo" --include-stopped
   python tools/adlib_query.py export --brand "Bellami" --winning --out /tmp/bellami.json   # đọc sâu toàn bộ copy + AI
   ```
   Thêm `--json` khi cần đọc đủ trường (`ai` có `hook_text, offer_text, why_it_works, macsara_idea...`).
2. **Có Supabase connector** (công cụ chạy SQL): truy vấn trực tiếp các view `creatives`, `brand_weekly`, `formulas` (chỉ SELECT). Ví dụ:
   ```sql
   select brand_name, days_running, variants, win_score, ai->>'hook_text' hook, ai_angle, ai_hook_type, ai_concept, ad_library_url
   from creatives where is_active and is_winning order by win_score desc limit 20;
   ```
3. **Không có cả hai**: nói rõ không truy cập được kho, đề nghị người dùng mở repo `macsara-adlib` trong Claude Code hoặc kết nối Supabase. Không bịa số liệu.

## Ý nghĩa các trường

- Mỗi dòng là **1 creative** (các ad trùng creative đã gộp). `variants` = số biến thể Meta nhóm lại, `ads_in_group` = số ad ID.
- `win_score` 0–100 = ngày chạy (tối đa 180 ngày → 60đ) + biến thể (tối đa 10 → 30đ) + còn chạy (10đ).
- `is_winning` (★): chạy ≥ 30 ngày VÀ (top 20% điểm của brand HOẶC ≥ 5 biến thể).
- `is_testing` (⚑): còn chạy, ≤ 14 ngày, ≥ 3 biến thể → đối thủ đang thử nghiệm góc mới.
- `is_new_this_week`: lần đầu vào kho trong 7 ngày (tuần đầu tiên của kho thì mọi ad đều "mới").
- `ai_*`: nhãn AI. `ai.analysis_basis` = `image+copy` hoặc `copy`. Video chỉ được AI xem frame đầu + copy.

## Cách phân tích và trình bày (tiếng Việt)

1. **Tóm tắt trước**: 3–5 gạch đầu dòng điều quan trọng nhất (ai đang dồn tiền, góc nào lặp lại, gì mới tuần này).
2. **Bảng creative** (tối đa 10 dòng): Brand · Format · Ngày chạy · Biến thể · Hook · Góc · Ưu đãi · CTA/landing · link Ad Library.
3. **Pattern**: góc tiếp cận / kiểu hook / concept lặp lại ở nhiều brand (dùng `formulas`), offer phổ biến, landing chính.
4. **Khoảng trống**: góc mà đối thủ ít dùng nhưng hợp với Macsara (tóc thật 100% từ nhà máy Việt Nam, giá xưởng, kho US).
5. **Đề xuất 3 góc test cho Macsara**: mỗi góc gồm hook mẫu (tiếng Anh, viết mới), concept, offer gợi ý, và creative đối thủ làm căn cứ (link).
6. Phân biệt **đang thắng** (đã chứng minh) với **đang test** (tín hiệu sớm).

## Lưu ý bắt buộc

- Ad Library **không có chi tiêu hay doanh thu**. "Chạy lâu, nhiều biến thể" là tín hiệu gián tiếp; nói rõ điều này khi kết luận.
- **Không sao chép nguyên văn** copy hay hình của đối thủ: lấy cấu trúc và góc, viết lại cho Macsara.
- Luôn kèm link Ad Library để người dùng kiểm chứng.
- Kho chỉ có các brand trong bảng `brands`. Muốn tìm đối thủ mới: `python discover.py --q "clip in hair extensions"` (xem README).
- Dữ liệu cập nhật mỗi thứ Hai; nói rõ ngày quét gần nhất nếu người dùng hỏi "tuần này".
