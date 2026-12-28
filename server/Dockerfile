FROM python:3.13-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# Поза /srv: тести монтують код поверх /srv і сховали б голос.
ENV VOICE_DIR=/opt/voices
WORKDIR /srv

# Голос завантажується під час збирання, щоб сервер стартував без інтернету.
# Ревізію й контрольні суми закріплено: інакше файл міг би змінитися непомітно.
# Голос tetiana: один диктор, 22 050 Гц, дані Apache 2.0 (див. MODEL_CARD).
# Папку створюємо окремо: інакше ADD дав би їй права 644 і appuser не зміг би в неї зайти.
RUN mkdir -p /opt/voices
ARG VOICE_URL=https://huggingface.co/rhasspy/piper-voices/resolve/6992629d6fdfcf57cbf19cae34e747a532a390f6/uk/uk_UA/tetiana/high
ADD --chmod=644 --checksum=sha256:1206d8447b99632badeb63d6132241f76cf551874e5254eb8836db36aed7c85c \
    ${VOICE_URL}/uk_UA-tetiana-high.onnx /opt/voices/uk_UA-tetiana-high.onnx
ADD --chmod=644 --checksum=sha256:c96a051028976afc74269f73470651384deb6872431f890cad3b6424d09e812b \
    ${VOICE_URL}/uk_UA-tetiana-high.onnx.json /opt/voices/uk_UA-tetiana-high.onnx.json
ADD --chmod=644 --checksum=sha256:78aa34be26a6b2bc087767f28d824831f1e8614dcbc92f2d80fd745011fffdcc \
    ${VOICE_URL}/MODEL_CARD /opt/voices/uk_UA-tetiana-high.MODEL_CARD

# Окремо від коду: шар із бібліотеками не перезбирається після кожної правки
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home appuser


# Код і тести монтуються в /srv під час запуску, тож образ не треба перезбирати після правок.
FROM base AS test

COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt

USER appuser
CMD ["pytest", "-q"]


# Остання ціль: саме її збирає docker build без --target.
FROM base AS runtime

COPY app ./app

USER appuser

EXPOSE 8000
# Один процес: історія розмови зберігається в пам'яті.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
