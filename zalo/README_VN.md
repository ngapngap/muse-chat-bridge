# muse-chat-bridge — adapter Zalo

English: [README.md](README.md)

Điều khiển Muse qua bot Zalo: nhắn cho bot, Muse đọc và trả lời ngay
trên Zalo, cả chat riêng lẫn trong nhóm. Adapter Zalo của [muse-chat-bridge](../README_VN.md) (`PLATFORM=zalo`
hoặc `both`), dùng Zalo Bot API chính thức.

## Cách hoạt động

- Bot dùng Zalo Bot API chính thức, long-poll `getUpdates`. Không đặt
  webhook, không qua relay trung gian.
- Việc bắt tin và đánh thức worker được tách riêng. Một service
  systemd chạy liên tục (`poller/zalo_poller.py`, unit
  `poller/zalo-poller.service`) long-poll `getUpdates` nối tiếp nhau
  (mỗi vòng 30 giây), lưu mỗi đợt tin vào `state/queue/` trước khi lọc
  rồi ghi tin đủ điều kiện vào `inbox.jsonl`. Việc này quan trọng vì
  Zalo không xếp hàng tin khi không có long-poll đang mở — tin đến
  trong khoảng trống poll sẽ mất vĩnh viễn, nên bắt tin không được
  phụ thuộc vào bộ lập lịch.
- Event hook của Muse (`hooks/zalo-inbox.sh`) chỉ làm nhiệm vụ đánh
  thức và giám sát: kiểm tra inbox mỗi 5 giây, đánh thức worker khi có
  tin thật hoặc nhắc việc đến hạn; nếu heartbeat của poller cũ quá
  hạn, hook hồi sinh service (hoặc tự poll dự phòng). Một cron phục
  hồi chạy lại `poller/ensure-poller.sh` mỗi 15 phút để bắt tin trở
  lại sau khi VM bị thay. Lúc rảnh hook gần như không tốn token.
- Worker (`hooks/zalo-inbox-worker.md`) lấy tin trong hàng đợi, trả lời
  trên Zalo và chống trả lời trùng bằng `sent-ids.txt`. Giống chat Muse
  trên web: tin nhẹ trả lời ngay, việc nặng (tạo ảnh, nghiên cứu, làm
  file) được ack ngắn rồi đẩy cho subagent chạy nền, tin sau vẫn được
  trả lời trong lúc chờ; subagent gửi kết quả khi xong. Bản ghi thuê
  `delegated-<message_id>.jsonl` giúp waker đưa tin lại hàng đợi nếu
  subagent chết (quy tắc cũ 30 phút).
- Chỉ một tiến trình được poll `getUpdates` tại một thời điểm; poller
  giữ `state/poll.lock` suốt vòng đời của nó.

## Lưu ý riêng của Zalo API

- `getUpdates` trả `result` là **một object update duy nhất**, không phải
  danh sách. Code phải nhận cả hai dạng; coi object là danh sách rỗng sẽ
  làm mất mọi tin thật mà không báo lỗi.
- Không có offset: `getUpdates` chỉ nhận `{"timeout": N}` và server đánh
  dấu tin đã lấy là đã giao. Vì vậy poller lưu mỗi đợt tin vào
  `state/queue/` trước khi lọc, chống trùng bằng `message.message_id`.
  Đợt tin không phân tích được thì giữ lại file queue làm bằng chứng,
  không xóa.
- Poll không có tin mới trả lỗi `408 "Request timeout"` sau khi chờ hết
  thời gian — đó là trường hợp rỗng bình thường, helper chuẩn hóa thành
  `{"ok": true, "result": []}`.
- Không có endpoint lịch sử và không có hàng đợi phía server: bot chỉ
  thấy tin đến trong lúc đang có long-poll, không đọc được tin cũ
  trong nhóm. Cửa sổ phơi nhiễm còn lại chỉ là khoảng restart/kết nối
  lại ~1–2 giây giữa các vòng poll (và tối đa 15 phút sau khi VM bị
  thay, tới khi cron phục hồi cài lại service). Webhook tránh được
  polling nhưng loại trừ lẫn nhau với polling và hành vi retry/lưu tin
  của nó không có tài liệu, nên không dùng.

