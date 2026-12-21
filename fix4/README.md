# VG7 · fix4 | Hướng dẫn bàn giao và nghiệm thu

Bản ngày 21/12/2026. Gói mã nguồn dùng cho cài mới và nghiệm thu. Không kèm dữ liệu khách hàng, mật khẩu mặc định hoặc khóa dịch vụ. Xem Kiem_thu.md để biết phạm vi đã chạy.

## 1. Chạy trên một máy

Cài Python 3.12 có pip và venv. Giải nén toàn bộ vào thư mục được phép ghi. Lần đầu cần Internet để cài thư viện.

- Windows dùng start.bat. Nếu trình duyệt chưa mở, chờ dòng Uvicorn running rồi vào http://127.0.0.1:8080.
- Linux hoặc macOS chạy bash start.sh, sau đó mở http://127.0.0.1:8080.
- Giữ cửa sổ máy chủ mở. Nhấn Ctrl+C để dừng. Hai script chỉ lắng nghe trên máy cục bộ. Dùng nhất quán một địa chỉ để trình duyệt giữ liên kết thiết bị.

Khởi tạo tài khoản chủ với tên ít nhất 3 ký tự và mật khẩu dài, riêng biệt. Mã khởi tạo chỉ cần nhập nếu đã đặt G7_SETUP_TOKEN. Trong trang quản trị, chọn **Cấp công ty mới**, điền mã công ty và tài khoản giám đốc. Đăng xuất tài khoản chủ rồi đăng nhập tài khoản giám đốc vừa tạo để sử dụng kho. Tài khoản chủ chỉ có giao diện quản trị các công ty.

## 2. Quy trình nghiệm thu

1. Giám đốc tạo tài khoản kho, kỹ thuật, kế toán và nhân viên. Kiểm tra quyền bằng từng tài khoản. Thời hạn bằng 0 nghĩa là vô hạn. Đổi trình duyệt cần mã chuyển máy do chủ cấp. Mã mới thay mã chưa dùng trước đó. Khi chuyển thành công, phiên cũ hết hiệu lực.
2. Tạo thiết bị trong Danh mục. Mỗi mã chỉ dùng một lần trong một công ty. Kho chính được tạo sẵn. Tạo đợt kiểm kê để nhập số đầu kỳ. Nhập tổng số đang quản lý, kể cả máy đang đi show và máy hỏng. Nhập 0 cho dòng không có hàng. Lưu và đối chiếu. Nếu kho biến động giữa chừng, tạo đợt mới.
3. Tạo show, chọn người phụ trách, thời gian và danh sách thiết bị. Kiểm tra thiếu hàng. Kiểm tra trùng lịch có tính các show đã chốt hoặc đang chuẩn bị có đủ giờ bắt đầu và kết thúc. Kết quả là cảnh báo theo tồn hiện tại. Khi xuất kho, hệ thống kiểm tra lại số khả dụng.
4. Lập phiếu xuất từ show, chọn kho. Kho duyệt, kỹ thuật duyệt, kho xuất. Kiểm tra biên bản tự tạo và xác nhận bàn giao. Trả đúng kho đã xuất. Nếu thiếu máy, chỉ nhập số thực nhận. Phần còn lại vẫn đang xuất. Khi có cả máy tốt và hỏng cùng mã, lập hai phiếu trả riêng và xác nhận lần lượt.
5. Khi báo sửa, chọn đúng nguồn máy. Máy đã nhập trả hỏng được lấy từ số hỏng chưa lập phiếu. Máy đang khả dụng được trừ khỏi số sẵn sàng. Tiếp nhận, hoàn thành rồi thủ kho hoặc giám đốc xác nhận kiểm đạt. Thiết bị không sửa được vẫn thuộc số hỏng.
6. Mua sắm đi qua xử lý kế toán, duyệt, thanh toán, kiểm nhận. Nếu chưa có mã thiết bị, tạo mã trước khi nhận hàng. Mỗi phiếu nhận đủ một lần. Tách đề nghị từ đầu nếu giao nhiều đợt. Thủ kho được kiểm nhận nhưng không được duyệt tài chính.
7. Đối chiếu tổng = khả dụng + đang xuất + hỏng. Tải báo cáo, kiểm tra thẻ kho. Chủ tải bản sao .db, giám đốc chỉ xuất JSON theo công ty. Bản JSON không dùng để phục hồi toàn hệ thống.

