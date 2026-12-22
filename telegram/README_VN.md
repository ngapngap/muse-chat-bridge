# muse-chat-bridge — adapter Telegram

English: [README.md](README.md)

Điều khiển Muse qua bot Telegram: nhắn cho bot, Muse đọc và trả lời ngay
trên Telegram, cả chat riêng lẫn trong nhóm.

## Cách hoạt động

- Bot dùng Telegram Bot API, long-poll `getUpdates`. Không đặt webhook,
  không qua relay trung gian.
- Một event hook của Muse (`hooks/telegram-inbox.sh`) chạy mỗi 30 giây,
  long-poll 27 giây, lọc tin, xếp vào hàng đợi `inbox.jsonl` và chỉ đánh
  thức worker khi có tin thật. Lúc rảnh gần như không tốn token.
- Worker (`hooks/telegram-inbox-worker.md`) lấy tin trong hàng đợi, trả lời
  trên Telegram và chống trả lời trùng bằng `sent-ids.txt`. Giống chat
  Muse trên web: tin nhẹ trả lời ngay, việc nặng (tạo ảnh, nghiên cứu,
  làm file) được ack ngắn rồi đẩy cho subagent chạy nền, tin sau vẫn
  được trả lời trong lúc chờ; subagent sửa ack thành kết quả khi xong.
  Bản ghi thuê `delegated-<update_id>.jsonl` giúp hook đưa tin lại hàng
  đợi nếu subagent chết (quy tắc cũ 30 phút).
- Chỉ một tiến trình được poll `getUpdates` tại một thời điểm (Telegram
  trả `409 Conflict` nếu có hai). Mọi vòng poll đi qua `state/poll.lock`,
  offset được lưu sau mỗi đợt tin kể cả tin bị bỏ qua.

## Tính năng

- Chat riêng: trả lời mọi tin.
- Nhóm: chỉ trả lời khi được tag `@bot`, khi tin là reply vào tin của bot,
  hoặc là lệnh bắt đầu bằng `/`. Tin khác bỏ qua lặng lẽ.
- Đọc text và caption; tải file đính kèm tối đa 20 MiB để xử lý.
- Hiểu ngữ cảnh tin được reply (quoted), nhớ 6 lượt hỏi–đáp gần nhất
  theo từng chat.
- Gửi ảnh và tài liệu (`send-photo`, `send-document`).
- Việc lâu: gửi một tin "đang làm" ngắn rồi sửa (edit) tin đó thành kết
  quả, thay vì spam nhiều tin.
- Tin lỗi được thử lại tối đa 3 lần, sau đó vào `dead-letter.jsonl` kèm
  lý do thay vì lặp vô hạn.
- Nhóm forum: trả lời đúng topic của tin gốc.

## Cài đặt

1. Tạo bot bằng @BotFather, đăng ký token vào kho credential của Muse
   (connector `custom.telegram`). Token không bao giờ nằm trong repo,
   trong tham số lệnh hay trong log.
2. Tắt privacy mode cho bot: @BotFather → `/setprivacy` → Disable, rồi
   gỡ bot khỏi nhóm và thêm lại. Kiểm tra bằng `getme`:
   `can_read_all_group_messages` phải là `true`. Privacy tắt để bot nhận
   đủ tin nhóm; việc lọc tin nào trả lời do hook tự làm.
3. Đặt danh tính trong env của hook — `TELEGRAM_BOT_ID`,
   `TELEGRAM_BOT_USERNAME`, `TELEGRAM_USER_ID`,
   `TELEGRAM_ALLOWED_CHATS` (chat id DM + group, cách nhau dấu phẩy) —
   và điền prompt worker. Chưa đặt đủ thì hook báo lỗi rõ ràng qua bộ
   đếm lỗi chứ không lặng lẽ bỏ tin; không sửa placeholder trong script.
4. Cài hook: đăng ký `hooks/telegram-inbox.sh` làm script của event hook
   chu kỳ 30 giây, prompt worker lấy từ `hooks/telegram-inbox-worker.md`.

## Cấu trúc

| File | Nội dung |
| --- | --- |
| `bin/telegram.py` | Helper Bot API: `getme`, `updates`, `send`, `edit`, `typing`, `send-photo`, `send-document`, `get-file`, `download-file`, `chat-member`, `chat-admins`, `webhook-info`, `get-offset`, `set-offset`, `sent-check`, `sent-mark`, `history`, `history-append` |
| `hooks/telegram-inbox.sh` | Script hook: poll, lọc theo luật nhóm, xếp hàng đợi, đánh thức worker |
| `hooks/telegram-inbox-worker.md` | Prompt của worker trả lời tin |
| `docs/CONNECTOR.md` | Tài liệu connector: credential, lệnh, xử lý lỗi |
| `docs/POLLING.md` | Runbook polling: thiết kế hook, luật nhóm, phương án dự phòng |
| `connector.yaml` | Khai báo custom connector `custom.telegram` |
