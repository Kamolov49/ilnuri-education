# ILM NURI — Supabase + Render tayyor yo'l

Bu versiyada app eski `data.json` logikasini saqlab qoladi, lekin `DATABASE_URL` berilsa barcha ma'lumotlar Supabase Postgres ichidagi `app_state` jadvaliga yoziladi.

## 1) Local ishga tushirish

```bash
pip install -r requirements.txt
python app.py
```

Agar `DATABASE_URL` bermasangiz, app `data.json` bilan ishlaydi.

## 2) Supabase ulash

1. Supabase'da yangi project oching.
2. Project ichidan Postgres connection string oling.
3. `.env.example` nusxasidan `.env` yarating.
4. Ichiga quyidagini yozing:

```env
SECRET_KEY=istalgan-kuchli-parol
DATABASE_URL=postgresql://postgres:PAROL@db.xxxxx.supabase.co:5432/postgres
PGSSLMODE=require
```

5. Birinchi marta bazani to'ldirish uchun:

```bash
python init_supabase.py
```

Bu `app_state` jadvalini yaratadi va lokal `data.json` ma'lumotini Supabase'ga yuklaydi.

## 3) Render deploy

1. Loyihani GitHub'ga joylang.
2. Render'da **New + Web Service** qiling.
3. Repo'ni ulang.
4. Build Command:

```bash
pip install -r requirements.txt
```

5. Start Command:

```bash
gunicorn app:app
```

6. Environment Variables qo'shing:

- `SECRET_KEY`
- `DATABASE_URL`
- `PGSSLMODE=require`

7. Deploy bosing.

## 4) Muhim eslatma

- Render'da local fayllar doimiy emas.
- Shu sabab production'da `DATABASE_URL` bo'lishi shart.
- App ichidagi barcha eski route'lar saqlangan; faqat storage layer o'zgargan.
