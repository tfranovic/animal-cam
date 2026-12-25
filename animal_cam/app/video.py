"""Convert clips to Instagram-ready vertical videos with ffmpeg."""

import json
import subprocess


def probe_seconds(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout
    return float(json.loads(out)["format"]["duration"])


def video_filter(cam):
    """Fit the clip on a 1080x1920 canvas over a blurred copy of itself."""
    crop = ""
    if cam.framing != "landscape":
        width = "ih" if cam.framing == "square" else "ih*4/5"
        x = f"max(0,min(iw-ow,iw*{cam.crop_position / 100}-ow/2))"
        crop = f"crop=w='min(iw,{width})':h=ih:x='{x}':y=0,"
    return (
        "[0:v:0]fps=30,split=2[a][b];"
        "[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
        "gblur=sigma=12,scale=1080:1920,setsar=1[bg];"
        f"[b]{crop}scale=1080:-2,setsar=1[fg];"
        "[bg][fg]overlay=0:(H-h)/2:shortest=1,format=yuv420p[v]"
    )


def convert(src, dst, cam):
    """Make a 9:16 H.264 MP4 that meets Instagram's Reel specs."""
    audio = (
        ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-ar", "48000"]
        if cam.audio else ["-an"]
    )
    tmp = dst.with_suffix(".part.mp4")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src),
         "-filter_complex", video_filter(cam), "-map", "[v]", *audio,
         "-map_metadata", "-1",
         "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-maxrate", "20M",
         "-bufsize", "40M", "-g", "60", "-bf", "0", "-flags", "+cgop",
         "-use_editlist", "0", "-movflags", "+faststart", str(tmp)],
        check=True, capture_output=True, text=True, timeout=600,
    )
    tmp.replace(dst)
