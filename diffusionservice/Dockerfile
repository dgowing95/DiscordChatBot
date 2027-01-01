FROM python:3.14-slim

COPY requirements.txt .
# CUDA torch wheels (they bundle the nvidia-* runtime libs); cu128 works with
# CUDA >= 12.8 node drivers.
RUN pip --no-cache-dir install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128
RUN pip --no-cache-dir install -r requirements.txt

WORKDIR /app
ADD . /app

# Model cache: k8s/compose mounts the diffusers volume here (HF_HOME).
ENV HF_HOME=/models
# By default transformers 5.27 downloads compiled kernels from the Hub and runs
# them when a model loads. Off: nothing but the model itself is fetched, and a
# cached model starts without the Hub.
ENV USE_HUB_KERNELS=NO
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
