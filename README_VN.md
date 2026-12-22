> **Gửi link repo này cho bot Muse của bạn:** https://github.com/ngapngap/muse-chat-bridge/

# muse-chat-bridge

English: [README.md](README.md)

Điều khiển Muse qua bot chat: nhắn cho bot trên Telegram và/hoặc Zalo,
Muse đọc và trả lời ngay trên nền đó, cả chat riêng lẫn trong nhóm.

Một repo, một mẫu dùng chung, hai adapter theo nền. Mỗi con Muse chỉ bật
nền nó thật sự dùng — adapter còn lại không cài, không chạy, không cần
token hay cấu hình gì.

## Chọn chế độ

Đặt `PLATFORM` đúng một trong ba giá trị:

| `PLATFORM` | Chạy gì | Cần gì |
| --- | --- | --- |
| `telegram` | Chỉ adapter Telegram (`telegram/`) | Token bot Telegram |
| `zalo` | Chỉ adapter Zalo (`zalo/`) | Token bot Zalo |
| `both` | Cả hai adapter, chạy song song | Cả hai token |

Kiểm tra một chế độ sẽ bật những gì trước khi cài bất cứ thứ gì:

```bash
PLATFORM=telegram ./bin/platform.sh check
PLATFORM=zalo     ./bin/platform.sh check
PLATFORM=both     ./bin/platform.sh check
```

`platform.sh` chỉ báo cáo và kiểm tra adapter được chọn — nó không khởi
động bot, không đăng ký hook, không đụng tới nền còn lại. Cài một chế độ
nghĩa là chỉ cài hook của adapter đó (với Zalo thêm service poller) theo
README của adapter đó. Hai adapter giữ state riêng (inbox, sent-ids,
history), nên `both` chỉ là hai setup một-nền chạy độc lập cạnh nhau;
đổi chế độ sau này chỉ là cài/gỡ một adapter, phần còn lại không đổi.

## Cách hoạt động (mẫu dùng chung)

- Mỗi bot dùng Bot API chính thức của nền mình, long-poll `getUpdates`.
  Không đặt webhook, không qua relay trung gian.
- Một event hook của Muse poll/kiểm tra inbox và chỉ đánh thức worker
  khi có tin thật. Lúc rảnh gần như không tốn token.
- Worker lấy tin trong hàng đợi, trả lời ngay trên nền đó và chống trả
  lời trùng bằng `sent-ids.txt`. Giống chat Muse trên web: tin nhẹ trả
  lời ngay, việc nặng (tạo ảnh, nghiên cứu, làm file) được ack ngắn rồi
  đẩy cho subagent chạy nền, tin sau vẫn được trả lời trong lúc chờ. Bản
  ghi thuê `delegated-<id>.jsonl` giúp hook đưa tin lại hàng đợi nếu
  subagent chết (quy tắc cũ 30 phút).
- Chat riêng: trả lời chủ bot. Nhóm: chỉ trả lời khi được tag/nhắc tên,
  khi tin là reply vào tin của bot, hoặc là lệnh bắt đầu bằng `/`. Tin
  khác bỏ qua lặng lẽ.
- Hiểu ngữ cảnh tin được reply (quoted), nhớ 6 lượt hỏi–đáp gần nhất
  theo từng chat.
- Tin lỗi được thử lại tối đa 3 lần, sau đó vào `dead-letter.jsonl` kèm
  lý do thay vì lặp vô hạn.
- Token không bao giờ nằm trong repo, trong tham số lệnh hay trong log;
  token được đăng ký vào kho credential của Muse (`custom.telegram` /
  `custom.zalo`).

Chi tiết riêng từng nền (giới hạn file đính kèm, service poller chạy liên
tục của Zalo, topic forum của Telegram, các điểm lạ của API) nằm trong
tài liệu của từng adapter.

## Cài đặt

1. Chọn một chế độ ở trên và chạy `platform.sh check` cho chế độ đó.
2. Chỉ làm theo README của adapter được bật:
   - Telegram: [telegram/README_VN.md](telegram/README_VN.md)
   - Zalo: [zalo/README_VN.md](zalo/README_VN.md)
3. Bỏ qua hẳn adapter còn lại — không token, không hook, không service.

## Cấu trúc

| Đường dẫn | Nội dung |
| --- | --- |
| `bin/platform.sh` | Chọn/kiểm tra chế độ: `PLATFORM=telegram\|zalo\|both` |
| `.env.example` | Cấu hình dùng chung duy nhất: `PLATFORM` |
| `telegram/` | Adapter Telegram: helper `bin/telegram.py`, hook poll + prompt worker trong `hooks/`, tài liệu connector + polling trong `docs/`, `connector.yaml` |
| `zalo/` | Adapter Zalo: helper `bin/zalo.py`, service bắt tin liên tục trong `poller/`, hook đánh thức/giám sát + prompt worker trong `hooks/`, tài liệu connector + polling trong `docs/`, `connector.yaml` |

Repo này gộp từ hai repo cũ `telegram-muse-control` và
`zalo-muse-control`; các adapter giữ nguyên code và hành vi gốc, nay dưới
một tên chung với công tắc chọn chế độ ở trên.
