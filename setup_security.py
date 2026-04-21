#!/usr/bin/env python
"""
Security Setup Script
Generates secure environment variables for production deployment
"""
import secrets
import os

def generate_secure_env():
    """Generate a .env file with secure random values"""
    
    env_template = """# ══════════════════════════════════════════════
#  EDUSITE - SECURE ENVIRONMENT CONFIGURATION
#  Generated automatically by setup_security.py
# ══════════════════════════════════════════════

# Main secret key for encryption and sessions
SECRET_KEY={secret_key}

# Database configuration (optional - falls back to data.json if not set)
# DATABASE_URL=postgresql://postgres:password@db.xxxxx.supabase.co:5432/postgres
PGSSLMODE=require

# Debug mode (set to False in production)
DEBUG=False

# Allowed hosts (comma-separated) - Add your domain here
ALLOWED_HOSTS=localhost,127.0.0.1

# CORS allowed origins (comma-separated) - Add your frontend URL here
ALLOWED_ORIGINS=http://localhost:8000,http://127.0.0.1:8000

# Secret admin panel path (CHANGE THIS!)
# This makes admin panel URL unpredictable
ADMIN_SECRET_PATH={admin_path}

# Default admin credentials (SECURE RANDOM PASSWORDS GENERATED)
DEFAULT_ADMIN_USERNAME=admin
DEFAULT_ADMIN_PASSWORD={admin_pass}
DEFAULT_MANAGER_PASSWORD={manager_pass}
DEFAULT_RECEPTIONIST_PASSWORD={receptionist_pass}

# ══════════════════════════════════════════════
#  IMPORTANT SECURITY NOTES:
# ══════════════════════════════════════════════
# 1. NEVER commit this .env file to git
# 2. Store passwords securely (use password manager)
# 3. Change DEFAULT_ADMIN_USERNAME for extra security
# 4. Change ADMIN_SECRET_PATH to something unique
# 5. Configure DATABASE_URL for production
# 6. Update ALLOWED_HOSTS with your actual domain
# 7. Set DEBUG=False before deploying
# ══════════════════════════════════════════════
"""
    
    # Generate secure random values
    secret_key = secrets.token_hex(32)
    admin_path = f"control-{secrets.token_hex(8)}"
    admin_pass = secrets.token_urlsafe(16)
    manager_pass = secrets.token_urlsafe(16)
    receptionist_pass = secrets.token_urlsafe(16)
    
    # Fill template
    env_content = env_template.format(
        secret_key=secret_key,
        admin_path=admin_path,
        admin_pass=admin_pass,
        manager_pass=manager_pass,
        receptionist_pass=receptionist_pass
    )
    
    # Check if .env already exists
    if os.path.exists('.env'):
        response = input("⚠️  .env file already exists. Overwrite? (y/N): ")
        if response.lower() != 'y':
            print("❌ Operation cancelled")
            return
    
    # Write .env file
    with open('.env', 'w', encoding='utf-8') as f:
        f.write(env_content)
    
    print("\n✅ Secure .env file generated successfully!")
    print("\n🔐 Your secure credentials:")
    print(f"   Admin Path:         /{admin_path}")
    print(f"   Admin Password:     {admin_pass}")
    print(f"   Manager Password:   {manager_pass}")
    print(f"   Receptionist Pass:  {receptionist_pass}")
    print(f"\n⚠️  IMPORTANT: Save these in a secure password manager!")
    print("📁 .env file created - DO NOT commit to git")
    print(f"\n Admin Panel URL: http://127.0.0.1:8000/{admin_path}/login")
    print("\n🚀 Next steps:")
    print("   1. Review .env file")
    print("   2. Update ALLOWED_HOSTS with your domain")
    print("   3. Configure DATABASE_URL if using PostgreSQL")
    print("   4. Run: python app.py")

if __name__ == '__main__':
    generate_secure_env()
