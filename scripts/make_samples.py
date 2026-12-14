"""Rebuild the two synthetic visual fixtures from scratch."""

from fractions import Fraction
from pathlib import Path

import av
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "fixtures"


def font(size):
    for face in ("C:/Windows/Fonts/arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(face, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def card(offset=0):
    im = Image.new("RGB", (640, 360), "#f7f6ef")
    paint = ImageDraw.Draw(im)
    paint.rectangle((0, 0, 17, 360), fill="#368675")
    paint.text((45, 36), "FIELD SERVICE", font=font(19), fill="#346559")
    paint.text((45, 77), "CONTACT RECORD", font=font(36), fill="#1b3435")
    paint.line((45, 138, 592, 138), fill="#b4c6bb", width=2)
    paint.text((55 + offset, 157), "13800000001", font=font(43), fill="#102522")
    paint.text((48, 246), "Ticket  WO-102", font=font(25), fill="#45625d")
    return im


def generate():
    TARGET.mkdir(exist_ok=True)
    card().save(TARGET / "contact-card.png")
    with av.open(str(TARGET / "service-clip.mp4"), "w") as out:
        stream = out.add_stream("libx264", rate=8)
        audio = out.add_stream("aac", rate=48000)
        audio.layout = "mono"
        stream.width, stream.height, stream.pix_fmt = 640, 360, "yuv420p"
        for i in range(24):
            frame = av.VideoFrame.from_ndarray(np.asarray(card(i * 3)), format="rgb24")
            frame.time_base, frame.pts = Fraction(1, 8), i
            for packet in stream.encode(frame):
                out.mux(packet)
            samples = np.arange(i * 6000, (i + 1) * 6000)
            tone = (0.03 * np.sin(samples * 2 * np.pi * 330 / 48000)).astype("float32")
            sound = av.AudioFrame.from_ndarray(tone[None, :], format="fltp", layout="mono")
            sound.sample_rate, sound.pts, sound.time_base = 48000, i * 6000, Fraction(1, 48000)
            for packet in audio.encode(sound):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
        for packet in audio.encode():
            out.mux(packet)


if __name__ == "__main__":
    generate()
