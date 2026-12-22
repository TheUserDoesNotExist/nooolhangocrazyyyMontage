"""python test_montage.py : vérifie le découpage puis un vrai rendu sur des fichiers générés."""
import random
import shutil
import subprocess
import sys
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from math import ceil
from pathlib import Path

import montage as m

fps = Fraction(30000, 1001)
for clip_len, total in [(200, 5000), (30, 5000), (4, 300), (60, 1)]:
    low, high = zone = m.usable(clip_len)
    cuts = m.plan_cuts(zone, total, fps)
    assert sum(f for _, f in cuts) == total
    assert all(low <= s and s + f / fps <= high + 1e-6 for s, f in cuts)
    assert all(3 <= f / fps + 0.02 and f / fps <= 4.02 for _, f in cuts[:-1])
assert m.usable(200) == (15, 180) and m.usable(200, 0, 0) == (0, 200) and m.usable(4) == (0, 4)
low, high = m.usable(30)
assert 0 < low and high < 30 and abs(high - low - 16) < 1e-6
# Vrai mélange : jamais d'intro ni d'outro, et deux morceaux voisins viennent de moments éloignés, même quand le clip est rejoué.
for clip_len, apart in ((200, 12), (150, 8), (90, 4)):
    for _ in range(30):
        cuts = m.plan_cuts(m.usable(clip_len), 9000, fps)
        starts = [s for s, _ in cuts]
        assert min(starts) >= 15 and max(s + f / fps for s, f in cuts) <= clip_len - 20 + 1e-6
        near = min(abs(a - b) for a, b in zip(starts, starts[1:]))
        assert near > apart, (clip_len, near)
try:
    m.usable(2)
    raise SystemExit("clip trop court accepté")
except ValueError:
    pass


# Timeline : quelle que soit la suite de retouches, la durée totale est gardée et chaque extrait reste dans le clip.
random.seed(5)
ZONE = 10, 40
cuts = m.plan_cuts(ZONE, 3000, fps)
assert sorted(m.move_cut(cuts, 2, 7)) == sorted(cuts) and m.move_cut(cuts, 2, 7)[6] == cuts[2]
assert m.move_cut(cuts, 5, 0)[0] == cuts[5] and m.move_cut(cuts, 3, 3) == cuts
assert m.split_cut(cuts, 0, 3, fps) is cuts and len(m.split_cut(cuts, 0, 45, fps)) == len(cuts) + 1
assert m.remove_cut(cuts, 4, ZONE, fps)[4] == cuts[5]
for _ in range(3000):
    i = random.randrange(len(cuts) - 1)
    cuts = random.choice([lambda: m.other_cut(cuts, i, ZONE, fps), lambda: m.remove_cut(cuts, i, ZONE, fps),
                          lambda: m.move_cut(cuts, i, random.randrange(len(cuts) + 1)),
                          lambda: m.trim_cut(cuts, i, random.randint(-200, 200), ZONE, fps),
                          lambda: m.split_cut(cuts, i, random.randint(0, 90), fps) if len(cuts) < 60 else cuts])()
    assert sum(f for _, f in cuts) == 3000
    assert all(s > 9.999 and s + f / fps <= 40.001 and f >= 0.5 * fps - 1 for s, f in cuts), cuts


def ff(*args):
    subprocess.run([m.tool("ffmpeg"), "-v", "error", "-y", *map(str, args)], check=True)


