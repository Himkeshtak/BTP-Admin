import os
import time
import threading
import io
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, Response
# -------------------------
from dotenv import load_dotenv
from supabase import create_client, Client

# Load environment variables from .env file
load_dotenv()

# Initialize Flask app
app = Flask(__name__)
app.secret_key = os.urandom(24) # Needed for session management and flash messages

# --- DUMMY LOGIN CREDENTIALS ---
ADMIN_USERNAME = 'IITJ'
ADMIN_PASSWORD = 'BTP2025'
# -----------------------------

# Initialize Supabase client
url: str = os.environ.get("SUPABASE_URL")
key: str = os.environ.get("SUPABASE_KEY")
supabase: Client = create_client(url, key)

VIDEO_BUCKET_NAME = "videos"

# --- CAMERA FRAME BUFFER (thread-safe) ---
frame_lock = threading.Lock()
latest_frame: bytes | None = None
# -----------------------------------------

# --- DECORATOR TO PROTECT ROUTES ---
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'logged_in' not in session:
            flash('Please log in to access this page.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function
# -----------------------------------

# --- NEW LOGIN ROUTE ---
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')

        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session['logged_in'] = True
            flash('You were successfully logged in.', 'success')
            return redirect(url_for('index'))
        else:
            flash('Invalid credentials. Please try again.', 'danger')
    return render_template('login.html')
# -----------------------

# --- NEW LOGOUT ROUTE ---
@app.route('/logout')
def logout():
    session.pop('logged_in', None)
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))
# ------------------------

@app.route('/')
@login_required  # <-- PROTECT THIS ROUTE
def index():
    """Renders the main dashboard page."""
    return render_template('index.html')


@app.route('/live')
@login_required
def live_view():
    """Renders a simple page that shows the live MJPEG stream."""
    return render_template('live.html')


@app.route('/camera/frame', methods=['POST'])
def camera_frame():
    """Endpoint for the Raspberry Pi to POST a JPEG frame.

    Accepts either multipart form with key 'frame' or raw JPEG bytes in the request body.
    Stores the latest frame in a thread-safe buffer for the MJPEG stream.
    Returns 200 on success.
    """
    global latest_frame

    # Try form-file first
    if 'frame' in request.files:
        file = request.files['frame']
        frame_bytes = file.read()
    else:
        # Fall back to raw body (useful for curl/ffmpeg piping)
        frame_bytes = request.get_data()

    if not frame_bytes:
        return ('No frame received', 400)

    # Very light validation: ensure bytes look like a JPEG
    if not (frame_bytes.startswith(b'\xff\xd8') and frame_bytes.endswith(b'\xff\xd9')):
        # still accept — some encoders may stream in fragments; but warn in logs
        app.logger.debug('Received frame does not look like JPEG (len=%d)', len(frame_bytes))

    with frame_lock:
        latest_frame = frame_bytes

    return ('OK', 200)


def _mjpeg_generator():
    """Generator that yields multipart MJPEG frames from the latest_frame buffer."""
    global latest_frame
    boundary = b'frame'
    while True:
        with frame_lock:
            frame = latest_frame

        if frame:
            yield (b'--' + boundary + b'\r\n'
                   b'Content-Type: image/jpeg\r\n\r\n' + frame + b'\r\n')
        else:
            # When no frame yet, yield a tiny sleep to keep connection alive
            time.sleep(0.1)
        # small delay to avoid tight-looping
        time.sleep(0.03)


@app.route('/camera/stream')
@login_required
def camera_stream():
    """Serves the MJPEG stream to logged-in admin users.

    Browser clients can embed <img src="/camera/stream"> to view the live feed.
    """
    return Response(_mjpeg_generator(), mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route('/upload', methods=['GET', 'POST'])
@login_required
def upload():
    """Handles the video upload and data submission."""
    if request.method == 'POST':
        # Check if the post request has the file part
        if 'video' not in request.files:
            flash('No video file part in the request.', 'danger')
            return redirect(request.url)

        file = request.files['video']
        
        # --- GET ALL FORM VALUES ---
        hb_value = request.form.get('hb_value')
        age = request.form.get('age')
        gender = request.form.get('gender')
        ethnicity = request.form.get('ethnicity')
        # ---------------------------

        # If the user does not select a file, the browser submits an empty file without a filename.
        if file.filename == '':
            flash('No video selected for uploading.', 'danger')
            return redirect(request.url)

        if not hb_value:
            flash('Haemoglobin value is required.', 'danger')
            return redirect(request.url)

        if file:
            try:
                # Create a unique filename to avoid overwrites
                file_extension = os.path.splitext(file.filename)[1]
                file_path_in_bucket = f"hb_video_{int(time.time())}{file_extension}"

                # Read file content
                file_bytes = file.read()

                # Upload to Supabase Storage
                supabase.storage.from_(VIDEO_BUCKET_NAME).upload(
                    path=file_path_in_bucket,
                    file=file_bytes,
                    file_options={"content-type": file.content_type}
                )

                # Get the public URL of the uploaded file
                public_url = supabase.storage.from_(VIDEO_BUCKET_NAME).get_public_url(file_path_in_bucket)

                # --- BUILD THE DATA OBJECT FOR INSERTION ---
                data_to_insert = {
                    'haemoglobin_value': float(hb_value),
                    'video_url': public_url
                }

                # Add optional fields only if they have a value
                if age:
                    data_to_insert['age'] = int(age)
                if gender:
                    data_to_insert['gender'] = gender
                if ethnicity:
                    data_to_insert['ethnicity'] = ethnicity
                # ---------------------------------------------
                
                # Insert metadata into the database
                response = supabase.table('haemoglobin_data').insert(data_to_insert).execute()
                
                if not response.data:
                    raise Exception("Database insertion failed: No data was returned after insert.")

                flash('Data uploaded successfully!', 'success')
                return redirect(url_for('view_data'))

            except Exception as e:
                flash(f'An error occurred: {e}', 'danger')
                return redirect(request.url)

    # Render the upload form on GET request
    return render_template('upload.html')

@app.route('/view')
@login_required  # <-- PROTECT THIS ROUTE
def view_data():
    """Fetches and displays all records from the Supabase table."""
    try:
        response = supabase.table('haemoglobin_data').select("*").order('created_at', desc=True).execute()
        records = response.data
    except Exception as e:
        flash(f"Could not fetch data from Supabase: {e}", 'danger')
        records = []
        
    return render_template('view.html', records=records)

if __name__ == '__main__':
    app.run(debug=True)