## 3. Triển khai trên máy chủ

Dùng một tiến trình Uvicorn cho mỗi tệp SQLite. Đặt HTTPS trước ứng dụng. Giới hạn truy cập khi khởi tạo. Đặt G7_SETUP_TOKEN bằng chuỗi ngẫu nhiên riêng trước khi chạy Docker hoặc Procfile. Không đưa giá trị vào mã nguồn. Đặt G7_COOKIE_SECURE=1 khi dùng HTTPS. Chỉ cấu hình FORWARDED_ALLOW_IPS cho proxy tin cậy. Giới hạn yêu cầu tại proxy vì bộ đếm trong ứng dụng được đặt lại khi khởi động. Không dùng nhiều bản sao ứng dụng trên cùng SQLite.

Ví dụ trên Linux sau khi đã cấu hình biến môi trường G7_SETUP_TOKEN, với proxy HTTPS chạy trên máy chủ

```sh
docker build -t vg7:fix4 .
docker volume create vg7_data
docker run -d --name vg7 --restart unless-stopped -p 127.0.0.1:8080:8080 -e G7_SETUP_TOKEN -v vg7_data:/app/data vg7:fix4
```

Kiểm tra quyền ghi UID 10001 cho thư mục gắn vào container. Khi triển khai bằng Procfile, đặt G7_DATA_DIR trên ổ bền vững và bật cookie HTTPS. Không dùng ổ tạm cho dữ liệu khách hàng.

## 4. Dịch vụ tùy chọn

Trong Cài đặt, nhập Bot Token, Chat ID và webhook secret gồm 16–256 chữ, số, dấu gạch ngang hoặc gạch dưới. Khi đăng ký setWebhook với Telegram, dùng URL HTTPS hiển thị và cùng giá trị secret_token. Bật Telegram, gửi thử từng nhóm. Dùng bot riêng cho từng công ty. Không công khai token hoặc bản sao lưu.

Chọn none cho AI ngoại tuyến. Nếu dùng Gemini hoặc OpenAI, nhập đúng tên mô hình tài khoản hỗ trợ cùng API key. Chỉ bật khi khách hàng đồng ý gửi dữ liệu tổng hợp cho nhà cung cấp. Thử câu hỏi và xem trường provider để phân biệt trả lời trực tuyến với dự phòng ngoại tuyến. Camera QR cần trình duyệt hỗ trợ và quyền camera. Có thể nhập mã thủ công.

## 5. Sao lưu, nâng cấp và phục hồi

Tải bản sao .db trong trang chủ phần mềm. Bảo vệ file như dữ liệu mật vì có thông tin của tất cả công ty và cấu hình dịch vụ. Lưu bản sao ngoài máy chủ định kỳ. Khi nâng cấp, giữ nguyên bản cũ và kiểm thử trên bản sao. Không chép đè tệp đang mở hoặc trộn các file WAL của hai bản.

Dừng máy chủ. Chỉ dùng bản sao đáng tin cậy. Trong thư mục ứng dụng chạy lệnh sau với tên đích chưa tồn tại.

```sh
python restore.py backup.db data/restored.db
```

Thư mục đích cần có sẵn. Công cụ kiểm tra SQLite, tạo tệp mới và vô hiệu hóa phiên đăng nhập cùng mã chuyển máy chưa dùng. Đặt G7_DB_PATH trỏ tới đường dẫn tuyệt đối của file mới, khởi động lại, kiểm tra đăng nhập, tổng kho và lịch sử giao dịch. Nếu cần quay lại, dừng máy chủ và trả G7_DB_PATH về đường dẫn trước đó với phiên bản phần mềm tương ứng.

Khi dùng dữ liệu fix3, đối chiếu mã trùng, tồn ảo, giao dịch thiếu liên kết và phiếu sửa cũ chưa có kho trước khi vận hành. Bản này không tự suy đoán số liệu thực tế hoặc xóa dữ liệu lịch sử. Tạo lại đợt kiểm kê cũ chưa đóng. Nút xóa demo cũ đã gỡ vì không phân biệt giao dịch thật. Dùng cơ sở dữ liệu riêng cho thử nghiệm.
