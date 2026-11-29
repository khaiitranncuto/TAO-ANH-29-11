# TOOL V1 RING — Python Web

Ứng dụng Python/Flask quản lý các profile Google Flow, hàng đợi prompt, ảnh kết quả và dự án audio/video.

## Cơ chế Flow hiện tại

Mỗi account sử dụng một profile Chromium, cổng runtime và proxy riêng. Python dùng **Playwright trực tiếp** để tìm tab Flow, đặt model, tỷ lệ và số ảnh, nhập prompt, bấm Generate, theo dõi ảnh và lưu kết quả. Các profile đang có tiếp tục dùng phiên Google đã đăng nhập. Trình duyệt do tool mở chạy với extension tắt.

Khi account vào luồng, tool dùng lại dự án Flow đã có ô prompt hoặc mở dự án từ trang chủ đang hiển thị. Tool giữ tab và kết nối Playwright để gửi các prompt tiếp theo và tải ảnh cho đến khi luồng trả account. Khi khởi động thất bại, chỉ thử profile tạm nếu xác nhận được PID trình duyệt khác đang giữ chính xác đường dẫn profile gốc, cấu hình cho phép và account không bị cách ly. Lỗi đăng nhập, proxy, CAPTCHA hoặc bất thường không phải lý do để clone. Có thể tắt profile tạm trong cấu hình.

Hai chế độ cửa sổ:

- **Thu nhỏ trên Taskbar**: mở bằng SW_SHOWMINNOACTIVE, không SW_HIDE/cloak. Chỉ xác nhận MINIMIZED_TASKBAR khi đọc được HWND thật với visible=true, minimized=true và cloaked=0. Đầu mỗi prompt kiểm tra lại và phục hồi cửa sổ cũ nếu còn bị ẩn. Mỗi account có AppUserModelID riêng. Cách Windows trình bày/ghim biểu tượng phụ thuộc cài đặt Taskbar.
- **Ẩn nền hoàn toàn**: chạy trên WinSta0/SuperImageFlowWorker. Khi batch cần mở trình duyệt mới, tool mở tab trắng, kết nối Playwright rồi vào Flow. Nếu lần điều hướng đầu lỗi, tool thử URL Flow dự phòng một lần trong cùng tab. Nếu không tạo được desktop riêng thì báo lỗi. Cần dừng batch trước khi đổi chế độ hoặc mở account đang chạy ẩn lên Taskbar.

API state có window_actual và window_verified cho cửa sổ trên desktop tương tác. Báo cáo ghi taskbar_verified/taskbar_failed.

Tool giữ prompt để kiểm tra khi Flow có thể đã nhận yêu cầu nhưng chưa xác định được kết quả, hoặc đã tạo ảnh mà chưa lưu được file. Bước **Đã xử lý** kiểm tra phiên và cảnh báo trực tiếp trên trang. Nút **Refresh All** xóa lỗi và thời gian nghỉ đã lưu cho account đủ điều kiện.

Mỗi lượt ghi báo cáo JSON theo đường dẫn `%LOCALAPPDATA%/FlowLinkTest_v09/reports/<run_id>/image_generation_report.json`. Báo cáo ghi cấu hình, vòng đời task/card, lỗi trước/sau khi gửi prompt và kết quả từng account. Nút **Báo cáo lượt gần nhất** tải file.

## Tính năng

- Pool account ACTIVE/dự phòng từ 1–10 luồng, phụ thuộc số account READY thực tế.
- Giãn cách gửi dùng chung. Nhập `5` để tool chọn ngẫu nhiên 5–8 giây trước khi account tiếp theo nhập prompt. Có thể nhập khoảng riêng trong giới hạn 5–180 giây.
- Các account chờ ảnh song song. Sau khi lưu ảnh thành công, mỗi account nghỉ 3 giây trước khi lấy prompt tiếp. Account lỗi được luân chuyển theo danh sách dự phòng.
- Chọn model, tỷ lệ ảnh và 1–4 output.
- Phát hiện ảnh trùng bằng candidate key và SHA-256 trước khi tính thành công.
- Hai chế độ cửa sổ: hidden desktop và minimized taskbar.
- Proxy và thông tin xác thực lưu riêng theo profile; mật khẩu được bảo vệ bằng Windows DPAPI.
- Dự án gồm `01_AUDIO`, `02_IMAGE` và `prompts.json`.
- Tách audio bằng FFmpeg và xuất video dự án.
- Chỉ hỗ trợ Google Flow; không chứa đường chạy Grok.

## Chạy ứng dụng

Trong mục **Releases**, tải `TOOL-V1-RING-Setup.exe` và chạy bộ cài. Sau khi cài, mở biểu tượng **TOOL V1 RING** trên Desktop. Giao diện mở trong cửa sổ ứng dụng riêng.

Bộ cài có Python, FFmpeg và thư viện. Máy thiếu WebView2 sẽ được chạy trình cài Microsoft. Lần mở đầu cần mạng và đủ dung lượng để chuẩn bị model Kokoro, VieNeu, xóa logo, Ollama và `qwen3:4b`. Màn hình chuẩn bị hiển thị trạng thái và nút thử lại khi lỗi. Windows có thể yêu cầu quyền cài các phần mềm bổ sung. Tài khoản Flow do người dùng đăng nhập.

Để chạy từ mã nguồn:

```powershell
.\apply.bat
```

Dashboard chạy tại `http://127.0.0.1:5050`. Dữ liệu account nằm tại `%LOCALAPPDATA%\FlowLinkTest_v09`.

Trong tab **Tạo và tách audio**, chọn giọng và số luồng trước khi tạo file audio và SRT từ TXT. Kokoro và VieNeu tải tài nguyên cần thiết ở lần dùng đầu rồi tạo giọng trên máy. Edge TTS dùng mạng và bắt đầu các lượt cách nhau ít nhất 4 giây.

Trong tab **Đầu vào**, mỗi file TXT có giọng và style riêng. **Tạo nhanh** xử lý từng file đến khi xuất video thành công rồi mới bắt đầu file sau. Bấm **Tiếp tục** để chạy lại từ bước đang dở.

Audio giọng đọc và SRT mặc định nằm trong `00_VOICE` của dự án. Khi chọn **Nơi xuất audio**, file audio tạo giọng thủ công được lưu vào thư mục riêng. Trong bảng kết quả tách audio, nút **Sửa lời** cho phép sửa nội dung, chọn giọng và tạo lại từng đoạn. Giọng đánh sao đồng bộ giữa hàng đợi TXT, phần tạo giọng và phần sửa đoạn.

Style **AI local** sử dụng Ollama trên máy với model mặc định `qwen3:4b`. Đăng nhập Google Flow trên trình duyệt của máy chạy tool để tạo ảnh.

## Cấu trúc chính

- `app.py`: backend, hàng đợi, profile/account và kết nối Playwright.
- `flow_direct.py`: thao tác và theo dõi ảnh trực tiếp trên Flow. Tool đọc phần xử lý DOM dùng chung từ `flow_extension/flow-content.js`.
- `browser_watchdog.py`: đóng đúng browser profile của tool khi backend thoát.
- `templates/index.html`, `static/`: dashboard.
- `tests/`: kiểm thử scheduler, extension bridge, ảnh, UI và xuất video.
