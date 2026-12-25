FROM python:3.13-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Models are baked in, so clips are checked without any network access.
ENV ANIMAL_CAM_MODELS=/models
ADD --checksum=sha256:c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx /models/yolox_s.onnx
RUN python -c "from fastembed import ImageEmbedding as I, TextEmbedding as T; \
I('Qdrant/clip-ViT-B-32-vision', cache_dir='/models'); T('Qdrant/clip-ViT-B-32-text', cache_dir='/models')"
ENV HF_HUB_OFFLINE=1 PYTHONUNBUFFERED=1 ANIMAL_CAM_DATA=/data ANIMAL_CAM_MEDIA=/media/animal_cam

COPY app/ .
CMD ["python", "main.py"]
