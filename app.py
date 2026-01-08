import os
import io
import threading
import sqlite3
import datetime
import json
import pyotp
import qrcode
import base64
from datetime import timedelta
from flask import Flask, render_template, request, jsonify, send_file, abort, session, redirect, url_for
from model import train_model_background, extract_embedding_for_image, MODEL_PATH, detect_blink_in_image

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "attendance.db")
DATASET_DIR = os.path.join(APP_DIR, "dataset")
os.makedirs(DATASET_DIR, exist_ok=True)

TRAIN_STATUS_FILE = os.path.join(APP_DIR, "train_status.json")

app = Flask(__name__, static_folder="static", template_folder="templates")
app.secret_key = 'your-secret-key-change-this-in-production-PLEASE'

app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = False
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=30)

user_secrets = {}


def init_db():
    """Initialize database - MIGRATION SAFE VERSION
    
    This checks if migration has been completed before creating new structure.
    If old structure detected, it creates minimal tables for compatibility.
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Check if migration has been completed
    c.execute("PRAGMA table_info(students)")
    columns = [col[1] for col in c.fetchall()]
    
    migration_completed = 'department' in columns  # New column exists = migrated
    
    if migration_completed:
        print("[INFO] ✅ Database already migrated to new structure")
        
        # Just ensure indexes exist (safe to run multiple times)
        try:
            c.execute("CREATE INDEX IF NOT EXISTS idx_students_roll ON students(roll)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_students_name ON students(name)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_students_dept_section ON students(department, section)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_students_active ON students(is_active)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_student ON attendance(student_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_date ON attendance(date)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_timestamp ON attendance(timestamp)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_liveness ON attendance(liveness_verified)")
            print("[INFO] ✅ Indexes verified")
        except Exception as e:
            print(f"[WARN] Could not create some indexes: {e}")
    
    else:
        print("[INFO] ⚠️  OLD database structure detected")
        print("[INFO] ⚠️  Please run: python migrate_database_fixed.py")
        print("[INFO] Creating minimal tables for compatibility...")
        
        # Create OLD structure tables if they don't exist
        c.execute("""CREATE TABLE IF NOT EXISTS students (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        roll TEXT UNIQUE,
                        class TEXT,
                        section TEXT,
                        reg_no TEXT,
                        created_at TEXT NOT NULL DEFAULT (datetime('now', 'utc'))
                    )""")
        
        c.execute("""CREATE TABLE IF NOT EXISTS attendance (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        student_id INTEGER NOT NULL,
                        name TEXT,
                        timestamp TEXT NOT NULL DEFAULT (datetime('now', 'utc'))
                    )""")
    
    conn.commit()
    conn.close()

init_db()

def write_train_status(status_dict):
    with open(TRAIN_STATUS_FILE, "w") as f:
        json.dump(status_dict, f)

def read_train_status():
    if not os.path.exists(TRAIN_STATUS_FILE):
        return {"running": False, "progress": 0, "message": "Not trained"}
    with open(TRAIN_STATUS_FILE, "r") as f:
        return json.load(f)

write_train_status({"running": False, "progress": 0, "message": "No training yet."})

# ---------- Routes ----------
@app.route("/")
def index():
    if not session.get('totp_verified'):
        return redirect(url_for('totp_setup'))
    return render_template("index.html")

@app.route("/attendance_stats")
def attendance_stats():
    import pandas as pd
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query("SELECT timestamp FROM attendance", conn)
    conn.close()
    if df.empty:
        from datetime import date
        days = [(date.today() - datetime.timedelta(days=i)).strftime("%d-%b") for i in range(29, -1, -1)]
        return jsonify({"dates": days, "counts": [0]*30})
    df['date'] = pd.to_datetime(df['timestamp']).dt.date
    last_30 = [ (datetime.date.today() - datetime.timedelta(days=i)) for i in range(29, -1, -1) ]
    counts = [ int(df[df['date'] == d].shape[0]) for d in last_30 ]
    dates = [ d.strftime("%d-%b") for d in last_30 ]
    return jsonify({"dates": dates, "counts": counts})

# -------- Add student (UPDATED - supports both old and new structure) --------
@app.route("/add_student", methods=["GET", "POST"])
def add_student():
    if request.method == "GET":
        return render_template("add_student.html")
    
    data = request.form
    name = data.get("name","").strip()
    roll = data.get("roll","").strip()
    
    # Support both old (class) and new (department) field names
    dept = data.get("department", data.get("class", "")).strip()
    sec = data.get("section","").strip()
    
    if not name:
        return jsonify({"error":"name required"}), 400
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now = datetime.datetime.utcnow().isoformat()
    
    # Check which structure we have
    c.execute("PRAGMA table_info(students)")
    columns = [col[1] for col in c.fetchall()]
    migration_completed = 'department' in columns
    
    try:
        if migration_completed:
            # NEW structure
            c.execute("""INSERT INTO students 
                         (name, roll, department, section, created_at, face_trained, face_images_count) 
                         VALUES (?, ?, ?, ?, ?, 0, 0)""",
                      (name, roll, dept, sec, now))
        else:
            # OLD structure (backward compatibility)
            c.execute("""INSERT INTO students 
                         (name, roll, class, section, created_at) 
                         VALUES (?, ?, ?, ?, ?)""",
                      (name, roll, dept, sec, now))
        
        sid = c.lastrowid
        conn.commit()
        
        os.makedirs(os.path.join(DATASET_DIR, str(sid)), exist_ok=True)
        
        return jsonify({"student_id": sid})
    except sqlite3.IntegrityError as e:
        return jsonify({"error": f"Roll number already exists: {roll}"}), 400
    finally:
        conn.close()

@app.route("/upload_face", methods=["POST"])
def upload_face():
    student_id = request.form.get("student_id")
    if not student_id:
        return jsonify({"error":"student_id required"}), 400
    
    files = request.files.getlist("images[]")
    saved = 0
    folder = os.path.join(DATASET_DIR, student_id)
    
    if not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
    
    for f in files:
        try:
            fname = f"{datetime.datetime.utcnow().timestamp():.6f}_{saved}.jpg"
            path = os.path.join(folder, fname)
            f.save(path)
            saved += 1
        except Exception as e:
            app.logger.error("save error: %s", e)
    
    # Update face_images_count (only if new structure)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("PRAGMA table_info(students)")
    columns = [col[1] for col in c.fetchall()]
    if 'face_images_count' in columns:
        c.execute("UPDATE students SET face_images_count = ? WHERE id = ?", (saved, int(student_id)))
    conn.commit()
    conn.close()
    
    return jsonify({"saved": saved})

@app.route("/train_model", methods=["GET"])
def train_model_route():
    status = read_train_status()
    if status.get("running"):
        return jsonify({"status":"already_running"}), 202
    
    write_train_status({"running": True, "progress": 0, "message": "Starting training"})
    
    def training_callback(p, m):
        write_train_status({"running": True, "progress": p, "message": m})
        if p == 100:
            update_training_metadata()
    
    t = threading.Thread(target=train_model_background, args=(DATASET_DIR, training_callback))
    t.daemon = True
    t.start()
    return jsonify({"status":"started"}), 202

def update_training_metadata():
    """Update face_trained and last_trained_at after model training"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Check if new structure exists
    c.execute("PRAGMA table_info(students)")
    columns = [col[1] for col in c.fetchall()]
    if 'face_trained' not in columns:
        conn.close()
        return  # Skip if old structure
    
    # Get all student directories
    if os.path.exists(DATASET_DIR):
        for student_dir in os.listdir(DATASET_DIR):
            student_path = os.path.join(DATASET_DIR, student_dir)
            if os.path.isdir(student_path):
                images = [f for f in os.listdir(student_path) 
                         if f.lower().endswith(('.jpg', '.jpeg', '.png'))]
                image_count = len(images)
                
                now = datetime.datetime.utcnow().isoformat()
                c.execute("""UPDATE students 
                            SET face_trained = 1, 
                                face_images_count = ?,
                                last_trained_at = ?
                            WHERE id = ?""",
                         (image_count, now, int(student_dir)))
    
    conn.commit()
    conn.close()
    print("[INFO] Training metadata updated in database")

