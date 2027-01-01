FROM python:3.14-slim

# Browsers go to a fixed path, not root's home, so the non-root user below
# can run them.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

COPY requirements.txt .
# --only-shell: the headless shell is all a renderer needs, and much smaller
# than full Chromium. --with-deps installs the system libraries it links.
# libatomic1: playwright's own Node needs it from 1.66 on, before it can
# install anything itself, and the slim image has none.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && pip --no-cache-dir install -r requirements.txt \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 browser
WORKDIR /app
COPY . /app
USER 10001

EXPOSE 8000
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
