# Luma — Real-time Movie Subtitle Translator (Windows 11)

โปรแกรมแปลซับไตเติลภาพยนตร์และซีรีส์บนหน้าจอแบบเรียลไทม์สำหรับ Windows 11 ใช้ Windows Media OCR (`winocr`) บน CPU เพื่อความเบาและเร็ว ร่วมกับ `mss` + `numpy` ตรวจจับการเปลี่ยนแปลงของภาพ และแปลภาษาไทยอย่างเป็นธรรมชาติด้วย **Google Gemini API (`google-genai`)** แสดงผลผ่านหน้าต่าง Overlay แบบคลิกทะลุได้ (Click-through) ที่ซ่อนตัวจากการแคปหน้าจอด้วย `SetWindowDisplayAffinity`

## โครงสร้างโปรเจกต์

- `main.py` — จุดเริ่มต้นโปรแกรม, หน้าต่าง Control Panel และ Worker Thread (`QThread`)
- `capture_ocr.py` — จับภาพเฉพาะกรอบด้วย `mss`, ตรวจจับความต่างพิกเซลด้วย `numpy`, และอ่านข้อความด้วย `winocr`
- `translator.py` — เชื่อมต่อ `google-genai` (อ่าน `GEMINI_API_KEY` จาก `.env`), ระบบ Debounce 0.2 วินาที และ Cache ใน RAM
- `overlay.py` — หน้าต่าง Subtitle Overlay ไร้ขอบ อยู่บนสุดเสมอ คลิกทะลุได้ และซ่อนจาก `mss` ด้วย `SetWindowDisplayAffinity(hwnd, 0x00000011)`
- `selector.py` — หน้าต่างโปร่งแสงเต็มจอสำหรับลากเลือกกรอบซับ (รองรับ DPI Scaling และหลายหน้าจอ)

---

## ความต้องการของระบบ

- **Windows 11** (หรือ Windows 10 เวอร์ชัน 2004 ขึ้นไป สำหรับ `WDA_EXCLUDEFROMCAPTURE`)
- **Python 3.10 ขึ้นไป**
- **Gemini API Key** จาก [Google AI Studio](https://aistudio.google.com/)
- **Windows Language Pack** สำหรับภาษาต้นฉบับที่ต้องการใช้ OCR (เช่น English, Japanese, Korean, Chinese)

---

## วิธีติดตั้ง

### 1. สร้างและเปิดใช้งาน Virtual Environment (`venv`)

เปิด PowerShell ในโฟลเดอร์โปรเจกต์แล้วรัน:

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

> หาก PowerShell แจ้งเตือนเรื่อง Execution Policy ให้รันคำสั่งนี้ก่อน 1 ครั้ง:
> ```powershell
> Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
> ```

### 2. ติดตั้งไลบรารีที่จำเป็น

```powershell
pip install --upgrade pip
pip install -r requirements.txt
```

### 3. ตั้งค่า API Key ในไฟล์ `.env`

คัดลอกไฟล์ `.env.example` เป็น `.env`:

```powershell
Copy-Item .env.example .env
```

จากนั้นเปิดไฟล์ `.env` แล้วใส่ Gemini API Key ของคุณแทนที่ `your_api_key_here`:

```env
GEMINI_API_KEY=AIzaSy...
```

> **หมายเหตุเรื่องโมเดล:** โปรเจกต์ตั้งค่าเริ่มต้นเป็น `gemini-3.5-flash-lite` (โมเดลรุ่นใหม่ที่เร็วและประหยัดที่สุดใน `google-genai >= 3.8.0` แทน `gemini-2.5-flash-lite` ที่เลิกใช้งานแล้ว) หากต้องการเปลี่ยนโมเดล เลือกได้จากในโปรแกรม หรือกำหนด `GEMINI_MODEL=...` ในไฟล์ `.env` ก็ได้ ค่าใน `.env` จะถูกใช้เมื่อเปิดโปรแกรมครั้งถัดไปหลังเพิ่มหรือแก้ค่านั้น หากเลือกโมเดลในโปรแกรมภายหลัง จะใช้ตัวที่เลือกล่าสุด

---

## วิธีใช้งาน

1. รันโปรแกรม:
   ```powershell
   python main.py
   ```
2. เปิดหนังหรือซีรีส์ที่ต้องการดู (ที่มีซับภาษาต้นฉบับบนจอ)
3. กดปุ่ม **"เลือกกรอบซับ (Select Region)"** แล้วคลิกลากเมาส์ครอบบริเวณที่ซับไตเติลปรากฏ
   - แนะนำให้ลากกรอบ **สูงพอสำหรับซับ 2 บรรทัด** และกว้างพอสำหรับประโยคยาว
   - กด `ESC` หรือคลิกขวาเพื่อยกเลิกการเลือกกรอบ
4. เลือก **ภาษาต้นฉบับ** ให้ตรงกับซับบนจอ (`en`, `ja`, `ko`, `zh-Hans`, `zh-Hant`)
5. กดปุ่ม **"เริ่มแปล"** — ซับภาษาไทยจะขึ้นทับตำแหน่งซับเดิมโดยอัตโนมัติ และคลิกเมาส์ทะลุไปยังหน้าต่างหนังได้ทันที
6. สามารถปรับ **ขนาดฟอนต์**, **ความทึบพื้นหลัง**, และ **ขยับตำแหน่งซับขึ้น/ลง** ได้แบบเรียลไทม์จาก Control Panel

---

## การแก้ปัญหาที่พบบ่อย (Troubleshooting)

### 1. แคปหน้าจอแล้วได้สีดำ / โปรแกรมเตือนว่าติด DRM (Netflix, Disney+, Prime Video ฯลฯ)

เบราว์เซอร์ส่วนใหญ่ใช้การเร่งความเร็วด้วยการ์ดจอ (Hardware Acceleration) ร่วมกับระบบป้องกัน DRM ทำให้โปรแกรมจับภาพหน้าจอ (`mss`) ได้ภาพสีดำสนิท วิธีแก้ไขคือ **ปิด Hardware Acceleration ในเบราว์เซอร์**:

- **Google Chrome:**
  1. ไปที่ `chrome://settings/system`
  2. ปิดตัวเลือก **"Use graphics acceleration when available"** (ใช้การเร่งความเร็วกราฟิกเมื่อพร้อมใช้งาน)
  3. กด **Relaunch** เพื่อรีสตาร์ตเบราว์เซอร์
- **Microsoft Edge:**
  1. ไปที่ `edge://settings/system`
  2. ปิดตัวเลือก **"Use hardware acceleration when available"**
  3. กด **Restart**
- **Mozilla Firefox:**
  1. ไปที่ `Settings` → `General` → หัวข้อ `Performance`
  2. เอาเครื่องหมายถูกออกที่ **"Use recommended performance settings"** และ **"Use hardware acceleration when available"**
  3. รีสตาร์ตเบราว์เซอร์

### 2. OCR แจ้งเตือนว่าไม่รองรับภาษาที่เลือก (`ja`, `ko`, `zh-Hans`, `zh-Hant`)

`winocr` ใช้เอนจิน OCR ของ Windows 11 ซึ่งต้องติดตั้งชุดภาษา (Language Pack) ในระบบก่อน:
1. เปิด **Settings** → **Time & language** → **Language & region**
2. กด **Add a language** แล้วค้นหาและติดตั้งภาษาที่ต้องการ (เช่น Japanese, Korean, Chinese)
3. รีสตาร์ตโปรแกรมแล้วลองใหม่อีกครั้ง
