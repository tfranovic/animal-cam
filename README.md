# animal-cam

Watches a Blink account for new clips, frames them for Instagram Reels, and decides
locally whether each clip clearly shows an animal ("auto") or needs approval ("ask").
Posting to Instagram and Home Assistant packaging are not built yet.

## Setup

Needs Python 3.13 and ffmpeg.

    python3.13 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    mkdir -p models
    curl -fL -o models/yolox_s.onnx https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx
    echo "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063  models/yolox_s.onnx" | shasum -a 256 -c

The CLIP models download automatically on first use.

## Use

    .venv/bin/python blink_test.py                      # log in to Blink and test a download
    .venv/bin/python watcher.py                         # watch for new clips
    .venv/bin/python watcher.py --once --backfill 2     # process the 2 newest and exit

Framing (landscape, square or portrait), crop position and audio are set per camera in
options.json. Login tokens, clips, models and state stay local and are ignored by git.
