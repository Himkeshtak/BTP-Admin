# Hb Admin — Server + Raspberry Pi touch-capture

This repo contains a small Flask admin web UI to upload and view haemoglobin-labelled video data, plus a Raspberry Pi script to capture video when a capacitive touch sensor is pressed and upload the resulting file with candidate metadata.

This README explains:
- Project overview and components
- Server setup (what the Flask app exposes and how to run it)
- Raspberry Pi Zero 2W setup, wiring and the `pi_touch_capture.py` script
- Example commands (testing, uploading, converting H264 to MP4)
- Security recommendations and troubleshooting

---

## Components

- `app.py` — Flask application (admin UI). Key existing endpoints:
  - `GET /` (dashboard, requires admin login)
  - `GET /login`, `POST /login` (admin login)
  - `GET /upload`, `POST /upload` (web UI video upload — protected)
  - `GET /view` (view stored records)
  - `POST /camera/frame` — accepts JPEG frames (multipart or raw bytes). Used for live MJPEG streaming.
  - `GET /camera/stream` — serves MJPEG multipart stream (protected)
  - `GET /live` — admin page that embeds the MJPEG stream

- `templates/` — the HTML templates (`base.html`, `index.html`, `upload.html`, `view.html`, `live.html`, `login.html`).

- `pi_scripts/pi_touch_capture.py` — Raspberry Pi script that:
  - Uses a capacitive touch sensor input GPIO to detect touch and release
  - Uses `libcamera-vid` to record H.264 video while touched
  - Uploads the recorded file either to your admin server (HTTP POST) or directly to Supabase Storage + inserts a row in the `haemoglobin_data` table

---

## Quick server setup (development)

1. Create a virtual environment and install requirements (PowerShell example):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r .\requirements.txt
```

2. Configure environment variables (create a `.env` file in the repo root):

```
SUPABASE_URL=<your-supabase-url>
SUPABASE_KEY=<your-supabase-key>
```

3. Run the Flask app for development:

```powershell
# from repo root
python .\app.py
```

4. Open the app at `http://127.0.0.1:5000` and log in with the credentials in `app.py` (these are dummy credentials — update before production).

Notes:
- `POST /camera/frame` accepts JPEG frames and is intended for live preview. The Pi script records a file and uploads it as a multipart `video` field — the server currently doesn't have an upload handler for that path; either configure the Pi to upload to an endpoint you add, or add the server-side endpoint described below.

---

## Example server-side upload endpoint (Flask)

If you want the Pi to upload completed video files directly to the Flask server, add an endpoint such as `/api/upload_video` which accepts a multipart `video` file and form fields for metadata. Example (paste into `app.py`):

```python
@app.route('/api/upload_video', methods=['POST'])
def api_upload_video():
    # NOTE: this endpoint is intentionally simple. Add token/auth and size checks for production.
    file = request.files.get('video')
    if not file:
        return ('Missing video file', 400)

    # Read candidate metadata fields
    candidate_id = request.form.get('candidate_id')
    candidate_name = request.form.get('candidate_name')
    hb_value = request.form.get('haemoglobin_value')

    # Save locally or upload to Supabase storage here.
    filename = f"uploads/{int(time.time())}_{file.filename}"
    file.save(filename)

    # Optionally upload to Supabase (use supabase client configured earlier)
    # supabase.storage.from_('videos').upload(filename, open(filename, 'rb'))

    return ('OK', 200)
```

If you add this endpoint, configure the Pi script to upload to `http://<server-ip>:5000/api/upload_video`. For security, add a shared token header (e.g., `Authorization: Bearer <token>`) and verify it in the endpoint.

---

## Raspberry Pi Zero 2W — hardware & wiring

- Suggested touch sensor: TTP223 or similar capacitive touch module (digital output). They are cheap and simple.
- Wiring (TTP223 -> Pi):
  - VCC -> 3.3V
  - GND -> GND
  - OUT -> GPIO pin (BCM numbering), e.g., `GPIO18` (pin 12)

