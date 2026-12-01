# XD Downloader — دانلودر ویدیو از ۱۰۰۰+ سایت (ربات تلگرام)

ربات تلگرام شخصی برای دانلود ویدیو/صدا از یوتیوب، X، اینستاگرام، تیک‌تاک، ردیت و هر سایتی که yt-dlp ساپورت کنه.

**موتور:** yt-dlp (همون موتور ReClip) + ffmpeg  
**رابط:** ربات تلگرام با انتخاب کیفیت (اینلاین کیبورد)

---

## 🚀 نصب روی هاست شخصی

### پیش‌نیازها
```bash
sudo apt update && sudo apt install -y ffmpeg python3 python3-pip
```

### ۱. کلون کن
```bash
git clone https://github.com/aparouz3/xd-downloader.git
cd xd-downloader
```

### ۲. وابستگی‌ها
```bash
pip3 install -r requirements.txt
```

### ۳. توکن ربات
```bash
echo "YOUR_BOT_TOKEN_HERE" > token.txt
# یا از طریق ENV:
export XD_BOT_TOKEN="YOUR_BOT_TOKEN_HERE"
```

### ۴. آیدی کاربر خودت
```bash
export ALLOWED_USER_ID="5669842121"
# یا داخل bot.py خط ALLOWED_USER_ID رو عوض کن
```

### ۵. اجرا (تست)
```bash
python3 bot.py
```

### ۶. سرویس دائمی (systemd)
```bash
sudo cp xd-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now xd-bot.service
```

---

## 📱 استفاده

- یه لینک بفرست به ربات → کیفیت رو انتخاب کن → ویدیو تحویل بگیر
  - **480p / 720p / 1080p / Best**
- `/mp3 <لینک>` → فقط صدا (بدون انتخاب کیفیت)

---

## 🪄 حالت مهمان (Guest Mode — Bot API 10.0)

از Bot API 10.0 تلگرام این امکان اضافه شده که ربات توی چت‌هایی که **عضو نیست** هم با منشن‌شدن (`@username`) یک پیام بفرسته. مثلاً توی پیوی با یک دوست، ربات رو منشن می‌کنی و همون‌جا جواب می‌ده.

### فعال‌سازی
1. برو به [`@BotFather`](https://t.me/botfather) → دکمهٔ **Mini App** / `/mybots` → ربات → *Bot Settings* → **Guest Mode** رو روشن کن.
2. مطمئن شو `python-telegram-bot` نسخهٔ **۲۲.۸ یا بالاتر** نصبه:
   ```bash
   pip3 install -U "python-telegram-bot>=22.8"
   sudo systemctl restart xd-bot
   ```

### رفتار
- توی چت مهمان، ربات فقط **یک** پیام می‌فرسته و به تاریخچهٔ چت دسترسی نداره.
- اگر همون لینک قبلاً توی پیوی دانلود شده باشه، فایل با `file_id` **مستقیم توی همون چت** فرستاده می‌شه.
- در غیر این صورت پیام «لینک دریافت شد» + دکمهٔ **📥 دریافت در پیوی** می‌فرسته؛ با زدن دکمه، دیپ‌لینک امن (`?start=g_...`) باز می‌شه و دانلود با همون فلوی همیشگی (انتخاب کیفیت / حالت سریع) توی پیوی انجام می‌شه.
- لینک دیپ‌لینک یک‌بارمصرف و محدود به همون کاربره (پیش‌فرض ۱ ساعت اعتبار).
- فقط `ALLOWED_USER_ID` (یا `XD_GUEST_ALLOWED_IDS`) می‌تونه ربات رو صدا کنه؛ بقیه بی‌پاسخ می‌مونن.

---

## ⚙️ متغیرهای محیطی

| متغیر | پیش‌فرض | توضیح |
|---|---|---|
| `XD_BOT_TOKEN` | (اجباری) | توکن ربات از @BotFather |
| `ALLOWED_USER_ID` | `5669842121` | فقط این کاربر می‌تونه استفاده کنه |
| `XD_DOWNLOAD_DIR` | `./downloads` | محل ذخیره موقت فایل‌ها |
| `XD_GUEST_MODE` | `1` | حالت مهمان (منشن در چت‌های دیگر) روشن/خاموش |
| `XD_GUEST_ALLOW_GROUPS` | `0` | اجازهٔ منشن در گروه‌ها (پیش‌فرض فقط چت شخصی) |
| `XD_GUEST_DIRECT` | `1` | ارسال مستقیم فایل کش‌شده به‌جای لینک، وقتی `file_id` موجوده |
| `XD_GUEST_DENY_NOTICE` | `0` | پاسخ «ربات خصوصیه» به کاربرهای غیرمجاز |
| `XD_GUEST_ALLOWED_IDS` | `ALLOWED_USER_ID` | آیدی‌های مجاز برای صدا زدن ربات (با کاما جدا شوند) |
| `XD_GUEST_TOKEN_TTL` | `3600` | اعتبار لینک مهمان به ثانیه |

---

## 🔒 امنیت

- فقط `ALLOWED_USER_ID` مجاز به استفاده از رباته
- فایل‌های دانلود شده بعد از ارسال پاک میشن
- توکن در `XD_BOT_TOKEN` یا `token.txt` (به git نمی‌ره)
- لینک‌های مهمان یک‌بارمصرف و وابسته به آیدی کاربرن

---

## 📄 لایسنس
MIT