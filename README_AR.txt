بوت استضافة بوتات تيليجرام - حزمة كاملة جاهزة

التشغيل محلياً:
  pip install -r requirements.txt
  python main.py

Railway:
  ارفع الملفات (Procfile و railway.json جاهزة) وسيعمل: python main.py
  أو ضع المتغيرات في Railway > Variables بدل ملف .env:
  BOT_TOKEN / SUPER_ADMIN_ID / MONGO_URI / MONGO_DB_NAME / BACKUP_INTERVAL

MongoDB Atlas: من Network Access أضف 0.0.0.0/0.
عند نجاح الاتصال يظهر في السجل: "MongoDB متصل". الأمر /backup للأدمن لنسخة فورية.

تنبيه أمني: ملفا .env و config.env (نسخة ظاهرة) فيهما التوكن ورابط MongoDB، لا ترفعه على GitHub (موجود في .gitignore).
