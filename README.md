# SubFlow — Phụ đề & Thuyết minh AI trực tiếp theo từng ứng dụng (Windows 10/11)

**SubFlow** là ứng dụng nguồn mở cho Windows 10 (build 20348+) và Windows 11, cho phép bạn **thu âm thanh tách riêng từ đúng 1 ứng dụng đang mở** (Chrome, Brave, Edge, VLC, PotPlayer, Discord… — bỏ qua hoàn toàn âm thanh từ các app khác) và hiển thị **phụ đề nổi trực tiếp** kèm **thuyết minh giọng đọc tiếng Việt / tiếng Anh** với độ trễ siêu thấp (~0.5–0.6 giây trên GPU NVIDIA).

---

## ✨ Tính năng nổi bật

- **🎯 Tách âm thanh riêng từng ứng dụng (WASAPI Root Process-Tree Loopback):**
  - Mở 2 video trên 2 ứng dụng khác nhau → chọn đúng app bạn muốn dịch, bỏ qua hoàn toàn tiếng từ app còn lại.
  - **Đổi ứng dụng tức thì (Hot-Swap):** Đang chạy ở Brave, chọn sang VLC là đổi nguồn nghe ngay trong `<0.2s` không cần bấm Dừng.
  - **Tự kết nối lại** nếu bạn tắt rồi mở lại ứng dụng đang nghe.
- **⚡ Phụ đề Streaming trực tiếp & siêu chuẩn:**
  - Chạy **Hybrid miễn phí 100% (không cần API Key)**: `faster-whisper` (tự tăng tốc GPU NVIDIA CUDA hoặc CPU) + dịch đa máy chủ giữ kết nối sẵn (~80ms).
  - Hỗ trợ thêm **Offline 100%** và các chế độ **Online AI** (Gemini, Groq Whisper-v3-Turbo, OpenAI).
  - Hiển thị **Tiếng Việt / Tiếng Anh / Ngôn ngữ gốc / Song ngữ**.
  - **Lọc nhạc nền (Voice-Band Pre-Emphasis + Adaptive VAD)** & **Smart Valley-Cut** (tách câu theo khe nghỉ tự nhiên, không cắt đôi chữ).
- **🔊 Thuyết minh đa giọng theo nhân vật (như phim lồng tiếng):**
  - **🎭 Chế độ Đa giọng Xem Phim:** Tự nhận diện cao độ giọng ($F_0$) của từng nhân vật chỉ trong ~2ms để tự đổi giữa **Giọng Nam trầm / Giọng Nam / Giọng Nữ**, đồng thời tự tách câu ngay khi 2 nhân vật Nam – Nữ đối đáp nhau.
  - Tự gom các mảnh lời nói của cùng 1 nhân vật thành **câu hoàn chỉnh**, dịch lại nguyên câu để ngữ pháp trôi chảy rồi mới đọc.
  - Giữ nguyên tông giọng tự nhiên khi tăng tốc (`1.15x / 1.25x / 1.40x`) bằng `ffmpeg atempo`.
  - Hỗ trợ **Giọng AI Nam Minh / Hoài My** và **Google Dịch đa giọng siêu nhanh (~0.32s)** với cơ chế tự động chuyển mạch dự phòng.
  - **Không bao giờ vọng tiếng (Zero Echo)** vì SubFlow không thu âm thanh của chính nó.
- **🖱 Khung phụ đề xuyên chuột & Phím tắt toàn cục:**
  - `Alt + R` — Bắt đầu / Dừng tạo phụ đề
  - `Alt + S` — Ẩn / Hiện khung phụ đề nổi
  - `Alt + L` — Bật / Tắt chế độ **Khóa xuyên chuột (Win32 Click-Through)** để bấm nút video bên dưới thoải mái
- **💾 Xuất phụ đề `.SRT` chuẩn & `.TXT`**, tích hợp nút **`🧪 Kiểm tra & Tối ưu`** và tự động cập nhật lõi AI mỗi 7 ngày.

---

## 🚀 Hướng dẫn cài đặt 1-Click (Không cần cài Python trước!)

### Yêu cầu
- Windows 10 (build 20348 trở lên) hoặc Windows 11 *(không cần tự cài Python trước — bộ cài sẽ tự động tải & cài Python 3 nếu máy chưa có)*

### Cài đặt nhanh
1. Tải mã nguồn về máy (**Code → Download ZIP** rồi giải nén, hoặc `git clone`).
2. Nhấp đúp vào **`Install_SubFlow.bat`**:
   - Nếu máy **chưa có Python 3**, file sẽ tự động tải & cài Python 3.12 chính chủ (mất ~30–60 giây) rồi tự mở **SubFlow Setup**.
3. Trong cửa sổ **SubFlow Setup**, nhấn nút **`⬇ Cài đặt ứng dụng SubFlow`**:
   - Tự động cài toàn bộ thư viện AI (`requirements.txt`) và tăng tốc GPU NVIDIA CUDA (nếu máy có card rời NVIDIA).
   - Tự động tạo biểu tượng **SubFlow** ngoài **Desktop** và **Start Menu** (có thể ghim thẳng xuống thanh Taskbar).
4. Bấm **`▶ Mở SubFlow ngay`** để sử dụng!

*(Ngoài ra, ngay trên thanh tiêu đề trong app cũng có sẵn nút **`📥 Cài đặt App`** để mở lại trình cài đặt / gỡ cài đặt bất cứ lúc nào).*

---

## 📁 Cấu trúc mã nguồn gọn nhẹ
- `Install_SubFlow.bat` — Trình cài đặt 1-click (tự cài Python 3 nếu máy chưa có)
- `run_subflow.bat` — Mở nhanh SubFlow
- `requirements.txt` — Danh sách thư viện AI cần thiết
- `core/` — Toàn bộ mã nguồn xử lý (`app.py`, `audio_capture.py`, `engines.py`, `tts_player.py`, `overlay.py`, `installer.py`, `benchmark.py`, `updater.py`, `subflow.ico`)

## 📜 Giấy phép
Phát hành theo giấy phép [MIT License](LICENSE).
