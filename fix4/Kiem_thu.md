# Biên bản kiểm thử nội bộ VG7 fix4

Ngày 21/12/2026 · Linux · Python 3.12.16 · FastAPI 0.115.6 · Uvicorn 0.32.1 · qrcode 8.0 · Pillow 11.0.0. Dữ liệu thử được tạo mới trong thư mục tạm.

## Kết quả

- regression.py đạt 131 lượt kiểm tra phản hồi HTTP cùng các điều kiện nghiệp vụ. Con số này đếm yêu cầu HTTP, gồm cả lỗi dự kiến, không phải số lỗi hoặc tỷ lệ bao phủ.
- browser_smoke.py đạt kiểm tra Chromium qua máy chủ Uvicorn. Đã thao tác khởi tạo, đăng nhập giám đốc, kiểm kê 6 máy, xuất 1, trả 1, mua thêm 1, báo hỏng và sửa đạt. Cuối luồng có 7 máy khả dụng. Đã mở các trang chính ở kích thước 390 × 844. Công ty và mặt hàng mẫu được tạo qua API.
- Kiểm tra cú pháp JavaScript, script Bash, phụ thuộc Python và tham chiếu Python chưa định nghĩa đều đạt. Đã kiểm tra tính toàn vẹn của bản sao SQLite và phục hồi thử sang đường dẫn mới.

| Lỗi trong báo cáo fix3 | Nội dung kiểm tra ở fix4 |
|---|---|
| 001–003 | Khởi tạo, từ chối người phụ trách khác công ty, chặn trả vượt số đã xuất |
| 004–006 | Xem, lưu, đối chiếu kiểm kê, từ chối đối chiếu lần hai |
| 007–009 | Xử lý đề nghị, duyệt, thanh toán và thủ kho nhập hàng đúng một lần |
| 010–012 | Xác nhận sửa đạt, giới hạn báo cáo chi phí, từ chối mã trùng |
| 013–015 | Chặn phiếu rỗng, số âm và thao tác bỏ bước sửa chữa |
| 016–018 | Chặn vai trò sai, định mức sai kiểu và danh mục rỗng |
| 019–021 | Kiểm tra show, kho và bản ghi không tồn tại |
| 022–024 | Thu hồi phiên cũ, lọc dữ liệu AI, kiểm tra thiết bị trả về sau đăng nhập |

## Chạy lại

Trong môi trường Python 3.12 riêng, mở thư mục đã giải nén và chạy lần lượt

```sh
python -m pip install -r requirements-test.txt
python regression.py
python -m playwright install chromium
python browser_smoke.py
```

Có thể đặt CHROMIUM_BIN trỏ tới trình duyệt Chromium đã cài thay cho bước tải trình duyệt. Chạy từng script độc lập, không dùng python -O vì sẽ bỏ các lệnh assert.

## Điều kiện nghiệm thu tại nơi triển khai

- Chưa chạy trực tiếp trên Windows, Docker, điện thoại thật hoặc máy chủ của khách. Cần thử HTTPS, lưu bền vững sau khi khởi động lại, camera, in QR và kết nối từ mạng sử dụng thực tế.
- Telegram và Gemini dùng phản hồi mô phỏng. Chưa xác minh gửi nhận trực tiếp, OpenAI trực tuyến, khóa dịch vụ, cấu hình webhook công khai hoặc hạn mức thực tế.
- Chưa kiểm thử tải đồng thời, phục hồi dữ liệu lịch sử của khách hoặc đánh giá bảo mật độc lập. Định danh thiết bị dựa vào trình duyệt, không phải IMEI phần cứng. Không có chứng nhận hệ thống hết lỗi.
- Trước khi chuyển dữ liệu thật, đại diện kho và kế toán cần xác nhận cách tính tổng kiểm kê và việc nhận hàng đủ một lần. Lưu bản sao trước chuyển đổi và so sánh số dư sau chuyển đổi.
