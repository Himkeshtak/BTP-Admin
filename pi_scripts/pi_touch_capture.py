"""
Raspberry Pi Zero 2 W: touch-activated video capture and upload

Features:
- Uses a digital capacitive touch sensor (e.g. TTP223) connected to a GPIO pin.
- Starts recording video when touch is detected and stops when touch is released.
- Uploads the recorded video along with candidate metadata to either:
  * your admin server (HTTP POST), or
  * directly to Supabase Storage + inserts a row in `haemoglobin_data` (Supabase mode).

Notes / Assumptions:
- This script uses `libcamera-vid` for recording (preinstalled on Bullseye/Bookworm OS), and writes an H.264 file.
- For server uploads, your server must expose an unauthenticated (or token-protected) endpoint that accepts a multipart/form-data POST with key 'video' and form fields for candidate metadata. Example path: /api/upload or /camera/upload. Adjust SERVER_UPLOAD_URL below.
- For Supabase uploads, you must set SUPABASE_URL and SUPABASE_KEY (service role or storage key). Keep keys secure.
- Touch sensor assumed to be a simple digital output (HIGH when touched). If using an I2C capacitive sensor (MPR121), this script will need adapting.

Install on Pi (example):
sudo apt update
sudo apt install -y libcamera-apps ffmpeg python3-pip
pip3 install requests supabase

Wiring example (TTP223):
- VCC -> 3.3V
- GND -> GND
- OUT -> GPIO18 (BCM 18)

Run:
sudo python3 pi_touch_capture.py --mode server --server-url http://<SERVER_IP>:5000/camera/upload --server-token <TOKEN>

"""

import argparse
import subprocess
import time
import os
import signal
import tempfile
import requests
import logging
from dotenv import load_dotenv

load_dotenv()

try:
    # RPi.GPIO is available on Raspberry Pi. If testing on non-Pi, you can mock this.
    import RPi.GPIO as GPIO
except Exception:
    GPIO = None

# Optional supabase client
try:
    from supabase import create_client
except Exception:
    create_client = None

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')

# Default configuration
TOUCH_PIN = 18           # BCM pin where the touch sensor output is connected
TOUCH_ACTIVE_HIGH = True # Whether the sensor outputs HIGH when touched
RECORD_CMD_TEMPLATE = [
    'libcamera-vid',
    '--codec', 'h264',
    '--inline',
    '--autofocus',
    '-o'
]
RECORD_TIMEOUT_MS = 0    # 0 means run until we stop the process

# Upload / Supabase configuration (fill via CLI args or env)
SERVER_UPLOAD_URL = None
SERVER_TOKEN = None
SUPABASE_URL = None
SUPABASE_KEY = None
SUPABASE_BUCKET = 'videos'

# Small helper to start libcamera-vid
def start_recording(out_path):
    cmd = RECORD_CMD_TEMPLATE + [out_path]
    logging.info('Starting recorder: %s', ' '.join(cmd))
    # Start process
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc


def stop_recording(proc, timeout=5):
    if not proc:
        return
    logging.info('Stopping recorder (pid=%s)', proc.pid)
    try:
        # Gentle stop
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            logging.warning('Recorder did not exit; killing')
            proc.kill()
            proc.wait()
    except Exception as e:
        logging.exception('Error stopping recorder: %s', e)


def upload_to_server(filepath, metadata, server_url, token=None, timeout=60):
    logging.info('Uploading %s to server %s', filepath, server_url)
    with open(filepath, 'rb') as f:
        files = {'video': (os.path.basename(filepath), f, 'video/h264')}
        headers = {}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        try:
            resp = requests.post(server_url, files=files, data=metadata, headers=headers, timeout=timeout)
            resp.raise_for_status()
            logging.info('Upload successful: %s', resp.text)
            return True, resp.text
        except Exception as e:
            logging.exception('Upload failed')
            return False, str(e)


def upload_to_supabase(filepath, metadata, supabase_url, supabase_key, bucket_name='videos'):
    if not create_client:
        raise RuntimeError('supabase package is not installed')
    logging.info('Uploading %s to Supabase bucket %s', filepath, bucket_name)
    client = create_client(supabase_url, supabase_key)
    # Create a unique path
    name = os.path.basename(filepath)
    remote_path = f"hb_video_{int(time.time())}_{name}"
    with open(filepath, 'rb') as f:
        data = f.read()
    try:
        client.storage.from_(bucket_name).upload(remote_path, data)
        public = client.storage.from_(bucket_name).get_public_url(remote_path)
        logging.info('Uploaded to Supabase: %s', public)
        # Insert metadata
        insert_obj = metadata.copy()
        insert_obj['video_url'] = public
        resp = client.table('haemoglobin_data').insert(insert_obj).execute()
        logging.info('Inserted metadata to table: %s', resp)
        return True, resp
    except Exception as e:
        logging.exception('Supabase upload failed')
        return False, str(e)


