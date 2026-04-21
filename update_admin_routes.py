#!/usr/bin/env python
"""
Update all admin routes to use secret path from .env
"""
import re
import os
from dotenv import load_dotenv

load_dotenv()

# Get secret path from environment or use default
ADMIN_SECRET_PATH = os.getenv('ADMIN_SECRET_PATH', 'admin-panel-secure-2024')

# Read app.py
with open('app.py', 'r', encoding='utf-8') as f:
    content = f.read()

# Replace all /admin routes with /{SECRET_PATH}
# Pattern: @app.route('/admin -> @app.route('/{SECRET_PATH}
content = re.sub(
    r"@app\.route\('/admin",
    f"@app.route('/{ADMIN_SECRET_PATH}",
    content
)

# Write back
with open('app.py', 'w', encoding='utf-8') as f:
    f.write(content)

print(f"✅ All admin routes updated to use: /{ADMIN_SECRET_PATH}")
print(f"\n🔐 New admin URLs:")
print(f"   Login:    http://127.0.0.1:8000/{ADMIN_SECRET_PATH}/login")
print(f"   Dashboard: http://127.0.0.1:8000/{ADMIN_SECRET_PATH}")
print(f"   Logout:   http://127.0.0.1:8000/{ADMIN_SECRET_PATH}/logout")
print(f"\n⚠️  IMPORTANT:")
print(f"   1. Update .env file: ADMIN_SECRET_PATH=your-secret-here")
print(f"   2. Change it to something unpredictable!")
print(f"   3. Don't share this path with anyone!")
