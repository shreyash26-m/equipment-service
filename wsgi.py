import traceback
from app import app, db

# Create tables on cold start (Vercel serverless)
try:
    with app.app_context():
        db.create_all()
        print("[wsgi] Database tables created/verified successfully.")
except Exception as e:
    print(f"[wsgi] WARNING: db.create_all() failed: {e}")
    traceback.print_exc()
    # Don't crash the app — tables may already exist
    # The app can still serve requests if tables exist in Supabase

# Vercel expects the WSGI app to be named 'app'
if __name__ == "__main__":
    app.run()