## Tính năng

- Chat riêng: trả lời mọi tin của chủ bot; DM từ người khác bỏ qua.
- Nhóm: chỉ trả lời khi được nhắc tên, khi tin là reply vào tin của bot,
  hoặc là lệnh bắt đầu bằng `/` — trả lời bất kỳ ai thỏa điều kiện, mở
  đầu bằng tên người gửi và reply vào đúng tin được hỏi.
- Gửi file bằng `send-file`: upload file local tối đa 50 MB, hoặc
  `file_url` HTTPS công khai tối đa 20 MB, chỉ các đuôi file Zalo hỗ trợ.
  Tin text dài hơn 2000 ký tự được helper tự cắt và dừng ở đoạn lỗi đầu
  tiên, báo lỗi thật thay vì im lặng.
- Hiểu ngữ cảnh tin được reply (quoted) khi Zalo gửi kèm, nhớ 6 lượt
  hỏi–đáp gần nhất theo từng chat.
- Tin lỗi được thử lại tối đa 3 lần, sau đó vào `dead-letter.jsonl` kèm
  lý do thay vì lặp vô hạn.
- Ảnh/file gửi tới bot: Zalo không giao nội dung cho bot (file chỉ tới
  dạng `message.unsupported.received`, không có link tải), nên bot trả
  lời một lần, nói rõ đây là giới hạn của Zalo và xin link công khai
  hoặc nội dung dạng text.

## Cài đặt

1. Tạo bot trên Zalo Bot Platform, đăng ký token vào kho credential của
   Muse (connector `custom.zalo`). Token không bao giờ nằm trong repo,
   trong tham số lệnh hay trong log.
2. Điền tên bot, user id của chủ bot trong
   `poller/zalo-poller.service` (`ZALO_BOT_NAMES`, `ZALO_USER_ID`,
   `ZALO_BOT_ID` tuỳ chọn, và `User=` — poller không chạy root), đặt
   cùng các giá trị `ZALO_*` trong env của hook, và điền prompt
   worker. Sửa các đường dẫn trong unit cho đúng máy của bạn.
   `ensure-poller.sh` từ chối cài unit còn placeholder `YOUR_*`
   hoặc chạy root.
3. Cài service poller bằng `poller/ensure-poller.sh` (cài và bật unit,
   khởi động, kiểm tra heartbeat), đồng thời đặt cron chạy lại script
   này mỗi 15 phút để phục hồi.
4. Cài hook: đăng ký `hooks/zalo-inbox.sh` làm script của event hook,
   prompt worker lấy từ `hooks/zalo-inbox-worker.md`.

## Cấu trúc

| File | Nội dung |
| --- | --- |
| `bin/zalo.py` | Helper Bot API: `getme`, `updates`, `send`, `send-photo`, `send-file`, `typing`, `sent-check`, `sent-mark`, `history`, `history-append` (chỉ dùng thư viện chuẩn; thoát mã lỗi khi API trả `ok:false`) |
| `poller/zalo_poller.py` | Service bắt tin liên tục: long-poll, lưu queue trước khi lọc, chống trùng, heartbeat |
| `poller/zalo-poller.service` | Unit systemd cho poller (điền tên bot, id chủ bot, đường dẫn) |
| `poller/ensure-poller.sh` | Script cài/hồi sinh service, chạy lại nhiều lần vẫn an toàn; cũng là điểm vào của cron phục hồi |
| `hooks/zalo-inbox.sh` | Script hook: đánh thức + giám sát (đánh thức worker, hồi sinh poller, poll dự phòng) |
| `hooks/zalo-inbox-worker.md` | Prompt của worker trả lời tin và nhắc việc |
| `docs/CONNECTOR.md` | Tài liệu connector: credential, lệnh, xử lý lỗi |
| `docs/POLLING.md` | Runbook polling: thiết kế hook, luật nhóm, phương án dự phòng |
| `connector.yaml` | Khai báo custom connector `custom.zalo` |