@app.route("/train_status", methods=["GET"])
def train_status():
    return jsonify(read_train_status())

# ============= TOTP ROUTES =============
@app.route('/totp-setup')
def totp_setup():
    user_id = session.get('user_id', 'demo_user')
    session['user_id'] = user_id
    
    if user_id not in user_secrets:
        secret = pyotp.random_base32()
        user_secrets[user_id] = secret
    else:
        secret = user_secrets[user_id]
    
    totp = pyotp.TOTP(secret)
    provisioning_uri = totp.provisioning_uri(name=user_id, issuer_name='SecureAuth')
    
    qr = qrcode.QRCode(version=1, box_size=10, border=5)
    qr.add_data(provisioning_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    
    buffer = io.BytesIO()
    img.save(buffer, format='PNG')
    qr_code_base64 = base64.b64encode(buffer.getvalue()).decode()
    
    return render_template('totp_setup.html', secret=secret, qr_code=qr_code_base64)

@app.route('/totp-verify', methods=['POST'])
def totp_verify():
    data = request.json
    user_id = session.get('user_id', 'demo_user')
    otp_code = data.get('otp_code')
    
    if user_id not in user_secrets:
        return jsonify({'success': False, 'message': 'TOTP not set up'})
    
    secret = user_secrets[user_id]
    totp = pyotp.TOTP(secret)
    is_valid = totp.verify(otp_code, valid_window=1)
    
    if is_valid:
        session['totp_verified'] = True
        return jsonify({'success': True, 'message': 'TOTP verified successfully', 'next_step': '/'})
    else:
        return jsonify({'success': False, 'message': 'Invalid OTP code'})

@app.route('/totp-current', methods=['GET'])
def totp_current():
    user_id = session.get('user_id', 'demo_user')
    if user_id not in user_secrets:
        return jsonify({'error': 'TOTP not set up'})
    
    secret = user_secrets[user_id]
    totp = pyotp.TOTP(secret)
    current_token = totp.now()
    current_time = datetime.datetime.now().timestamp()
    time_remaining = 30 - int(current_time % 30)
    
    return jsonify({'token': current_token, 'time_remaining': time_remaining})

# ============= BLINK DETECTION ROUTES =============
@app.route("/check_blink", methods=["POST"])
def check_blink():
    if not session.get('totp_verified'):
        return jsonify({"success": False, "error": "TOTP not verified"}), 403
    
    if "image" not in request.files:
        return jsonify({"success": False, "error": "No image provided"}), 400
    
    img_file = request.files["image"]
    
    try:
        print("[BLINK CHECK] Starting blink detection...")
        blink_result = detect_blink_in_image(img_file.stream)
        print(f"[BLINK CHECK] Result: {blink_result}")
        
        if blink_result['blink_detected']:
            return jsonify({
                "success": True,
                "blink_detected": True,
                "message": "✓ Liveness confirmed! Eyes closed detected.",
                "ear_value": blink_result['ear_value'],
                "details": blink_result
            }), 200
        else:
            return jsonify({
                "success": False,
                "blink_detected": False,
                "message": blink_result['message'],
                "ear_value": blink_result['ear_value'],
                "details": blink_result
            }), 200
    
    except Exception as e:
        print(f"[ERROR] Blink check failed: {e}")
        return jsonify({"success": False, "error": str(e), "message": "Blink detection failed"}), 500

# ============= FACE RECOGNITION ROUTES =============
@app.route("/mark_attendance", methods=["GET"])
def mark_attendance_page():
    if not session.get('totp_verified'):
        return redirect(url_for('totp_setup'))
    return render_template("mark_attendance.html")

@app.route("/recognize_face", methods=["POST"])
def recognize_face():
    if not session.get('totp_verified'):
        return jsonify({"recognized": False, "error": "TOTP not verified"}), 403
    
    blink_verified = request.form.get("blink_verified", "false").lower() == "true"
    
    if not blink_verified:
        return jsonify({
            "recognized": False,
            "error": "Liveness check not completed",
            "message": "Please complete the blink detection before face recognition"
        }), 400
    
    if "image" not in request.files:
        return jsonify({"recognized": False, "error":"no image"}), 400
    
    img_file = request.files["image"]
    blink_ear = request.form.get("blink_ear_value", "0.0")
    
    try:
        print("[FACE RECOGNITION] Starting (after blink verification)...")
        emb = extract_embedding_for_image(img_file.stream)
        
        if emb is None:
            return jsonify({"recognized": False, "error":"no face detected"}), 200
        
        from model import load_model_if_exists, predict_with_model
        clf = load_model_if_exists()
        
        if clf is None:
            return jsonify({"recognized": False, "error":"model not trained"}), 200
        
        pred_label, conf = predict_with_model(clf, emb)
        
        if pred_label is None or conf < 0.70:
            return jsonify({
                "recognized": False, 
                "confidence": float(conf) if conf else 0.0,
                "reason": "low_confidence",
                "message": f"Face not recognized. Confidence: {(conf*100 if conf else 0):.1f}% (minimum 70% required)"
            }), 200
        
        # Get student info
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT name FROM students WHERE id=?", (int(pred_label),))
        row = c.fetchone()
        
        if not row:
            conn.close()
            return jsonify({"recognized": False, "error": "Student ID not found in database"}), 200
        
        name = row[0]
        
        # Check for duplicate (1 hour cooldown)
        c.execute("SELECT timestamp FROM attendance WHERE student_id=? ORDER BY timestamp DESC LIMIT 1", 
                 (int(pred_label),))
        last = c.fetchone()
        now = datetime.datetime.utcnow()
        
        if last and last[0]:
            try:
                last_ts = datetime.datetime.fromisoformat(last[0])
            except:
                try:
                    last_ts = datetime.datetime.strptime(last[0].split('.')[0], "%Y-%m-%dT%H:%M:%S")
                except:
                    last_ts = None
            
            if last_ts:
                diff = now - last_ts
                if diff.total_seconds() < 3600:
                    minutes_ago = int(diff.total_seconds() // 60)
                    minutes_left = int((3600 - diff.total_seconds()) // 60) + 1
                    conn.close()
                    return jsonify({
                        "recognized": False,
                        "student_id": int(pred_label),
                        "name": name,
                        "confidence": float(conf),
                        "reason": "too_soon",
                        "message": f"Attendance already marked {minutes_ago} minute(s) ago. Try again after {minutes_left} minute(s)."
                    }), 200
        
        # Save attendance - check structure first
        c.execute("PRAGMA table_info(attendance)")
        columns = [col[1] for col in c.fetchall()]
        migration_completed = 'liveness_verified' in columns
        
        ts = now.isoformat()
        
        if migration_completed:
            # NEW structure with liveness tracking
            date_str = now.strftime("%Y-%m-%d")
            time_str = now.strftime("%H:%M:%S")
            c.execute("""INSERT INTO attendance 
                         (student_id, date, time, timestamp, liveness_verified, blink_ear_value, confidence) 
                         VALUES (?, ?, ?, ?, 1, ?, ?)""",
                     (int(pred_label), date_str, time_str, ts, float(blink_ear), float(conf)))
        else:
            # OLD structure (backward compatibility)
            c.execute("""INSERT INTO attendance 
                         (student_id, name, timestamp) 
                         VALUES (?, ?, ?)""",
                     (int(pred_label), name, ts))
        
        conn.commit()
        conn.close()
        
        print(f"[SUCCESS] ✓ Attendance marked for {name}")
        
        return jsonify({
            "recognized": True, 
            "student_id": int(pred_label), 
            "name": name, 
            "confidence": float(conf),
            "liveness_verified": True
        }), 200
        
    except Exception as e:
        print(f"[ERROR] Exception in recognize_face: {e}")
        return jsonify({"recognized": False, "error": str(e)}), 500

# -------- Attendance records (supports both structures) --------
@app.route("/attendance_record", methods=["GET"])
def attendance_record():
    period = request.args.get("period", "all")
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Check structure
    c.execute("PRAGMA table_info(attendance)")
    columns = [col[1] for col in c.fetchall()]
    migration_completed = 'liveness_verified' in columns
    
    if migration_completed:
        # NEW structure - use JOIN
        q = """SELECT a.id, a.student_id, s.name, a.timestamp, a.liveness_verified, a.confidence
               FROM attendance a
               JOIN students s ON a.student_id = s.id"""
    else:
        # OLD structure - name in attendance table
        q = """SELECT id, student_id, name, timestamp, 0 as liveness_verified, 0.0 as confidence
               FROM attendance"""
    
    params = ()
    
    if migration_completed and period != "all":
        if period == "daily":
            today = datetime.date.today().isoformat()
            q += " WHERE a.date = ?"
            params = (today,)
        elif period == "weekly":
            start = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
            q += " WHERE a.date >= ?"
            params = (start,)
        elif period == "monthly":
            start = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
            q += " WHERE a.date >= ?"
            params = (start,)
    
    if migration_completed:
        q += " ORDER BY a.timestamp DESC LIMIT 5000"
    else:
        q += " ORDER BY timestamp DESC LIMIT 5000"
    
    c.execute(q, params)
    rows = c.fetchall()
    conn.close()

    pretty_rows = []
    for r in rows:
        rid, sid, name, ts_raw, liveness, confidence = r
        try:
            dt = datetime.datetime.fromisoformat(ts_raw)
            pretty_ts = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
        except:
            pretty_ts = ts_raw
        
        pretty_rows.append((rid, sid, name, pretty_ts, liveness, confidence))

    return render_template("attendance_record.html", records=pretty_rows, period=period)

@app.route("/download_csv", methods=["GET"])
def download_csv():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Check structure
    c.execute("PRAGMA table_info(attendance)")
    columns = [col[1] for col in c.fetchall()]
    migration_completed = 'liveness_verified' in columns
    
    if migration_completed:
        c.execute("""SELECT a.id, a.student_id, s.name, a.timestamp, a.liveness_verified, a.confidence
                     FROM attendance a
                     JOIN students s ON a.student_id = s.id
                     ORDER BY a.timestamp DESC""")
    else:
        c.execute("""SELECT id, student_id, name, timestamp, 0, 0.0
                     FROM attendance
                     ORDER BY timestamp DESC""")
    
    rows = c.fetchall()
    conn.close()
    
    output = io.StringIO()
    output.write("id,student_id,name,timestamp,liveness_verified,confidence\n")
    for r in rows:
        output.write(f'{r[0]},{r[1]},{r[2]},{r[3]},{r[4]},{r[5]}\n')
    
    mem = io.BytesIO()
    mem.write(output.getvalue().encode("utf-8"))
    mem.seek(0)
    return send_file(mem, as_attachment=True, download_name="attendance.csv", mimetype="text/csv")

@app.route("/students", methods=["GET"])
def students_list():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Check structure
    c.execute("PRAGMA table_info(students)")
    columns = [col[1] for col in c.fetchall()]
    migration_completed = 'department' in columns
    
    if migration_completed:
        c.execute("""SELECT id, name, roll, department, section, face_trained, face_images_count, 
                            last_trained_at, created_at 
                     FROM students 
                     ORDER BY roll ASC""")
        rows = c.fetchall()
        data = [{
            "id": r[0], "name": r[1], "roll": r[2], "department": r[3], "section": r[4],
            "face_trained": r[5], "face_images_count": r[6], "last_trained_at": r[7], "created_at": r[8]
        } for r in rows]
    else:
        c.execute("""SELECT id, name, roll, class, section, created_at 
                     FROM students 
                     ORDER BY roll ASC""")
        rows = c.fetchall()
        data = [{
            "id": r[0], "name": r[1], "roll": r[2], "department": r[3], "section": r[4],
            "face_trained": 0, "face_images_count": 0, "last_trained_at": None, "created_at": r[5]
        } for r in rows]
    
    conn.close()
    return jsonify({"students": data})

@app.route("/students/<int:sid>", methods=["DELETE"])
def delete_student(sid):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM students WHERE id=?", (sid,))
    c.execute("DELETE FROM attendance WHERE student_id=?", (sid,))
    conn.commit()
    conn.close()
    
    folder = os.path.join(DATASET_DIR, str(sid))
    if os.path.isdir(folder):
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    
    return jsonify({"deleted": True})

@app.route("/debug_model")
def debug_model():
    from model import MODEL_PATH, load_model_if_exists
    info = {
        "model_path": MODEL_PATH,
        "file_exists": os.path.exists(MODEL_PATH),
        "file_size": os.path.getsize(MODEL_PATH) if os.path.exists(MODEL_PATH) else 0,
        "model_loaded": load_model_if_exists() is not None
    }
    return jsonify(info)

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('totp_setup'))

if __name__ == "__main__":
    app.run(debug=True)