def wait_for_touch_release(pin, active_high=True):
    # Blocks until the touch sensor returns to the not-touched state
    logging.info('Waiting for touch release...')
    while True:
        val = GPIO.input(pin)
        touched = val == GPIO.HIGH if active_high else val == GPIO.LOW
        if not touched:
            break
        time.sleep(0.05)


def main_loop(args):
    global SERVER_UPLOAD_URL, SERVER_TOKEN, SUPABASE_URL, SUPABASE_KEY, SUPABASE_BUCKET
    SERVER_UPLOAD_URL = args.server_url
    SERVER_TOKEN = args.server_token
    SUPABASE_URL = args.supabase_url or os.getenv('SUPABASE_URL')
    SUPABASE_KEY = args.supabase_key or os.getenv('SUPABASE_KEY')
    SUPABASE_BUCKET = args.supabase_bucket or SUPABASE_BUCKET

    # Setup GPIO
    if GPIO is None:
        logging.error('RPi.GPIO is not available. This script must run on a Raspberry Pi.')
        return

    GPIO.setmode(GPIO.BCM)
    pull = GPIO.PUD_DOWN if args.pull == 'down' else GPIO.PUD_UP
    GPIO.setup(args.pin, GPIO.IN, pull_up_down=pull)
    active_high = args.active_high

    logging.info('Touch capture starting. Watching pin %d (active_high=%s)', args.pin, active_high)

    try:
        while True:
            val = GPIO.input(args.pin)
            touched = val == GPIO.HIGH if active_high else val == GPIO.LOW
            if touched:
                logging.info('Touch detected. Starting recording...')
                # create temp file
                tmpdir = args.tmpdir or '/tmp'
                filename = f"hb_video_{int(time.time())}.h264"
                filepath = os.path.join(tmpdir, filename)
                proc = start_recording(filepath)
                # wait for release
                wait_for_touch_release(args.pin, active_high=active_high)
                # stop recorder
                stop_recording(proc)
                logging.info('Recording finished: %s', filepath)

                # Build metadata
                metadata = {
                    'candidate_id': args.candidate_id or '',
                    'candidate_name': args.candidate_name or '',
                    'haemoglobin_value': args.hb_value or '',
                    'age': args.age or '',
                    'gender': args.gender or '',
                    'ethnicity': args.ethnicity or ''
                }

                # Upload
                success = False
                if args.mode == 'server':
                    if not SERVER_UPLOAD_URL:
                        logging.error('Server upload URL not configured')
                    else:
                        success, result = upload_to_server(filepath, metadata, SERVER_UPLOAD_URL, SERVER_TOKEN)
                elif args.mode == 'supabase':
                    if not SUPABASE_URL or not SUPABASE_KEY:
                        logging.error('Supabase URL/Key not configured')
                    else:
                        success, result = upload_to_supabase(filepath, metadata, SUPABASE_URL, SUPABASE_KEY, SUPABASE_BUCKET)
                else:
                    logging.error('Unknown upload mode: %s', args.mode)

                if success:
                    logging.info('Upload succeeded; removing local file')
                    try:
                        os.remove(filepath)
                    except Exception:
                        logging.warning('Could not remove %s', filepath)
                else:
                    logging.warning('Upload failed; keeping file at %s for inspection', filepath)

                # small cool-down to avoid retriggering immediately
                time.sleep(0.5)
            else:
                # poll interval
                time.sleep(0.05)
    except KeyboardInterrupt:
        logging.info('Interrupted by user')
    finally:
        GPIO.cleanup()


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--pin', type=int, default=TOUCH_PIN, help='BCM GPIO pin for touch sensor')
    p.add_argument('--active-high', action='store_true', help='Set if sensor outputs HIGH when touched')
    p.add_argument('--pull', choices=['up', 'down'], default='down', help='Internal pull resistor for the pin')
    p.add_argument('--mode', choices=['server', 'supabase'], default='server', help='Upload mode')
    p.add_argument('--server-url', help='Server upload URL (for server mode)')
    p.add_argument('--server-token', help='Authorization token for server (optional)')
    p.add_argument('--supabase-url', help='Supabase URL (for supabase mode)')
    p.add_argument('--supabase-key', help='Supabase service role or anon key (for supabase mode)')
    p.add_argument('--supabase-bucket', help='Supabase storage bucket name', default=SUPABASE_BUCKET)
    p.add_argument('--tmpdir', help='Directory to write temporary video files', default='/tmp')
    # Candidate metadata (optional; can be empty and later edited in admin)
    p.add_argument('--candidate-id', help='Candidate ID to associate with this recording')
    p.add_argument('--candidate-name', help='Candidate name')
    p.add_argument('--hb-value', dest='hb_value', help='Haemoglobin value')
    p.add_argument('--age', help='Age')
    p.add_argument('--gender', help='Gender')
    p.add_argument('--ethnicity', help='Ethnicity')

    args = p.parse_args()
    # map argument name difference
    args.active_high = args.active_high

    main_loop(args)
