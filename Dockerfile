FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 DEBIAN_FRONTEND=noninteractive

# أدوات تثبيت المكتبات + متصفح Chromium و ChromeDriver + خطوط (عربي وإيموجي) لبوتات المستخدمين
RUN apt-get update && apt-get install -y --no-install-recommends \
        git build-essential ca-certificates procps zip unzip curl wget \
        chromium chromium-driver \
        fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji \
        xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

# مكتبات النظام التي يحتاجها متصفح Playwright
RUN pip install playwright && (playwright install-deps chromium || true) \
    && pip uninstall -y playwright && rm -rf /var/lib/apt/lists/*

# السيرفر يعمل كـ root: نضيف --no-sandbox تلقائياً لكل تشغيل لـ Chromium
# ونجعل google-chrome يشير إليه حتى يعمل كود Selenium العادي بدون تعديل
RUN printf 'export CHROMIUM_FLAGS="$CHROMIUM_FLAGS --no-sandbox --disable-dev-shm-usage --disable-gpu"\n' > /etc/chromium.d/zz-hosting \
    && ln -sf /usr/bin/chromium /usr/bin/google-chrome \
    && ln -sf /usr/bin/chromium /usr/bin/google-chrome-stable \
    && ln -sf /usr/bin/chromium /usr/bin/chrome

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

EXPOSE 8080
CMD ["python", "boot.py"]
