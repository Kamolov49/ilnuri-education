import json
import os

from app import bootstrap_remote_db, get_database_url, load_data


def main():
    if not get_database_url():
        raise SystemExit('DATABASE_URL topilmadi. Avval .env yoki environment variable ichiga qo\'ying.')

    result = bootstrap_remote_db()
    data = load_data()
    print(f'[OK] Remote DB holati: {result}')
    print(
        json.dumps(
            {
                'courses': len(data.get('courses', [])),
                'teachers': len(data.get('teachers', [])),
                'enrollments': len(data.get('enrollments', [])),
                'trial_bookings': len(data.get('trial_bookings', [])),
                'blog_posts': len(data.get('blog_posts', [])),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == '__main__':
    main()
