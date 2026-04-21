# ╔══════════════════════════════════════════════╗
# ║   IKKALASINI BIR VAQTDA ISHGA TUSHIRISH     ║
# ║   Flask  → http://localhost:8000             ║
# ║   FastAPI → http://localhost:8001            ║
# ║   Ishga tushirish: python start.py           ║
# ╚══════════════════════════════════════════════╝

import multiprocessing
import subprocess
import sys
import time
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def run_flask():
    os.chdir(BASE_DIR)
    print("🌐 Flask ishga tushmoqda  → http://localhost:8000")
    subprocess.run([sys.executable, "app.py"])

def run_fastapi():
    os.chdir(BASE_DIR)
    print("⚡ FastAPI ishga tushmoqda → http://localhost:8001")
    subprocess.run([
        sys.executable, "-m", "uvicorn",
        "api:app",
        "--host", "127.0.0.1",
        "--port", "8001",
        "--reload"
    ])

if __name__ == "__main__":
    print("=" * 50)
    print("   EDUSITE — serverlar ishga tushmoqda...")
    print("=" * 50)
    print()

    flask_proc = multiprocessing.Process(target=run_flask)
    api_proc   = multiprocessing.Process(target=run_fastapi)

    flask_proc.start()
    time.sleep(2)
    api_proc.start()

    print()
    print("✅ Manzillar:")
    print("   🌐 Sayt     → http://localhost:8000")
    print("   ⚡ API       → http://localhost:8001")
    print("   📚 API Docs  → http://localhost:8001/api/docs")
    print()
    print("   To'xtatish uchun: Ctrl+C")
    print()

    try:
        flask_proc.join()
        api_proc.join()
    except KeyboardInterrupt:
        print("\n🛑 Serverlar to'xtatilmoqda...")
        flask_proc.terminate()
        api_proc.terminate()
        flask_proc.join()
        api_proc.join()
        print("✅ To'xtatildi.")