Make sure you enable the camera and have `libcamera` installed and working: on Raspberry Pi OS Bullseye/Bookworm you can use `libcamera-vid`, `libcamera-jpeg`.

Enable the camera and test:

```bash
sudo raspi-config  # enable camera (if present)
libcamera-hello    # quick test of camera preview
```

---

## Raspberry Pi script: usage and modes

Path: `pi_scripts/pi_touch_capture.py`

Install dependencies on the Pi:

```bash
sudo apt update
sudo apt install -y libcamera-apps ffmpeg python3-pip
pip3 install requests supabase
```

Run the script in server upload mode (uploads recorded file to your Flask server):

```bash
sudo python3 pi_scripts/pi_touch_capture.py --mode server --server-url http://<SERVER_IP>:5000/api/upload_video --server-token <TOKEN> --candidate-id 123 --candidate-name "Alice"
```

Run in Supabase mode (uploads directly to Supabase storage and inserts DB row — requires SUPABASE_URL and SUPABASE_KEY):

```bash
sudo python3 pi_scripts/pi_touch_capture.py --mode supabase --supabase-url <SUPABASE_URL> --supabase-key <SUPABASE_KEY> --candidate-id 123
```

Notes on flags:
- `--pin` (default 18) — BCM pin to read touch sensor
- `--active-high` — set if touch sensor outputs HIGH when touched
- `--pull` — internal pull resistor `up` or `down` (defaults to `down`)
- Candidate metadata flags: `--candidate-id`, `--candidate-name`, `--hb-value`, `--age`, `--gender`, `--ethnicity`

Behavior:
- When touch sensor is pressed (detected), the script starts `libcamera-vid` and writes an `.h264` file until the sensor is released.
- After release, the script uploads the file according to the selected `--mode` and cleans up the local file if upload succeeds.

---

## Converting H.264 to MP4 (optional)

libcamera-vid writes raw H.264 by default. If you want an MP4 container, convert using `ffmpeg` before uploading (or upload and store H.264 if supported):

```bash
ffmpeg -framerate 30 -i input.h264 -c copy output.mp4
```

Or record MP4 directly with libcamera (if supported) or use `-o - | ffmpeg -i - -c copy output.mp4` pipelines.

---

## Testing / debugging steps

- Test touch sensor input with a tiny Python script that prints GPIO state to confirm wiring.
- Test camera locally with `libcamera-hello` and `libcamera-jpeg -o test.jpg`.
- Test the upload endpoint from the Pi or from your workstation using `curl`:

```bash
curl -X POST -F "video=@test.h264" -F "candidate_id=123" http://<SERVER_IP>:5000/api/upload_video
```

- For the live preview, you can POST JPEG frames to `/camera/frame` (multipart field `frame`) to see them in the admin UI at `/live`.

---

## Security recommendations

- Protect any server endpoints that accept file uploads. Use a shared token (Authorization header) or use mutual TLS or VPN between Pi and server.
- Run the Flask app behind a reverse proxy (nginx) and enable HTTPS in production.
- If you use Supabase directly from Pi, avoid embedding service-role keys on the device unless it is secure; prefer server-side uploads that mediate the storage insertion.
- Validate uploaded file sizes and types server-side before saving.

---

## Troubleshooting

- `RPi.GPIO` import error: install with `pip3 install RPi.GPIO` and run script as root or use gpio group.
- `libcamera-vid` errors: ensure camera is enabled and accessible, and you run on Raspberry Pi OS with camera support.
- Touch sensor not triggering: check wiring, pin number (BCM vs BOARD), and whether the sensor is active-high or active-low. Use a small debug script to print GPIO.readings.

---

If you want, I can:
- Add the simple `/api/upload_video` Flask endpoint to `app.py` and secure it with a token header.
- Update `requirements.txt` with any missing packages used by the Pi script (e.g., `requests`, `supabase`).
- Add a small example systemd service file to run the Pi script on boot.

Tell me which of those you'd like me to implement next and I will add it.
