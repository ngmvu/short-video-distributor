# Tự deploy lên server khi `git push` (GitHub Actions + self-hosted runner)

Sau khi cài xong, mỗi lần push lên `feat/telegram-account-server-control` hoặc `main`:

1. GitHub giao job cho runner trên máy server (vài giây sau khi push).
2. `scripts/deploy.py` kiểm tra server đang ở đúng nhánh đó và không có file sửa tay.
3. Chạy unit test trên commit mới trong thư mục tạm. Test lỗi thì **giữ nguyên bản cũ** và báo Telegram.
4. Nếu đang có job tạo video thì chờ xong (tối đa 45 phút), rồi `git pull` (chỉ fast-forward).
   `requirements.txt` đổi thì tự `pip install`.
5. Restart dashboard + bot Telegram, giống nút 🖥 Server → Restart. Bot nhắn
   "✅ Server đã khởi động lại · 🚀 Deploy abc1234: …".

Lịch sử và log từng lần deploy xem ở tab **Actions** trên GitHub. Muốn chạy lại thì bấm **Re-run**,
hoặc vào **Deploy to bot server → Run workflow**.

`.env`, `auth.json`, `yt_token.json`, `client_secret.json` và `storage/` nằm trong `.gitignore` nên không bị đụng tới.

---

## Cài đặt (làm 1 lần trên máy server)

### 1. Dọn code trên server

```powershell
cd <thư mục dự án trên server>
git status
```

- Nhánh phải là nhánh bạn push lên (vd `feat/telegram-account-server-control`).
- **Không còn file sửa tay** (`modified:`). Nếu có: muốn giữ thì commit & push; nếu là bản cũ đã có
  trên GitHub thì `git checkout -- <file>`. Deploy sẽ từ chối chạy khi còn file sửa tay.
- Lệnh `git pull` chạy được không cần nhập mật khẩu (runner dùng chung đăng nhập git của user này).

### 2. Tạo runner trên GitHub

GitHub → repo → **Settings → Actions → Runners → New self-hosted runner** → chọn **Windows**, **x64**.
Làm theo các lệnh trang đó đưa ra (tải + giải nén vào `C:\actions-runner`). Ở bước `config.cmd`, thêm
label `video-server` và **không** cài dạng service:

```powershell
cd C:\actions-runner
.\config.cmd --url https://github.com/<owner>/<repo> --token <TOKEN-trên-trang> --name bot-server --labels video-server --unattended
```

> **Vì sao không chạy dạng Windows Service?** Service chạy ở "session 0" bằng tài khoản hệ thống:
> bot restart từ đó sẽ không mở được Chrome có giao diện cho Google Flow / Facebook, không dùng được
> profile và đăng nhập git của bạn. Chạy runner bằng chính user đang đăng nhập thì bot chạy y như khi
> bạn tự mở `run_dashboard.ps1`.

### 3. Cho runner tự chạy khi đăng nhập Windows

```powershell
schtasks /Create /TN "GitHub Actions Runner" /TR "C:\actions-runner\run.cmd" /SC ONLOGON /RL LIMITED /F
schtasks /Run /TN "GitHub Actions Runner"
```

Trên GitHub → Settings → Actions → Runners phải thấy `bot-server` **Idle** (màu xanh).
Máy server cần bật auto-login hoặc luôn đăng nhập sẵn (giống khi chạy bot bây giờ).

### 4. Khai báo thư mục dự án

GitHub → **Settings → Secrets and variables → Actions → Variables → New repository variable**:

- Name: `DEPLOY_DIR`
- Value: đường dẫn đầy đủ tới dự án trên server, vd `E:\Dev\AUTOMATION\short-video-distributor`

### 5. Chạy thử

GitHub → **Actions → Deploy to bot server → Run workflow** (chọn đúng nhánh). Log sẽ ghi
"Đã ở commit mới nhất … không có gì để deploy" nếu server đã mới, hoặc chạy test → pull → restart.

Chạy tay trên server (không qua GitHub) cũng được:

```powershell
.venv\Scripts\python scripts\deploy.py --branch feat/telegram-account-server-control
```

Tùy chọn: `--skip-tests`, `--no-restart`, `--wait-minutes 20`.

---

## Bảo mật

- Workflow chỉ chạy khi **push** hoặc bấm tay — không chạy với Pull Request từ người ngoài.
- Self-hosted runner chạy code của repo trên máy bạn. Nếu repo đang **public**, nên chuyển sang
  **private** (Settings → General → Danger Zone) để không ai lợi dụng được runner.
- Token runner chỉ dùng lúc `config.cmd`; không lưu vào repo.