def luma(path, t, crop, plane="y"):
    """Luminosité moyenne (0-255) d'une zone de l'image à l'instant t."""
    raw = subprocess.run([m.tool("ffmpeg"), "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", "-vf",
                          f"format=yuv444p,extractplanes={plane},crop={crop},scale=1:1:flags=area", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         check=True, capture_output=True).stdout
    return raw[0]


def check(d, style):
    out = d / f"{style[:5]}.mp4"
    m.render(d / "clip.mp4", d / "logo.png", "L'ÉTÉ : 100% \"DRILL\"", next(iter(m.FONTS.values())), style, m.default_layout(style),
             d / "beat.mp3", out)
    r = m.Runner()
    beat_len, _ = m.probe(r, d / "beat.mp3", "a")
    video_len, out_fps = m.probe(r, out, "v")
    audio_len, _ = m.probe(r, out, "a")
    assert out_fps == Fraction(24000, 1001), out_fps
    assert abs(video_len - beat_len) < 0.1 and abs(audio_len - beat_len) < 0.1, (video_len, audio_len, beat_len)
    n = int(r.run([m.tool("ffprobe"), "-v", "error", "-count_frames", "-select_streams", "v", "-show_entries",
                   "stream=nb_read_frames", "-of", "csv=p=0", str(out)]).strip().strip(","))
    size = r.run([m.tool("ffprobe"), "-v", "error", "-select_streams", "v", "-show_entries", "stream=width,height",
                  "-of", "csv=p=0", str(out)]).strip()
    assert size == "2560,1440", size
    assert n == ceil(beat_len * out_fps), n
    # Fond éteint à la fin alors que le titre reste ; clair au milieu ; à mi-fondu, entre les deux.
    corner, y = "iw/4:ih/6:iw/4:0", int(m.STYLES[style]["title_y"] * 1440)
    mid, fading, end = (luma(out, t, corner) for t in (8, beat_len - 5.5, beat_len - 2))
    assert end <= 2 and end + 10 < fading < mid - 10, (mid, fading, end)
    assert luma(out, beat_len - 2, f"1000:60:780:{y - 30}") > 60
    if m.STYLES[style]["warning"]:
        # Rouge du WARNING plein, à moitié éteint puis parti ; logo (rouge ici) absent jusque-là, présent ensuite.
        full, half, gone = (luma(out, t, "1000:120:780:600", "v") for t in (3, 5.5, 6.2))
        assert full - 10 > half > gone + 5, (full, half, gone)
        before, during, after = (luma(out, t, "200:100:1180:1220", "v") for t in (1, 5.5, 6.2))
        assert max(before, during) <= 130 and after > 140, (before, during, after)
    if len(sys.argv) > 1:
        shutil.copy(out, sys.argv[1])


with tempfile.TemporaryDirectory() as d:
    d = Path(d) / "dossier d'été"
    d.mkdir()
    ff("-f", "lavfi", "-i", "testsrc2=s=1280x960:r=24000/1001:d=12", "-f", "lavfi", "-i", "sine=200:d=12", d / "clip.mp4")
    ff("-f", "lavfi", "-i", "color=red@0.6:s=600x300,format=rgba", "-frames:v", "1", d / "logo.png")
    ff("-f", "lavfi", "-i", "sine=880:d=20.3", d / "beat.mp3")
    font, first = next(iter(m.FONTS.values())), next(iter(m.STYLES))
    for clip in (None, d / "clip.mp4"):
        layers = m.preview(clip, d / "logo.png", "TEST", font, first, 720, m.Runner())
        assert set(layers) == {"background", "logo", "title", *(f"warning{i}" for i in range(m.FADE_STEPS))}
        png = layers["background"]
        assert png[:4] == b"\x89PNG" and png[16:24] == (720).to_bytes(4) + (406).to_bytes(4), png[16:24]
    # Titre déplacé en haut à gauche, logo masqué ; puis tout masqué.
    old, new = "400:60:1080:1043", "200:60:540:258"
    for layout, bright in (({"logo": None, "title": (0.25, 0.2), "warning": False}, True),
                           ({"logo": None, "title": None, "warning": False}, False)):
        work = Path(tempfile.mkdtemp(dir=d))
        m.make_overlay(m.Runner(), work, None, "TEST", font, m.STYLES[first], layout)
        assert luma(work / "overlay.png", 0, old) == 0 and (luma(work / "overlay.png", 0, new) > 60) == bright, layout
    # Le titre le plus long possible, dans la police la plus large, n'est pas coupé à droite.
    heights = []
    for count in (45, 50):  # coupés au même endroit, ils auraient la même hauteur
        work = Path(tempfile.mkdtemp(dir=d))
        m.make_sprites(m.Runner(), work, None, "W" * count, m.FONTS["Nosifer (coulures)"], m.STYLES[first] | {"angle": 0})
        heights.append(m.bounds(m.Runner(), ["-i", work / "title.png"], "alphaextract", work, "vide")[1])
    assert heights[0] > heights[1], heights
    # Lecture depuis la 14e seconde : images dans l'ordre et au bon rythme, éteintes à la fin, puis nettoyage.
    rate = Fraction(24000, 1001)
    plan = m.plan_cuts((0, 12), ceil(20.3 * rate), rate)
    player = m.Player(d / "clip.mp4", d / "beat.mp3", plan, rate, first, round(14 * rate), 320, 180)
    times, sizes, seen, last = [], set(), set(), None
    while not (player.done and player.frames.empty()):
        try:
            when, last = player.frames.get(timeout=0.5)
            times.append(when)
            sizes.add(len(last))
            seen.add(last)
        except m.queue.Empty:
            pass
    with wave.open(player.wav) as sound:
        sound_len = sound.getnframes() / sound.getframerate()
    player.stop()
    assert abs(sound_len - 6.3) < 0.1
    # Le clip a du son, comme un vrai : avant l'extinction (3,5 s de noir), chaque image doit être différente.
    assert len(seen) >= (16.8 - 14) * rate - 3, len(seen)
    assert not player.error and len(times) == ceil(20.3 * rate) - round(14 * rate), (player.error, len(times))
    assert all(abs(b - a - 1 / rate) < 0.001 for a, b in zip(times, times[1:])) and abs(times[0] - 14) < 0.03
    assert len(sizes) == 1 and max(last[20:]) <= 2
    assert all(f.is_file() for f in m.FONTS.values()) and m.DEFAULT_LOGO.is_file()
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda style: check(d, style), m.STYLES))
print("OK")
