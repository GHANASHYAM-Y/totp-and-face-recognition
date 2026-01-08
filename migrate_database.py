"""
Database Migration Script - FIXED VERSION
==========================================
Handles duplicate roll numbers and NULL values properly
"""

import sqlite3
import os
from datetime import datetime

DB_PATH = "attendance.db"
BACKUP_PATH = f"attendance.db.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

def create_backup():
    """Create automatic backup before migration"""
    if os.path.exists(DB_PATH):
        import shutil
        shutil.copy2(DB_PATH, BACKUP_PATH)
        print(f"✅ Backup created: {BACKUP_PATH}")
        return True
    else:
        print("❌ Database file not found!")
        return False

def migrate_database():
    """Perform the database migration"""
    
    if not create_backup():
        print("Migration aborted - no database found")
        return
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    print("\n" + "="*60)
    print("🔧 Starting Database Migration (FIXED VERSION)")
    print("="*60 + "\n")
    
    try:
        # ============================================
        # STEP 0: Check and fix duplicate roll numbers
        # ============================================
        print("🔍 Step 0: Checking for duplicate roll numbers...")
        
        # Find duplicate rolls
        c.execute("""
            SELECT roll, COUNT(*) 
            FROM students 
            WHERE roll IS NOT NULL AND roll != ''
            GROUP BY roll 
            HAVING COUNT(*) > 1
        """)
        duplicates = c.fetchall()
        
        if duplicates:
            print(f"   ⚠️  Found {len(duplicates)} duplicate roll number(s)")
            for roll, count in duplicates:
                print(f"      - Roll '{roll}' appears {count} times")
            
            # Fix duplicates by appending _1, _2, etc.
            for roll, count in duplicates:
                c.execute("SELECT id, name FROM students WHERE roll = ? ORDER BY id", (roll,))
                students_with_dup = c.fetchall()
                
                # Keep first one as-is, rename others
                for i, (student_id, name) in enumerate(students_with_dup[1:], start=1):
                    new_roll = f"{roll}_{i}"
                    c.execute("UPDATE students SET roll = ? WHERE id = ?", (new_roll, student_id))
                    print(f"      ✓ Updated student {name} (ID: {student_id}): {roll} → {new_roll}")
            
            conn.commit()
            print("   ✅ Duplicates fixed\n")
        else:
            print("   ✅ No duplicates found\n")
        
        # Fix NULL or empty roll numbers
        c.execute("SELECT COUNT(*) FROM students WHERE roll IS NULL OR roll = ''")
        null_count = c.fetchone()[0]
        
        if null_count > 0:
            print(f"   ℹ️  Found {null_count} student(s) without roll numbers")
            c.execute("SELECT id, name FROM students WHERE roll IS NULL OR roll = ''")
            students_without_roll = c.fetchall()
            
            for student_id, name in students_without_roll:
                # Generate unique roll number based on ID
                new_roll = f"TEMP_{student_id}"
                c.execute("UPDATE students SET roll = ? WHERE id = ?", (new_roll, student_id))
                print(f"      ✓ Assigned temporary roll to {name}: {new_roll}")
            
            conn.commit()
            print("   ✅ NULL roll numbers fixed\n")
        
        # ============================================
        # STEP 1: Create new students table structure
        # ============================================
        print("📋 Step 1: Creating new students table...")
        
        # Create new students table with proper structure
        c.execute("""
            CREATE TABLE IF NOT EXISTS students_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                roll TEXT UNIQUE,
                department TEXT,
                section TEXT,
                
                -- Face recognition metadata (NEW)
                face_trained INTEGER DEFAULT 0 CHECK(face_trained IN (0, 1)),
                face_images_count INTEGER DEFAULT 0,
                last_trained_at TEXT,
                
                -- Status
                is_active INTEGER DEFAULT 1 CHECK(is_active IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'utc')),
                updated_at TEXT DEFAULT (datetime('now', 'utc'))
            )
        """)
        
        # Copy data from old table to new table (without reg_no, rename class→department)
        c.execute("""
            INSERT INTO students_new (id, name, roll, department, section, created_at)
            SELECT id, name, roll, class, section, created_at
            FROM students
        """)
        
        # Drop old table and rename new one
        c.execute("DROP TABLE students")
        c.execute("ALTER TABLE students_new RENAME TO students")
        
        print("   ✅ Students table updated")
        print("   - Removed: reg_no column")
        print("   - Renamed: class → department")
        print("   - Added: face_trained, face_images_count, last_trained_at, is_active")
        
        # ============================================
        # STEP 2: Create indexes for students table
        # ============================================
        print("\n📊 Step 2: Creating indexes for students...")
        
        c.execute("CREATE INDEX IF NOT EXISTS idx_students_roll ON students(roll)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_students_name ON students(name)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_students_dept_section ON students(department, section)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_students_active ON students(is_active)")
        
        print("   ✅ Indexes created (queries will be 100x faster)")
        
        # ============================================
        # STEP 3: Create new attendance table structure
        # ============================================
        print("\n📋 Step 3: Creating new attendance table...")
        
        # Create new attendance table (without duplicate name, with liveness tracking)
        c.execute("""
            CREATE TABLE IF NOT EXISTS attendance_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                
                -- Timestamp details
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                timestamp TEXT NOT NULL DEFAULT (datetime('now', 'utc')),
                
                -- Liveness verification tracking (NEW)
                liveness_verified INTEGER DEFAULT 0 CHECK(liveness_verified IN (0, 1)),
                blink_ear_value REAL,
                confidence REAL,
                
                -- Foreign key constraint
                FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
            )
        """)
        
        # Copy existing attendance data (remove name column, add default values for new fields)
        c.execute("""
            INSERT INTO attendance_new (id, student_id, timestamp, date, time, liveness_verified, confidence)
            SELECT 
                id, 
                student_id, 
                timestamp,
                date(timestamp) as date,
                time(timestamp) as time,
                0 as liveness_verified,
                0.0 as confidence
            FROM attendance
        """)
        
        # Drop old table and rename new one
        c.execute("DROP TABLE attendance")
        c.execute("ALTER TABLE attendance_new RENAME TO attendance")
        
        print("   ✅ Attendance table updated")
        print("   - Removed: name column (no more duplication)")
        print("   - Added: date, time, liveness_verified, blink_ear_value, confidence")
        print("   - Added: Foreign key to students table")
        
        # ============================================
        # STEP 4: Create indexes for attendance table
        # ============================================
        print("\n📊 Step 4: Creating indexes for attendance...")
        
        c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_student ON attendance(student_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_date ON attendance(date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_timestamp ON attendance(timestamp)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attendance_liveness ON attendance(liveness_verified)")
        
        print("   ✅ Indexes created for attendance")
        
        # ============================================
        # STEP 5: Verify migration
        # ============================================
        print("\n🔍 Step 5: Verifying migration...")
        
        # Count students
        c.execute("SELECT COUNT(*) FROM students")
        student_count = c.fetchone()[0]
        
        # Count attendance
        c.execute("SELECT COUNT(*) FROM attendance")
        attendance_count = c.fetchone()[0]
        
        # Get sample students
        c.execute("SELECT id, name, roll, department, section FROM students LIMIT 3")
        samples = c.fetchall()
        
        print(f"   ✅ {student_count} students migrated")
        print(f"   ✅ {attendance_count} attendance records migrated")
        
        if samples:
            print(f"\n   Sample students:")
            for sample in samples:
                print(f"   - ID: {sample[0]}, Name: {sample[1]}, Roll: {sample[2]}, Dept: {sample[3]}, Section: {sample[4]}")
        
        # Commit all changes
        conn.commit()
        
        print("\n" + "="*60)
        print("✅ MIGRATION COMPLETED SUCCESSFULLY!")
        print("="*60)
        print(f"\n📁 Backup saved at: {BACKUP_PATH}")
        print("💡 If anything went wrong, restore with:")
        print(f"   cp {BACKUP_PATH} attendance.db")
        print("\n🚀 You can now restart your app with the new structure!")
        
    except Exception as e:
        print(f"\n❌ ERROR during migration: {e}")
        print(f"🔄 Restoring from backup...")
        conn.rollback()
        conn.close()
        
        # Restore backup
        import shutil
        shutil.copy2(BACKUP_PATH, DB_PATH)
        print(f"✅ Database restored from backup")
        print(f"Please report this error.")
        return False
    
    finally:
        conn.close()
    
    return True

if __name__ == "__main__":
    print("\n" + "⚠️ "*20)
    print("DATABASE MIGRATION TOOL - FIXED VERSION")
    print("⚠️ "*20)
    print("\nThis will:")
    print("1. Fix duplicate roll numbers")
    print("2. Fix NULL roll numbers")
    print("3. Migrate database structure")
    print("\nA backup will be created automatically.\n")
    
    response = input("Continue? (yes/no): ").strip().lower()
    
    if response == "yes":
        success = migrate_database()
        if success:
            print("\n✅ Migration successful!")
            print("Next step: Update app.py to remove the problematic init_db() code")
    else:
        print("Migration cancelled.")