"""Decide locally whether a clip can be posted automatically or needs approval.

"auto" needs a clear animal in at least two frames and no sign of a person.
Everything else, including any doubt, is "ask".
"""

import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

import numpy as np
import onnxruntime as ort
from fastembed import ImageEmbedding, TextEmbedding
from PIL import Image

MODELS = Path(__file__).resolve().parent / "models"
THREADS = 2
ANIMAL_SCORE = 0.9
ANIMAL_FRAMES = 2
PERSON_SCORE = 0.75  # the cardinal scores up to 0.67 as "person"; real people 0.91+
LABELS = {
    "animal": ["a photo of a bird", "a close-up photo of a bird", "a photo of a squirrel",
               "a close-up photo of squirrel fur", "an animal's furry tail"],
    "person": ["a photo of a person", "a photo of a human hand", "a photo of a person's face"],
    "empty": ["a photo of the side of a house with a window and no animals",
              "an empty box with dry leaves", "an empty porch", "dry leaves"],
}


def unit(x):
    x = np.array(list(x))
    return x / np.linalg.norm(x, axis=1, keepdims=True)


@lru_cache(maxsize=1)
def load_models():
    opts = {"cache_dir": str(MODELS), "threads": THREADS}
    text = TextEmbedding("Qdrant/clip-ViT-B-32-text", **opts)
    labels = unit(text.embed([p for group in LABELS.values() for p in group]))
    images = ImageEmbedding("Qdrant/clip-ViT-B-32-vision", **opts)
    options = ort.SessionOptions()
    options.intra_op_num_threads = THREADS
    people = ort.InferenceSession(str(MODELS / "yolox_s.onnx"), options,
                                  providers=["CPUExecutionProvider"])
    return images, labels, people


def animal_scores(frames):
    images, labels, _ = load_models()
    logits = 100 * unit(images.embed([str(f) for f in frames], batch_size=8)) @ labels.T
    probs = np.exp(logits - logits.max(axis=1, keepdims=True))
    probs /= probs.sum(axis=1, keepdims=True)
    return probs[:, : len(LABELS["animal"])].sum(axis=1)


def person_score(frame):
    _, _, people = load_models()
    with Image.open(frame) as image:
        image = image.convert("RGB")
        image.thumbnail((640, 640))
        bgr = np.asarray(image)[:, :, ::-1]
    canvas = np.full((640, 640, 3), 114, np.float32)
    canvas[: bgr.shape[0], : bgr.shape[1]] = bgr
    out = people.run(None, {people.get_inputs()[0].name: canvas.transpose(2, 0, 1)[None]})[0][0]
    return float((out[:, 4] * out[:, 5]).max())


def decide(clip):
    """Return ("auto" or "ask", reason)."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "fatal", "-i", str(clip), "-vf",
             "fps=2,scale=640:-2", "-q:v", "2", f"{tmp}/%04d.jpg"],
            check=True, timeout=120,
        )
        frames = sorted(Path(tmp).glob("*.jpg"))
        if len(frames) < 4:
            return "ask", "too few readable frames"
        person = max(person_score(f) for f in frames)
        if person >= PERSON_SCORE:
            return "ask", f"possible person ({person:.2f})"
        scores = animal_scores(frames[::2])
        hits = int((scores >= ANIMAL_SCORE).sum())
        if hits >= ANIMAL_FRAMES:
            return "auto", f"animal in {hits} of {len(scores)} frames"
        return "ask", f"no clear animal (best {scores.max():.2f}, {hits} strong frames)"
