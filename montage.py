"""Clip + logo + nom de prod + mp3 -> vidéo 1440p montée en morceaux mélangés."""
import ctypes
import json
import os
import queue
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import winsound
from fractions import Fraction
from math import ceil
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

W, H = 2560, 1440
# Mesuré sur les vidéos de la chaîne, en proportion de l'image (largeurs/hauteurs max, centres verticaux).
STYLES = {
    "Incliné (vidéos récentes)": dict(
        logo_w=0.24, logo_h=0.3, title_w=0.76, title_h=0.125, title_y=0.745, angle=6.4, tint=2, warning=False),
    "Droit (titre au centre)": dict(
        logo_w=0.15, logo_h=0.17, logo_bottom=0.967, title_w=0.81, title_h=0.36, title_y=0.5, angle=0, tint=0, warning=True),
}
TITLE_MAX = 50
WARNING_LEN = 6  # secondes, avant l'apparition du logo et du titre
WARNING_FADE = 1  # dernière seconde du WARNING, en fondu
FADE_STEPS = 10  # paliers de ce fondu dans l'aperçu
WARNING = """THIS BEAT IS NOT FREE. THIS BEAT IS ONLY FREE FOR
NON PROFIT. IF YOU WISH TO POST ON STREAMING PLATFORMS ON SPOTIFY,
APPLE MUSIC, ETC. YOU NEED TO PURCHASE A
LICENSE & MUST CREDIT "NOOOLHANGOCRAZYYY\""""
FADE_LEN, BLACK_END = 6.0, 3.5  # le clip s'éteint, logo et titre restent sur fond noir
CUT_MIN, CUT_MAX = 3.0, 4.0
# Polices choisies d'après les titres de la chaîne ; embarquées dans l'exe.
BUNDLE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
DEFAULT_LOGO = BUNDLE / "logo" / "N_chrome_transparent.png"
FONT_FILES = BUNDLE / "fonts"
FOLDERS = {"clip": Path.home() / "Videos/Clips", "beat": Path.home() / "Music/BEATS"}  # ouverts par défaut
FONTS = {name: FONT_FILES / f"{file}.ttf" for name, file in {
    "Archivo Expanded (large)": "ArchivoExpanded-ExtraBold",
    "Montserrat (moderne)": "Montserrat-ExtraBold",
    "Anton (haute)": "Anton-Regular",
    "Bowlby One (épaisse)": "BowlbyOne-Regular",
    "Bungee (carrée)": "Bungee-Regular",
    "Special Elite (machine à écrire)": "SpecialElite-Regular",
    "Playfair Display SC (élégante)": "PlayfairDisplaySC-Black",
    "Cinzel (film)": "Cinzel-Black",
    "New Rocker (gothique)": "NewRocker-Regular",
    "Pirata One (gothique étroite)": "PirataOne-Regular",
    "Nosifer (coulures)": "Nosifer-Regular",
    "Rubik Glitch (glitch)": "RubikGlitch-Regular",
    "Rubik Distressed (usée)": "RubikDistressed-Regular",
    "Protest Guerrilla (découpée)": "ProtestGuerrilla-Regular",
    "Saira Stencil One (pochoir)": "SairaStencilOne-Regular",
    "Permanent Marker (marqueur)": "PermanentMarker-Regular",
}.items()}
FONTS_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"


class Cancelled(Exception):
    pass


def tool(name):
    """ffmpeg posé à côté de l'exe, sinon celui du PATH."""
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent
    found = shutil.which(name, path=str(base)) or shutil.which(name)
    if not found:
        raise RuntimeError(f"{name} est introuvable. Installe-le avec : winget install Gyan.FFmpeg")
    return found


class Runner:
    """Lance ffmpeg/ffprobe, avec annulation possible depuis l'interface."""

    def __init__(self):
        self.proc = None
        self.cancelled = False

    def run(self, args, cwd=None):
        if self.cancelled:
            raise Cancelled
        self.proc = subprocess.Popen(
            args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
        if self.cancelled:
            self.proc.kill()
        out, err = self.proc.communicate()
        if self.cancelled:
            raise Cancelled
        if self.proc.returncode:
            raise RuntimeError(err.strip()[-800:] or "ffmpeg a échoué")
        return out

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


def probe(runner, path, kind):
    """Durée en secondes et images/s du premier flux vidéo ("v") ou audio ("a")."""
    info = json.loads(runner.run([
        tool("ffprobe"), "-v", "error", "-select_streams", f"{kind}:0", "-show_entries",
        "stream=duration,r_frame_rate:format=duration", "-of", "json", str(path)]))
    if not info.get("streams"):
        raise ValueError(f"{Path(path).name} ne contient pas de {'vidéo' if kind == 'v' else 'son'}.")
    stream = info["streams"][0]
    duration = stream.get("duration") or info.get("format", {}).get("duration")
    if not duration:
        raise ValueError(f"Durée illisible : {Path(path).name}")
    num, den = map(int, stream["r_frame_rate"].split("/"))
    fps = Fraction(num, den) if num and den else Fraction(30)
    return float(duration), fps if 10 <= fps <= 60 else Fraction(30)


INTRO, OUTRO = 15, 20  # secondes du clip évitées par défaut au début et à la fin


def usable(clip_len, intro=INTRO, outro=OUTRO):
    """Zone du clip (début, fin) où piocher, sans intro ni outro. Sur un clip court, l'exclusion est réduite :
    il reste toujours au moins la moitié du clip, et si possible 4 morceaux."""
    if clip_len < CUT_MAX:
        raise ValueError(f"Le clip doit durer au moins {CUT_MAX:.0f} secondes.")
    keep = min(clip_len, max(4 * CUT_MAX, clip_len / 2))
    ratio = min(1, (clip_len - keep) / max(intro + outro, 0.001))
    return intro * ratio, clip_len - outro * ratio


def mix(pieces, before):
    """Mélange les morceaux en éloignant dans le clip ceux qui se suivent. `before` : début du morceau précédent."""
    best, best_gap = pieces, -1
    for _ in range(40):
        rest, order, last = random.sample(pieces, len(pieces)), [], before
        gap = float("inf")
        while rest:
            # Parmi 4 morceaux tirés au hasard, on prend le plus éloigné du précédent.
            pick = 0 if last is None else max(range(min(4, len(rest))), key=lambda k: abs(rest[k][0] - last))
            piece = rest.pop(pick)
            if last is not None:
                gap = min(gap, abs(piece[0] - last))
            order.append(piece)
            last = piece[0]
        if gap > best_gap:
            best, best_gap = order, gap
    return best


def plan_cuts(zone, total_frames, fps):
    """Liste (début en s, nb d'images) : toute la zone (début, fin) du clip est utilisée avant d'être rejouée."""
    low, high = zone
    cuts, left = [], total_frames
    while left > 0:
        # Départ décalé au hasard : les morceaux changent d'un passage à l'autre.
        pieces, pos = [], low + random.uniform(0, max(0, min(CUT_MIN, high - low - CUT_MAX)))
        while True:
            frames = round(random.uniform(CUT_MIN, CUT_MAX) * fps)
            if pos + float(frames / fps) > high:
                break
            pieces.append((pos, frames))
            pos += float(frames / fps)
        for start, frames in mix(pieces, cuts[-1][0] if cuts else None):
            if left <= 0:
                break
            cuts.append((start, min(frames, left)))
            left -= frames
    return cuts


def bounds(runner, inputs, chain, cwd, empty):
    """Rectangle réellement dessiné, sous la forme w:h:x:y."""
    out = runner.run([tool("ffmpeg"), "-v", "error", *inputs, "-vf",
                      f"{chain},bbox=min_val=40,metadata=print:file=-", "-frames:v", "1", "-f", "null", "-"], cwd)
    box = dict(line.removeprefix("lavfi.bbox.").split("=") for line in out.splitlines() if "bbox." in line)
    if "w" not in box:
        raise ValueError(empty)
    return tuple(int(box[k]) for k in ("w", "h", "x1", "y1"))


# Retouches de la timeline. Un plan est une liste (début dans le clip en s, nb d'images) ; sa durée totale ne change jamais.
MIN_CUT = 0.5


def other_cut(cuts, i, zone, fps):
    """Remplace le morceau i par un autre extrait, le plus loin possible de ceux déjà utilisés."""
    start, frames = cuts[i]
    low, high = zone
    options = [random.uniform(low, max(low, high - float(frames / fps))) for _ in range(40)]
    best = max(options, key=lambda o: min(abs(o - s) for s, _ in cuts))
    return cuts[:i] + [(best, frames)] + cuts[i + 1:]


def remove_cut(cuts, i, zone, fps):
    """Enlève le morceau i ; la suite avance et un nouvel extrait complète la fin."""
    moved = cuts[:i] + cuts[i + 1:] + [cuts[i]]
    return other_cut(moved, len(moved) - 1, zone, fps)


def move_cut(cuts, i, to):
    """Déplace le morceau i devant le morceau numéro `to`."""
    rest = cuts[:i] + cuts[i + 1:]
    to -= to > i
    return rest[:to] + [cuts[i]] + rest[to:]


def split_cut(cuts, i, at, fps):
    """Coupe le morceau i après `at` images ; inchangé si une moitié serait trop courte."""
    start, frames = cuts[i]
    if min(at, frames - at) < MIN_CUT * fps:
        return cuts
    return cuts[:i] + [(start, at), (start + float(at / fps), frames - at)] + cuts[i + 1:]


def trim_cut(cuts, i, delta, zone, fps):
    """Décale la coupe entre i et i+1 de `delta` images, sans sortir de la zone utile du clip."""
    (s1, f1), (s2, f2) = cuts[i], cuts[i + 1]
    least = ceil(MIN_CUT * fps)
    low = max(least - f1, -int((s2 - zone[0]) * fps))
    high = min(f2 - least, int((zone[1] - s1) * fps) - f1)
    delta = max(min(delta, high), low) if low <= high else 0
    return cuts[:i] + [(s1, f1 + delta), (s2 + float(delta / fps), f2 - delta)] + cuts[i + 2:]


def default_layout(style):
    """Centre du logo et du titre (0 à 1 dans l'image ; None = masqué) et présence du WARNING.
    Logo au milieu de l'image, sauf si le style y met le titre : "auto" pose alors son bas à `logo_bottom`."""
    style = STYLES[style]
    return {"logo": "auto" if "logo_bottom" in style else (0.5, 0.5), "title": (0.5, style["title_y"]), "warning": style["warning"]}


def make_sprites(runner, tmp, logo, title, font, style):
    """Dessine logo.png et title.png détourés, à la taille du rendu final. None = élément absent."""
    if logo:
        logo = str(Path(logo).resolve())
        w, h, x, y = bounds(runner, ["-i", logo], "format=rgba,alphaextract", tmp, "Le logo est vide.")
        runner.run([tool("ffmpeg"), "-v", "error", "-i", logo, "-vf",
                    f"format=rgba,crop={w}:{h}:{x}:{y},scale={round(style['logo_w'] * W)}:{round(style['logo_h'] * H)}:"
                    f"force_original_aspect_ratio=decrease:flags=lanczos", "-frames:v", "1", "logo.png"], tmp)
    if title:
        # Police et titre lus en relatif : évite l'échappement des chemins Windows et du texte.
        shutil.copy(font, tmp / "font")
        (tmp / "title.txt").write_text(title, encoding="utf-8", newline="")
        canvas = ["-f", "lavfi", "-i", "color=black:s=16384x480"]
        text = "format=gray,drawtext=fontfile=font:textfile=title.txt:expansion=none:fontsize=160:fontcolor=white:x=60:y=140"
        w, h, x, y = bounds(runner, canvas, text, tmp, "Cette police ne sait pas écrire ce titre.")
        zoom = min(style["title_w"] * W / w, style["title_h"] * H / h)
        angle = f"-{style['angle']}*PI/180"
        # Marge de 40 px autour des lettres pour l'ombre floue, décalée de (6, 10).
        graph = (
            f"[0:v]{text},crop={w}:{h}:{x}:{y},scale={round(w * zoom)}:{round(h * zoom)}:flags=lanczos,"
            f"rotate={angle}:ow=rotw({angle}):oh=roth({angle}):c=black,format=gray,split[a][b];"
            f"[a]pad=iw+80:ih+80:40:40:black,split[mask][fill];[b]pad=iw+80:ih+80:46:50:black,gblur=10,split[blur][dark];"
            f"[fill]format=rgba,lutrgb=r=240:g=240:b=238[white];[white][mask]alphamerge[letters];"
            f"[dark]format=rgba,lutrgb=r=0:g=0:b=0[black];[black][blur]alphamerge[shadow];"
            f"[shadow][letters]overlay=format=rgb,format=rgba[v]")
        runner.run([tool("ffmpeg"), "-v", "error", *canvas, "-filter_complex", graph,
                    "-map", "[v]", "-frames:v", "1", "title.png"], tmp)


def warning_text(tmp):
    """Filtre qui écrit l'avertissement sur une image transparente W x H."""
    shutil.copy(FONTS_DIR / "arial.ttf", tmp / "warning_font")
    (tmp / "warning.txt").write_text(WARNING, encoding="utf-8", newline="\n")
    return (f"drawtext=fontfile=warning_font:text=WARNING:fontcolor=red:borderw=2:bordercolor=red:"
            f"fontsize={0.105 * H}:x=(w-text_w)/2:y={0.46 * H}-text_h/2,"
            f"drawtext=fontfile=warning_font:textfile=warning.txt:expansion=none:text_align=C:fontcolor=white:"
            f"fontsize={0.028 * H}:x=(w-text_w)/2:y={0.505 * H}")


def make_overlay(runner, tmp, logo, title, font, style, layout):
    """Images transparentes (logo + titre, avertissement seul) posées ensuite sur les morceaux."""
    shown = {"logo": logo, "title": title}
    shown = {k: v if layout[k] else None for k, v in shown.items()}
    make_sprites(runner, tmp, shown["logo"], shown["title"], font, style)

    def compose(name, first, keys):
        inputs, graph = [], f"[0:v]{first}[l0]"
        for i, key in enumerate(keys, 1):
            if layout[key] == "auto":
                x, y = f"{W / 2}-w/2", f"{style['logo_bottom'] * H:.1f}-h"
            else:
                x, y = f"{layout[key][0] * W:.1f}-w/2", f"{layout[key][1] * H:.1f}-h/2"
            inputs += ["-i", f"{key}.png"]
            graph += f";[l{i - 1}][{i}:v]overlay=x={x}:y={y}:format=rgb[l{i}]"
        graph += f";[l{len(keys)}]format=rgba[v]"
        runner.run([tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", f"color=black@0:s={W}x{H},format=rgba", *inputs,
                    "-filter_complex", graph, "-map", "[v]", "-frames:v", "1", name], tmp)

    compose("overlay.png", "null", [k for k in ("title", "logo") if shown[k]])
    if layout["warning"]:
        compose("warning.png", warning_text(tmp), [])


def background(style, w=W, h=H):
    """Clip mis au format, en noir et blanc contrasté. La teinte épargne les noirs, qui restent purs."""
    return (f"scale=iw*sar:ih,scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"setsar=1,format=yuv420p,pseudocolor=c0='clip((val-128)*1.1+122,16,235)':"
            f"c1='128-{style['tint']}*clip((val-30)/100,0,1)':c2=128,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")


def moving(style, fps, now, beat_len, w=W, h=H):
    """Morceau posé à l'instant `now` de la vidéo : le fondu final suit ainsi le temps global."""
    fade = min(FADE_LEN, beat_len / 3)
    return (f"{background(style, w, h)},fps={fps},tpad=stop=-1:stop_mode=clone,setpts=PTS-STARTPTS+{now:.6f}/TB,"
            f"fade=t=out:st={max(0, beat_len - BLACK_END - fade):.3f}:d={fade:.3f}")


def preview(clip, logo, title, font, style, width, runner, at=None):
    """Calques PNG (octets) à l'échelle de l'aperçu : fond (clip à l'instant `at`), logo, titre."""
    style = STYLES[style]
    source = ["-f", "lavfi", "-i", f"color=0x303030:s={W}x{H}"]
    if clip:
        at = probe(runner, clip, "v")[0] / 3 if at is None else at
        source = ["-ss", f"{at:.3f}", "-i", str(Path(clip).resolve())]
    with tempfile.TemporaryDirectory(prefix="montage_") as tmp:
        tmp = Path(tmp)
        make_sprites(runner, tmp, logo, title and title[:TITLE_MAX], font, style)
        jobs = {"background": (source, f"{background(style)},scale={width}:-2:flags=area")}
        for key, wanted in (("logo", logo), ("title", title)):
            if wanted:
                jobs[key] = ["-i", f"{key}.png"], f"scale=iw*{width / W}:-1:flags=area"
        layers = {}
        for key, (inputs, chain) in jobs.items():
            runner.run([tool("ffmpeg"), "-v", "error", *inputs, "-vf", chain, "-frames:v", "1", f"small_{key}.png"], tmp)
            layers[key] = (tmp / f"small_{key}.png").read_bytes()
        if title:  # le WARNING et les paliers de son fondu : warning0 (plein) à warning9
            runner.run([tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", f"color=black@0:s={W}x{H}:r={FADE_STEPS},format=rgba",
                        "-vf", f"{warning_text(tmp)},scale={width}:-1:flags=area,loop=-1:1:0,"
                        f"setpts=N/{FADE_STEPS}/TB,fade=t=out:st=0:d=1:alpha=1", "-frames:v", str(FADE_STEPS),
                        "-start_number", "0", "warning%d.png"], tmp)
            layers |= {f"warning{i}": (tmp / f"warning{i}.png").read_bytes() for i in range(FADE_STEPS)}
        return layers


def render(clip, logo, title, font, style, layout, beat, out, progress=lambda pct: None, runner=None, cuts=None):
    runner, style = runner or Runner(), STYLES[style]
    clip, beat, out = (Path(p).resolve() for p in (clip, beat, out))
    if out in (clip, beat) or logo and out == Path(logo).resolve():
        raise ValueError("La vidéo de sortie ne peut pas remplacer un de tes fichiers sources.")
    if layout["title"] and len(title) > TITLE_MAX:
        raise ValueError(f"Le nom de la prod est trop long ({TITLE_MAX} caractères max).")
    clip_len, fps = probe(runner, clip, "v")
    beat_len, _ = probe(runner, beat, "a")
    total = ceil(beat_len * fps)
    cuts = cuts or plan_cuts(usable(clip_len), total, fps)
    if sum(frames for _, frames in cuts) != total:
        raise ValueError("La timeline ne correspond plus à la prod : clique sur « Tout remélanger ».")

    with tempfile.TemporaryDirectory(prefix="montage_") as tmp:
        tmp = Path(tmp)
        make_overlay(runner, tmp, logo, title, font, style, layout)
        lines, done = [], 0
        for i, (start, frames) in enumerate(cuts):
            name, now = f"{i:04}.mp4", float(done / fps)
            overlays = ["-i", "overlay.png"]
            put = "[bg][1:v]overlay"
            if layout["warning"] and now < WARNING_LEN:
                overlays += ["-i", "warning.png"]
                put = (f"[bg][1:v]overlay=enable='gte(t,{WARNING_LEN})'[x];"
                       f"[2:v]settb=AVTB,loop=-1:1:0,setpts=(N/({fps})+{now:.6f})/TB,"
                       f"fade=t=out:st={WARNING_LEN - WARNING_FADE}:d={WARNING_FADE}:alpha=1[w];"
                       f"[x][w]overlay=enable='lt(t,{WARNING_LEN})'")
            graph = (
                f"[0:v]{moving(style, fps, now, beat_len)}[bg];{put},setpts=PTS-STARTPTS,format=yuv420p[v]")
            runner.run([
                tool("ffmpeg"), "-v", "error", "-ss", f"{start:.3f}", "-i", str(clip), *overlays,
                "-filter_complex", graph, "-map", "[v]", "-frames:v", str(frames),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-video_track_timescale", "90000",
                name], cwd=tmp)
            done += frames
            lines.append(f"file {name}\nduration {float(frames / fps):.6f}\n")
            progress(100 * (i + 1) / (len(cuts) + 1))
        (tmp / "list.txt").write_text("".join(lines), encoding="utf-8")
        runner.run([
            tool("ffmpeg"), "-v", "error", "-f", "concat", "-i", "list.txt", "-i", str(beat),
            "-map", "0:v", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "320k", "-ar", "48000",
            "-map_metadata", "-1", "-movflags", "+faststart", "final.mp4"], cwd=tmp)
        try:
            shutil.move(tmp / "final.mp4", out)
        except PermissionError:  # l'ancienne vidéo est ouverte dans un lecteur : on garde la nouvelle à côté
            out = out.with_stem(f"{out.stem} {time.strftime('%Hh%Mm%S')}")
            shutil.move(tmp / "final.mp4", out)
    progress(100)
    return out


THUMB_W, THUMB_H = 72, 40


def thumbnails(runner, clip):
    """Une petite image par seconde de clip (octets PPM), tirée des images clés : 1 s au lieu de 17 sur un clip 4K."""
    with tempfile.TemporaryDirectory(prefix="montage_") as tmp:
        runner.run([tool("ffmpeg"), "-v", "error", "-skip_frame", "nokey", "-i", str(Path(clip).resolve()), "-map", "0:v:0", "-vf",
                    f"fps=1,scale={THUMB_W}:{THUMB_H}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
                    f"crop={THUMB_W}:{THUMB_H},format=gray,format=rgb24", "%05d.ppm"], tmp)
        return [f.read_bytes() for f in sorted(Path(tmp).glob("*.ppm"))]


def waveform(runner, beat, width, height):
    """Onde de la prod (octets PNG)."""
    with tempfile.TemporaryDirectory(prefix="montage_") as tmp:
        runner.run([tool("ffmpeg"), "-v", "error", "-i", str(Path(beat).resolve()), "-filter_complex",
                    f"[0:a:0]aformat=channel_layouts=mono,showwavespic=s={width}x{height}:colors=0x9A9A93:scale=sqrt",
                    "-frames:v", "1", "wave.png"], tmp)
        return (Path(tmp) / "wave.png").read_bytes()


class Player:
    """Joue le plan de la timeline : ffmpeg fournit les images en direct, Windows joue la prod."""

    def __init__(self, clip, beat, cuts, fps, style, first, width, height):
        self.clip, self.beat, self.cuts, self.fps, self.style = clip, beat, cuts, fps, STYLES[style]
        self.first, self.width, self.height = first, width, height
        self.length = float(sum(frames for _, frames in cuts) / fps)
        self.start = float(first / fps)
        self.frames = queue.Queue(maxsize=50)  # environ 2 s d'avance
        self.runner, self.proc, self.t0, self.wav = Runner(), None, None, None
        self.done, self.error, self.muted, self.stopped = False, None, False, threading.Event()
        threading.Thread(target=self.work).start()

    def work(self):
        with tempfile.TemporaryDirectory(prefix="montage_", ignore_cleanup_errors=True) as tmp:
            try:
                wav = Path(tmp) / "beat.wav"
                self.runner.run([tool("ffmpeg"), "-v", "error", "-ss", f"{self.start:.3f}", "-i", str(Path(self.beat).resolve()),
                                 "-map", "0:a:0", "-map_metadata", "-1", "-ar", "44100", "-ac", "2", str(wav)])
                self.wav = str(wav)
                begin = 0
                for start, frames in self.cuts:
                    skip = max(0, self.first - begin)
                    if skip < frames:
                        self.play_cut(start + float(skip / self.fps), begin + skip, frames - skip)
                    begin += frames
            except Cancelled:
                pass
            except Exception as e:
                self.error = str(e)
            self.done = True
            self.stopped.wait()  # le fichier son doit exister jusqu'à l'arrêt

    def play_cut(self, start, begin, frames):
        if self.stopped.is_set() or self.now() > float((begin + frames) / self.fps):
            return  # arrêté, ou trop en retard : on saute au morceau suivant
        step = 2 if self.fps > 31 else 1
        # Horloge remise à zéro en sortie : sinon ffmpeg comble l'écart en répétant la première image.
        chain = moving(self.style, self.fps, float(begin / self.fps), self.length, self.width, self.height)
        self.proc = subprocess.Popen(
            [tool("ffmpeg"), "-v", "error", "-ss", f"{start:.3f}", "-i", str(Path(self.clip).resolve()), "-map", "0:v:0", "-vf",
             f"{chain},framestep={step},setpts=PTS-STARTPTS", "-frames:v", str(ceil(frames / step)), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        size, header = self.width * self.height * 3, b"P6 %d %d 255\n" % (self.width, self.height)
        with self.proc:
            for k in range(ceil(frames / step)):
                data = self.proc.stdout.read(size)
                if len(data) < size or self.stopped.is_set():
                    break
                when = float((begin + k * step) / self.fps)
                if when < self.now() - 0.1:
                    continue
                while not self.stopped.is_set():
                    try:
                        self.frames.put((when, header + data), timeout=0.1)
                        break
                    except queue.Full:
                        pass
            self.proc.kill()

    def ready(self):
        return self.wav and (self.frames.qsize() >= 15 or self.done)

    def begin(self):
        try:
            winsound.PlaySound(self.wav, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except RuntimeError:
            self.muted = True
        self.t0 = time.monotonic()

    def now(self):
        """Instant de la vidéo en cours de lecture."""
        return self.start + (time.monotonic() - self.t0 if self.t0 else 0)

    def frame(self):
        """Image à montrer maintenant, ou None s'il n'y en a pas de nouvelle."""
        image, now = None, self.now()
        while self.frames.queue and self.frames.queue[0][0] <= now:
            image = self.frames.get_nowait()[1]
        return image

    def stop(self):
        if self.t0 and not self.muted:
            winsound.PlaySound(None, winsound.SND_PURGE)
        self.stopped.set()
        self.runner.cancel()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


BG, PANEL, LINE, TEXT, MUTED, RED = "#0B0B0A", "#171716", "#33332F", "#F0F0EE", "#9A9A93", "#FF2B2B"
PREVIEW_W, PREVIEW_H = 720, 405
PX = 18  # pixels par seconde sur la timeline
RULER, WAVE = 16, 28


def theme(root):
    root.configure(bg=BG)
    root.option_add("*TCombobox*Listbox.background", PANEL)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", TEXT)
    root.option_add("*TCombobox*Listbox.selectForeground", BG)
    root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=TEXT, font=("Segoe UI", 10), bordercolor=LINE, lightcolor=LINE,
                 darkcolor=LINE, troughcolor=PANEL, focuscolor=TEXT)
    st.configure("Brand.TLabel", font=("Arial Black", 20))
    st.configure("Field.TLabel", foreground=MUTED, font=("Segoe UI Semibold", 9))
    st.configure("Status.TLabel", foreground=MUTED)
    st.configure("Error.TLabel", foreground="#FF7070")
    for name in ("File.TButton", "Small.TButton", "Seg.Toolbutton"):
        st.configure(name, background=PANEL, foreground=TEXT, padding=(12, 9), borderwidth=1, relief="solid")
        st.map(name, background=[("selected", TEXT), ("active", LINE)], foreground=[("selected", BG)],
               bordercolor=[("focus", TEXT)], lightcolor=[], darkcolor=[])
    st.configure("File.TButton", anchor="w")
    st.configure("Seg.Toolbutton", anchor="center")
    st.configure("Play.TButton", background=TEXT, foreground=BG, font=("Segoe UI Semibold", 10), padding=(12, 9))
    st.map("Play.TButton", background=[("disabled", LINE), ("active", "#FFFFFF")], bordercolor=[("focus", RED)])
    st.configure("Go.TButton", background=RED, foreground=BG, font=("Arial Black", 13), padding=12, borderwidth=0)
    st.map("Go.TButton", background=[("active", "#FF5555")], bordercolor=[("focus", TEXT)])
    for name in ("TEntry", "TCombobox", "TSpinbox"):
        st.configure(name, fieldbackground=PANEL, foreground=TEXT, insertcolor=TEXT, padding=9, arrowcolor=TEXT,
                     background=PANEL, selectbackground=TEXT, selectforeground=BG)
        st.map(name, bordercolor=[("focus", TEXT)], lightcolor=[("focus", TEXT)], background=[("active", LINE)],
               fieldbackground=[("readonly", PANEL)], selectbackground=[("readonly", PANEL)],
               selectforeground=[("readonly", TEXT)])
    st.configure("Horizontal.TScrollbar", background=LINE, troughcolor=PANEL, bordercolor=BG, arrowcolor=TEXT, gripcount=0)
    st.map("Horizontal.TScrollbar", background=[("disabled", PANEL), ("active", MUTED)])
    st.configure("Horizontal.TProgressbar", background=RED, bordercolor=PANEL, lightcolor=RED, darkcolor=RED, thickness=6)


class Timeline(ttk.Frame):
    """Morceaux du clip au-dessus de l'onde de la prod.
    `on_seek(instant du clip, instant de la vidéo)` est appelé à chaque sélection, `on_touch()` avant toute action."""

    def __init__(self, parent, on_seek, on_play, on_touch):
        super().__init__(parent)
        self.on_seek, self.on_touch = on_seek, on_touch
        self.columnconfigure(0, weight=1)
        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(bar, text="TIMELINE", style="Field.TLabel").grid(row=0, column=0, padx=(0, 10))
        self.play = ttk.Button(bar, text="LECTURE", style="Play.TButton", command=on_play, width=9)
        self.play.grid(row=0, column=1, padx=(0, 8))
        self.buttons = [self.play]
        for i, (text, action) in enumerate((("Autre extrait", self.other), ("Couper ici", self.split),
                                            ("Supprimer", self.remove), ("Tout remélanger", self.shuffle),
                                            ("Défaire", self.undo)), 2):
            button = ttk.Button(bar, text=text, style="Small.TButton", command=action)
            button.grid(row=0, column=i, padx=(0, 8))
            self.buttons.append(button)
        self.info = ttk.Label(bar, style="Status.TLabel")
        self.info.grid(row=0, column=9, padx=(6, 0))
        self.canvas = c = tk.Canvas(self, height=RULER + THUMB_H + WAVE + 4, bg=PANEL, highlightthickness=1,
                                    highlightbackground=LINE, highlightcolor=TEXT, takefocus=True)
        c.grid(row=1, column=0, sticky="ew")
        scroll = ttk.Scrollbar(self, orient="horizontal", command=c.xview)
        scroll.grid(row=2, column=0, sticky="ew")
        c.configure(xscrollcommand=scroll.set)
        c.bind("<ButtonPress-1>", self.press)
        c.bind("<B1-Motion>", self.motion)
        c.bind("<ButtonRelease-1>", self.release)
        c.bind("<Motion>", lambda e: c.configure(cursor="sb_h_double_arrow" if self.edge(c.canvasx(e.x)) is not None else ""))
        c.bind("<MouseWheel>", lambda e: c.xview_scroll(-1 if e.delta > 0 else 1, "units"))
        for key, action in (("<Delete>", self.remove), ("r", self.other), ("R", self.other), ("c", self.split),
                            ("C", self.split), ("<Control-z>", self.undo), ("<Control-Z>", self.undo),
                            ("<space>", on_play), ("<Left>", lambda: self.step(-1)), ("<Right>", lambda: self.step(1))):
            c.bind(key, lambda _, a=action: a())
        self.clear("Choisis un clip et une prod : les morceaux apparaîtront ici.")

    def clear(self, message):
        self.cuts, self.history, self.thumbs, self.wave = [], [], [], None
        self.selected, self.head, self.mode = None, 0, None
        self.message = message
        self.draw()

    def load(self, zone, fps, total):
        self.zone, self.fps, self.total = zone, fps, total
        if self.cuts:
            self.history.append(self.cuts)  # « Défaire » rend les retouches
        self.cuts, self.selected, self.mode = plan_cuts(zone, total, fps), None, None
        self.draw()

    # --- positions
    def begin(self, i):
        """Première image du morceau i dans la vidéo."""
        return sum(frames for _, frames in self.cuts[:i])

    def x(self, frame):
        return float(frame / self.fps) * PX

    def at(self, x):
        """(morceau, image dans ce morceau) sous l'abscisse x."""
        frame = max(0, min(int(x / PX * self.fps), self.total - 1))
        for i, (_, frames) in enumerate(self.cuts):
            if frame < frames:
                return i, frame
            frame -= frames

    def edge(self, x):
        """Numéro de la coupe située sous le curseur, sinon None."""
        frame = 0
        for i, (_, frames) in enumerate(self.cuts[:-1]):
            frame += frames
            if abs(self.x(frame) - x) <= 4:
                return i
        return None

    # --- dessin
    def draw(self):
        c = self.canvas
        c.delete("all")
        for button in self.buttons:
            button.state(["!disabled" if self.cuts else "disabled"])
        if not self.cuts:
            c.configure(scrollregion=(0, 0, 1, 1))
            c.create_text(14, (RULER + THUMB_H + WAVE) // 2, text=self.message, anchor="w", fill=MUTED, font=("Segoe UI", 10))
            self.info["text"] = ""
            return
        end, top, low = self.x(self.total), RULER, RULER + THUMB_H
        c.configure(scrollregion=(0, 0, end + 2, low + WAVE + 4))
        frame = 0
        for i, (start, frames) in enumerate(self.cuts):
            x0, x1 = self.x(frame), self.x(frame + frames)
            c.create_rectangle(x0, top, x1, low, fill=LINE, outline="")
            # Les vignettes qui dépassent sont recouvertes par le morceau suivant.
            for n in range(ceil((x1 - x0) / THUMB_W) if self.thumbs else 0):
                second = min(int(start + (n + 0.5) * THUMB_W / PX), len(self.thumbs) - 1)
                c.create_image(x0 + n * THUMB_W, top, image=self.thumbs[second], anchor="nw")
            c.create_line(x0, top, x0, low, fill=BG, width=2)
            frame += frames
        c.create_rectangle(end, 0, end + THUMB_W + 2, low + WAVE + 4, fill=PANEL, outline="")
        for second in range(0, int(end / PX) + 1, 5):
            c.create_text(second * PX + 3, 8, text=f"{second // 60}:{second % 60:02}", anchor="w", fill=MUTED, font=("Segoe UI", 8))
            c.create_line(second * PX, 2, second * PX, RULER, fill=LINE)
        if self.wave:
            c.create_image(0, low + 2, image=self.wave, anchor="nw")
        if self.selected is not None:
            frames = self.cuts[self.selected][1]
            x0 = self.x(self.begin(self.selected))
            c.create_rectangle(x0 + 1, top + 1, x0 + self.x(frames) - 1, low - 1, outline=RED, width=2)
            head = self.x(self.begin(self.selected) + self.head)
            c.create_line(head, 0, head, low + WAVE + 4, fill=TEXT)
            self.info["text"] = f"Morceau {self.selected + 1} / {len(self.cuts)}   ·   {float(frames / self.fps):.1f} s".replace(".", ",")
        else:
            self.info["text"] = "Clique sur un morceau, glisse-le pour le déplacer, tire une coupe pour l'ajuster."

    # --- modifications
    def playhead(self, seconds):
        """Avance le trait de lecture et fait suivre la vue."""
        c, x = self.canvas, seconds * PX
        c.delete("play")
        c.create_line(x, 0, x, RULER + THUMB_H + WAVE + 4, fill=RED, width=2, tags="play")
        if not c.canvasx(0) <= x <= c.canvasx(c.winfo_width()) - 40:
            c.xview_moveto(max(0, x - 100) / (self.x(self.total) + 2))
        self.info["text"] = " / ".join(f"{int(t // 60)}:{int(t % 60):02}" for t in (seconds, self.total / self.fps))

    def commit(self, cuts):
        if cuts != self.cuts:
            self.history.append(self.cuts)
            self.cuts = cuts
        self.select(self.selected, self.head)

    def select(self, i, head=0):
        self.selected = i
        if i is not None:
            self.selected = min(i, len(self.cuts) - 1)
            start, frames = self.cuts[self.selected]
            self.head = max(0, min(head, frames - 2))
            self.on_seek(start + float(self.head / self.fps), float((self.begin(self.selected) + self.head) / self.fps))
        self.draw()

    def other(self):
        self.on_touch()
        if self.selected is not None:
            self.commit(other_cut(self.cuts, self.selected, self.zone, self.fps))

    def remove(self):
        self.on_touch()
        if self.selected is not None:
            self.commit(remove_cut(self.cuts, self.selected, self.zone, self.fps))

    def split(self):
        self.on_touch()
        if self.selected is None:
            return
        cuts = split_cut(self.cuts, self.selected, self.head, self.fps)
        if cuts is self.cuts:
            self.info["text"] = "Place le trait plus au milieu du morceau pour le couper."
            return
        self.commit(cuts)

    def shuffle(self):
        self.on_touch()
        if self.cuts:
            self.commit(plan_cuts(self.zone, self.total, self.fps))

    def undo(self):
        self.on_touch()
        if self.history:
            self.cuts = self.history.pop()
            self.select(self.selected, self.head)

    def step(self, by):
        self.on_touch()
        if self.cuts:
            self.select(max(0, min((-1 if self.selected is None else self.selected) + by, len(self.cuts) - 1)))
            self.canvas.xview_moveto(max(0, self.x(self.begin(self.selected)) - 300) / (self.x(self.total) + 2))

    # --- souris
    def press(self, event):
        self.canvas.focus_set()
        if not self.cuts:
            return
        self.on_touch()
        self.from_x, self.before = self.canvas.canvasx(event.x), self.cuts
        cut = self.edge(self.from_x)
        if cut is not None:
            self.mode, self.edge_at = "trim", cut
            return
        self.mode = "click"
        self.select(*self.at(self.from_x))

    def motion(self, event):
        x = self.canvas.canvasx(event.x)
        if self.mode == "trim":
            self.cuts = trim_cut(self.before, self.edge_at, round((x - self.from_x) / PX * self.fps), self.zone, self.fps)
            self.draw()
        elif self.mode in ("click", "move") and (self.mode == "move" or abs(x - self.from_x) > 6):
            self.mode = "move"
            i, frame = self.at(x)
            self.target = i + (frame > self.cuts[i][1] / 2)
            self.draw()
            mark = self.x(self.begin(self.target))
            self.canvas.create_line(mark, 0, mark, RULER + THUMB_H, fill=RED, width=4)

    def release(self, _):
        mode, self.mode = self.mode, None
        if mode == "trim":
            cuts, self.cuts = self.cuts, self.before
            self.commit(cuts)
        elif mode == "move":
            cuts = move_cut(self.cuts, self.selected, self.target)
            self.selected = self.target - (self.target > self.selected)
            self.commit(cuts)


class App:
    FILES = [
        ("clip", "CLIP VIDÉO", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"),
        ("beat", "PROD", "*.mp3 *.wav *.flac *.m4a"),
        ("logo", "LOGO", "*.png *.jpg *.jpeg *.webp"),
    ]

    def __init__(self, root):
        self.root, self.runner, self.events = root, None, queue.Queue()
        self.preview_runner, self.preview_job = None, None
        self.time_runner, self.clip_time, self.sprites_ready = None, None, False
        self.player, self.video_time = None, None
        root.title("nooolhan Montage")
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        theme(root)
        self.vars = {k: tk.StringVar() for k in ("clip", "beat", "logo", "title", "font", "style")}
        self.vars["font"].set(next(iter(FONTS)))
        self.vars["style"].set(next(iter(STYLES)))
        if DEFAULT_LOGO.is_file():
            self.vars["logo"].set(DEFAULT_LOGO)
        self.show = {k: tk.BooleanVar(value=True) for k in ("logo", "title", "warning")}
        self.images, self.selected = {}, None

        box = ttk.Frame(root, padding=28)
        box.grid()
        ttk.Label(box, text="NOOOLHAN MONTAGE", style="Brand.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 16))

        left = ttk.Frame(box)
        left.grid(row=1, column=0, sticky="n", padx=(0, 28))
        self.canvas = tk.Canvas(left, width=PREVIEW_W, height=PREVIEW_H, bg="black", highlightthickness=1,
                                highlightbackground=LINE)
        self.canvas.grid(row=0, column=0)
        self.build_canvas()
        self.preview_note = ttk.Label(left, style="Status.TLabel", wraplength=PREVIEW_W)
        self.preview_note.grid(row=1, column=0, sticky="w", pady=(8, 10))
        tools = ttk.Frame(left)
        tools.grid(row=2, column=0, sticky="ew")
        ttk.Label(tools, text="AFFICHER", style="Field.TLabel").grid(row=0, column=0, padx=(0, 10))
        for i, (key, label) in enumerate((("logo", "Logo"), ("title", "Titre"), ("warning", "WARNING (6 s au début)")), 1):
            ttk.Checkbutton(tools, text=label, variable=self.show[key], style="Seg.Toolbutton", command=self.draw_layers
                            ).grid(row=0, column=i, padx=(0, 8))
        tools.columnconfigure(4, weight=1)
        ttk.Button(tools, text="Centrer le logo", style="Small.TButton", command=self.center_logo
                   ).grid(row=0, column=5, sticky="e", padx=(8, 0))
        ttk.Button(tools, text="Remettre en place", style="Small.TButton", command=self.reset_places
                   ).grid(row=0, column=4, sticky="e")

        form = ttk.Frame(box)
        form.grid(row=1, column=1, sticky="n")
        form.columnconfigure(0, weight=1, minsize=400)
        row = 0

        def field(label):
            nonlocal row
            ttk.Label(form, text=label, style="Field.TLabel").grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 3))
            row += 2
            return row - 1

        for key, label, types in self.FILES:
            button = ttk.Button(form, style="File.TButton", command=lambda k=key, l=label, t=types: self.pick(k, l, t))
            button.grid(row=field(label), column=0, columnspan=2, sticky="ew", pady=(0, 10))
            self.vars[key].trace_add("write", lambda *_, k=key, b=button: self.show_file(k, b))
            self.show_file(key, button)
        ttk.Entry(form, textvariable=self.vars["title"], font=("Segoe UI", 11)
                  ).grid(row=field("NOM DE LA PROD"), column=0, columnspan=2, sticky="ew", pady=(0, 10))
        at = field("POLICE DU TITRE (flèches ↑ ↓ pour les essayer)")
        ttk.Combobox(form, textvariable=self.vars["font"], values=list(FONTS), state="readonly", height=len(FONTS)
                     ).grid(row=at, column=0, sticky="ew", pady=(0, 10))
        ttk.Button(form, text="Fichier…", style="Small.TButton",
                   command=lambda: self.pick("font", "Police", "*.ttf *.otf")).grid(row=at, column=1, padx=(8, 0), pady=(0, 10))
        segments = ttk.Frame(form)
        segments.grid(row=field("STYLE"), column=0, columnspan=2, sticky="ew", pady=(0, 4))
        for i, name in enumerate(STYLES):
            segments.columnconfigure(i, weight=1)
            ttk.Radiobutton(segments, text=name, value=name, variable=self.vars["style"], style="Seg.Toolbutton"
                            ).grid(row=0, column=i, sticky="ew", padx=(8 * (i > 0), 0))

        skips = ttk.Frame(form)
        skips.grid(row=field("À ÉVITER DANS LE CLIP (secondes)"), column=0, columnspan=2, sticky="ew")
        self.skip = {"intro": tk.StringVar(value=INTRO), "outro": tk.StringVar(value=OUTRO)}
        for i, (key, label) in enumerate((("intro", "Intro"), ("outro", "Outro"))):
            ttk.Label(skips, text=label, style="Status.TLabel").grid(row=0, column=2 * i, padx=(24 * i, 8))
            ttk.Spinbox(skips, textvariable=self.skip[key], from_=0, to=120, increment=5, width=5, font=("Segoe UI", 10)
                        ).grid(row=0, column=2 * i + 1)
            self.skip[key].trace_add("write", lambda *_: self.schedule_skip())
        self.plan, self.skip_job = None, None

        self.timeline = Timeline(box, self.seek, self.toggle_play, self.stop)
        self.timeline.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        bottom = ttk.Frame(box)
        bottom.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(14, 0))
        bottom.columnconfigure(0, weight=1)
        self.status = ttk.Label(bottom, text="Choisis ton clip, ta prod et un nom.", style="Status.TLabel")
        self.status.grid(row=0, column=0, sticky="w")
        self.bar = ttk.Progressbar(bottom, maximum=100)
        self.bar.grid(row=1, column=0, sticky="ew", padx=(0, 28))
        self.button = ttk.Button(bottom, text="CRÉER LA VIDÉO", style="Go.TButton", command=self.start, width=22)
        self.button.grid(row=0, column=1, rowspan=2)

        self.vars["style"].trace_add("write", lambda *_: self.apply_style())
        self.apply_style()
        for key in ("clip", "logo", "title", "font", "style"):
            self.vars[key].trace_add("write", lambda *_: self.schedule_preview())
        for key in ("clip", "beat"):
            self.vars[key].trace_add("write", lambda *_: self.load_timeline())
        self.schedule_preview()
        self.poll()

    def build_canvas(self):
        c = self.canvas
        c.configure(takefocus=True)
        self.items = {"background": c.create_image(PREVIEW_W // 2 + 1, PREVIEW_H // 2 + 1)}
        self.guide = c.create_line(PREVIEW_W // 2 + 1, 0, PREVIEW_W // 2 + 1, PREVIEW_H + 2, fill=RED, dash=(4, 4), state="hidden")
        self.items["warning"] = c.create_image(PREVIEW_W // 2 + 1, PREVIEW_H // 2 + 1, state="hidden")
        for key in ("title", "logo"):
            item = self.items[key] = c.create_image(0, 0, state="hidden")
            c.tag_bind(item, "<Enter>", lambda _: c.configure(cursor="fleur"))
            c.tag_bind(item, "<Leave>", lambda _: c.configure(cursor=""))
            c.tag_bind(item, "<ButtonPress-1>", lambda e, k=key: self.grab(k, e))
            c.tag_bind(item, "<B1-Motion>", self.drag)
            c.tag_bind(item, "<ButtonRelease-1>", self.hide_guides)
        self.guide_y = c.create_line(0, PREVIEW_H // 2 + 1, PREVIEW_W + 2, PREVIEW_H // 2 + 1, fill=RED, dash=(4, 4), state="hidden")
        self.frame = c.create_rectangle(0, 0, 0, 0, outline=RED, dash=(4, 4), state="hidden")
        # Clic à côté : désélectionne. Flèches : déplacement fin de l'élément choisi.
        for key in ("background", "warning"):
            c.tag_bind(self.items[key], "<ButtonPress-1>", lambda _: self.select(None))
        for name, dx, dy in (("Left", -1, 0), ("Right", 1, 0), ("Up", 0, -1), ("Down", 0, 1)):
            c.bind(f"<{name}>", lambda _, x=dx, y=dy: self.nudge(x, y))

    def apply_style(self):
        self.stop()
        self.show["warning"].set(STYLES[self.vars["style"].get()]["warning"])
        self.reset_places()

    def reset_places(self):
        places = default_layout(self.vars["style"].get())
        self.places = {k: places[k] for k in ("logo", "title")}
        self.select(None)

    def place(self, key):
        """Centre actuel de l'élément, en calculant la place automatique du logo d'après sa hauteur."""
        if self.places[key] != "auto":
            return self.places[key]
        height = self.images[key].height() / PREVIEW_H if key in self.images else 0
        return 0.5, STYLES[self.vars["style"].get()]["logo_bottom"] - height / 2

    def center_logo(self):
        """Logo pile au milieu de l'image, réaffiché s'il était masqué."""
        self.show["logo"].set(True)
        self.places["logo"] = 0.5, 0.5
        self.select("logo")

    def select(self, key):
        self.selected = key
        self.draw_layers()

    def grab(self, key, event):
        self.canvas.focus_set()
        x, y = self.place(key)
        self.offset = x * PREVIEW_W - event.x, y * PREVIEW_H - event.y
        self.select(key)

    def hide_guides(self, _):
        for guide in (self.guide, self.guide_y):
            self.canvas.itemconfigure(guide, state="hidden")

    def drag(self, event):
        if not self.selected:
            return  # l'élément a disparu pendant le geste (WARNING, élément masqué)
        x, y = event.x + self.offset[0], event.y + self.offset[1]
        in_x, in_y = abs(x - PREVIEW_W / 2) < 8, abs(y - PREVIEW_H / 2) < 8  # aimant sur le centre
        self.canvas.itemconfigure(self.guide, state="normal" if in_x else "hidden")
        self.canvas.itemconfigure(self.guide_y, state="normal" if in_y else "hidden")
        self.move(PREVIEW_W / 2 if in_x else x, PREVIEW_H / 2 if in_y else y)

    def nudge(self, dx, dy):
        if self.selected:
            x, y = self.place(self.selected)
            self.move(x * PREVIEW_W + dx, y * PREVIEW_H + dy)

    def move(self, x, y):
        self.places[self.selected] = min(max(x / PREVIEW_W, 0), 1), min(max(y / PREVIEW_H, 0), 1)
        self.draw_layers()

    def warning_step(self):
        """Palier du fondu du WARNING à l'instant montré, ou None s'il n'est pas à l'écran."""
        t = self.video_time
        if not self.show["warning"].get() or t is None or t >= WARNING_LEN:
            return None
        return max(0, int((t - WARNING_LEN + WARNING_FADE) / WARNING_FADE * FADE_STEPS))

    def draw_layers(self):
        c = self.canvas
        step = self.warning_step()
        warned = step is not None
        c.itemconfigure(self.items["warning"], state="normal" if warned else "hidden",
                        image=self.images.get(f"warning{step}", ""))
        for key in self.places:
            x, y = self.place(key)
            visible = self.show[key].get() and key in self.images and not warned
            c.coords(self.items[key], x * PREVIEW_W + 1, y * PREVIEW_H + 1)
            c.itemconfigure(self.items[key], state="normal" if visible else "hidden")
            if not visible and self.selected == key:
                self.selected = None
        c.itemconfigure(self.frame, state="normal" if self.selected else "hidden")
        if self.selected:
            c.coords(self.frame, *c.bbox(self.items[self.selected]))

    def show_file(self, key, button):
        name = Path(self.vars[key].get()).name
        if len(name) > 48:
            name = f"{name[:30]}…{name[-17:]}"
        button["text"] = f"✓  {name}" if name else "+  Choisir un fichier"

    def pick(self, key, label, types):
        folder = FOLDERS.get(key)
        start = {"initialdir": folder} if folder and folder.is_dir() else {}
        path = filedialog.askopenfilename(title=label, **start, filetypes=[(label, types), ("Tous les fichiers", "*.*")])
        if path:
            self.vars[key].set(path)

    def values(self):
        v = {k: var.get().strip().strip('"') for k, var in self.vars.items()}
        v["title"] = " ".join(v["title"].split())
        v["font"] = str(FONTS.get(v["font"], v["font"]))
        v["layout"] = {k: self.places[k] if self.show[k].get() else None for k in self.places}
        v["layout"]["warning"] = self.show["warning"].get()
        return v

    def say(self, text, error=False):
        self.status.configure(text=text, style="Error.TLabel" if error else "Status.TLabel")

    def toggle_play(self):
        if self.player:
            return self.stop()
        t, v = self.timeline, self.values()
        if not t.cuts:
            return
        first = 0 if t.selected is None else t.begin(t.selected) + t.head
        self.player = Player(v["clip"], v["beat"], list(t.cuts), t.fps, v["style"], first, PREVIEW_W, PREVIEW_H + 1)
        t.play["text"] = "STOP"
        self.preview_note["text"] = "Chargement de la lecture…"
        self.tick()

    def tick(self):
        p = self.player
        if not p:
            return
        if p.error:
            self.stop()
            self.preview_note["text"] = f"Lecture impossible : {p.error[-200:]}"
            return
        if not p.t0:
            if p.ready():
                p.begin()
                self.preview_note["text"] = "Lecture sans son : aucune sortie audio trouvée." if p.muted else \
                    "Lecture en cours. Tu peux déplacer le logo et le titre pendant que ça joue."
        elif p.now() >= p.length:
            self.stop(at_end=True)
            return
        else:
            image = p.frame()
            if image:
                self.images["background"] = tk.PhotoImage(data=image)
                self.canvas.itemconfigure(self.items["background"], image=self.images["background"])
            before, self.video_time = self.warning_step(), p.now()
            if before != self.warning_step():
                self.draw_layers()
            self.timeline.playhead(self.video_time)
        self.root.after(12, self.tick)

    def stop(self, at_end=False):
        """Arrête la lecture et pose le trait de la timeline là où elle en était."""
        if not self.player:
            return
        p, self.player = self.player, None
        p.stop()
        self.timeline.play["text"] = "LECTURE"
        if self.timeline.cuts:
            self.timeline.select(*self.timeline.at(0 if at_end else p.now() * PX))
            if at_end:
                self.timeline.canvas.xview_moveto(0)

    def load_timeline(self):
        self.stop()
        if self.time_runner:
            self.time_runner.cancel()
        self.clip_time = self.video_time = self.plan = None
        v = self.values()
        if not Path(v["clip"]).is_file() or not Path(v["beat"]).is_file():
            return self.timeline.clear("Choisis un clip et une prod : les morceaux apparaîtront ici.")
        self.timeline.clear("Analyse du clip et de la prod…")
        self.time_runner = Runner()
        threading.Thread(target=self.work_timeline, args=(v["clip"], v["beat"], self.time_runner)).start()

    def work_timeline(self, clip, beat, runner):
        try:
            clip_len, fps = probe(runner, clip, "v")
            beat_len, _ = probe(runner, beat, "a")
            total = ceil(beat_len * fps)
            self.events.put(("plan", (runner, clip_len, fps, total)))
            self.events.put(("wave", (runner, waveform(runner, beat, max(1, round(float(total / fps) * PX)), WAVE))))
            self.events.put(("thumbs", (runner, thumbnails(runner, clip))))
        except Cancelled:
            pass
        except Exception as e:
            self.events.put(("plan_error", (runner, str(e))))

    def schedule_skip(self):
        if self.skip_job:
            self.root.after_cancel(self.skip_job)
        self.skip_job = self.root.after(400, self.apply_skip)

    def apply_skip(self):
        """Refait le mélange dans la zone du clip sans intro ni outro."""
        self.skip_job = None
        if not self.plan:
            return
        self.stop()
        clip_len, fps, total = self.plan
        self.clip_time = self.video_time = None
        self.schedule_preview(sprites=False)
        wanted = [int(v.get()[:4]) if v.get().isdecimal() else 0 for v in self.skip.values()]
        try:
            zone = usable(clip_len, *wanted)
        except ValueError as e:
            return self.timeline.clear(str(e))
        self.timeline.load(zone, fps, total)
        got = round(zone[0]), round(clip_len - zone[1])
        if not self.runner:
            self.say(f"Timeline prête : {len(self.timeline.cuts)} morceaux." if got == tuple(wanted) else
                     f"Clip trop court pour tout éviter : {got[0]} s d'intro et {got[1]} s d'outro enlevées.")

    def handle_timeline(self, kind, runner, *value):
        if runner is not self.time_runner:
            return  # le clip ou la prod a changé entre-temps
        t = self.timeline
        if kind == "plan":
            self.plan = value
            self.apply_skip()
        elif kind == "wave":
            t.wave = tk.PhotoImage(data=value[0])
        elif kind == "thumbs":
            t.thumbs = [tk.PhotoImage(data=ppm) for ppm in value[0]]
        elif not t.cuts:
            t.clear(f"Analyse impossible : {value[0][-150:]}")
        t.draw()

    def seek(self, clip_time, video_time):
        """Montre dans l'aperçu l'image choisie sur la timeline."""
        self.clip_time, self.video_time = clip_time, video_time
        self.draw_layers()
        self.schedule_preview(delay=120, sprites=False)

    def schedule_preview(self, delay=350, sprites=True):
        if sprites:
            self.sprites_ready = False
        # Attend une courte pause dans la saisie avant de relancer ffmpeg.
        if self.preview_job:
            self.root.after_cancel(self.preview_job)
        self.preview_job = self.root.after(delay, self.start_preview)

    def start_preview(self):
        self.preview_job = None
        if self.preview_runner:
            self.preview_runner.cancel()
        v = self.values()
        self.preview_note["text"] = "Mise à jour de l'aperçu…"
        self.preview_runner = Runner()
        threading.Thread(target=self.work_preview, args=(v, self.preview_runner, self.clip_time, self.sprites_ready)).start()

    def work_preview(self, v, runner, at, only_background):
        try:
            clip = v["clip"] if Path(v["clip"]).is_file() else None
            logo = v["logo"] if Path(v["logo"]).is_file() else None
            title = (v["title"] or "NOM DE LA PROD") if Path(v["font"]).is_file() else None
            if only_background:
                logo = title = None
            layers = preview(clip, logo, title, v["font"], v["style"], PREVIEW_W, runner, at)
            self.events.put(("preview", (runner, layers, clip, only_background)))
        except Cancelled:
            pass
        except Exception as e:
            self.events.put(("preview_error", (runner, str(e))))

    def start(self):
        if self.runner:
            self.runner.cancel()
            return
        self.stop()
        v = self.values()
        layout = v["layout"]
        for key, label, _ in self.FILES:
            if (key != "logo" or layout["logo"]) and not Path(v[key]).is_file():
                return self.say(f"Il manque : {label.lower()}.", error=True)
        if layout["title"] and not v["title"]:
            return self.say("Il manque le nom de la prod (ou masque le titre).", error=True)
        if layout["title"] and len(v["title"]) > TITLE_MAX:
            return self.say(f"Nom de la prod trop long : {len(v['title'])} caractères, {TITLE_MAX} maximum.", error=True)
        if layout["title"] and not Path(v["font"]).is_file():
            return self.say("Police inconnue : choisis-la dans la liste ou prends un fichier .ttf / .otf.", error=True)
        if not self.timeline.cuts:
            return self.say(self.timeline.message, error=True)
        safe = "".join("_" if c in '<>:"/\\|?*' else c for c in v["title"] or Path(v["beat"]).stem)
        out = filedialog.asksaveasfilename(title="Enregistrer la vidéo", defaultextension=".mp4",
                                           initialfile=f"{safe}.mp4", filetypes=[("Vidéo MP4", "*.mp4")])
        if not out:
            return
        self.runner, self.started = Runner(), time.monotonic()
        self.button["text"] = "ANNULER"
        self.bar["value"] = 0
        self.say("Préparation…")
        threading.Thread(target=self.work, args=(v, out, self.runner, list(self.timeline.cuts))).start()

    def work(self, v, out, runner, cuts):
        # Tk n'est pas appelé depuis ce thread : tout passe par la file.
        try:
            out = render(v["clip"], v["logo"], v["title"], v["font"], v["style"], v["layout"], v["beat"], out,
                         lambda pct: self.events.put(("progress", pct)), runner, cuts)
            self.events.put(("done", out))
        except Cancelled:
            self.events.put(("cancelled", None))
        except Exception as e:
            self.events.put(("error", str(e)))

    def poll(self):
        self.root.after(100, self.poll)  # d'abord : une erreur plus bas ne doit pas figer l'appli
        while not self.events.empty():
            self.handle(*self.events.get())

    def handle(self, kind, value):
        if kind in ("plan", "wave", "thumbs", "plan_error"):
            return self.handle_timeline(kind, *value)
        if kind in ("preview", "preview_error"):
            if value[0] is not self.preview_runner:
                return  # un aperçu plus récent est en route
            if kind == "preview_error":
                self.preview_note["text"] = f"Aperçu impossible : {value[1][-200:]}"
                return
            layers = {key: tk.PhotoImage(data=png) for key, png in value[1].items()}
            if self.player and "background" in self.images:
                layers["background"] = self.images["background"]  # la lecture fournit déjà le fond
            self.images = (self.images if value[3] else {}) | layers
            if not value[3] and not self.preview_job:  # sinon logo ou titre ont changé entre-temps
                self.sprites_ready = True
            for key, item in self.items.items():  # "" si l'élément n'existe plus : Tk refuse une image détruite
                self.canvas.itemconfigure(item, image=self.images.get(key, ""))
            self.draw_layers()
            self.preview_note["text"] = ("" if value[2] else "Aperçu sans clip.  ") + (
                "Glisse le logo ou le titre pour les déplacer, flèches du clavier pour ajuster."
                if self.warning_step() is None else
                "WARNING à l'écran : clique après 6 s sur la timeline pour revoir le logo et le titre.")
            return
        if kind == "progress":
            self.bar["value"] = value
            left = (time.monotonic() - self.started) * (100 - value) / value
            self.say(f"Montage en cours…  {value:.0f} %   ·   encore {int(left // 60)} min {int(left % 60):02} s")
            return
        self.runner = None
        self.button["text"] = "CRÉER LA VIDÉO"
        if kind == "done":
            self.say(f"Terminé : {value}")
            subprocess.Popen(f'explorer /select,"{Path(value)}"')
            return
        self.bar["value"] = 0
        if kind == "cancelled":
            self.say("Montage annulé.")
        else:
            self.say("Le montage a échoué.", error=True)
            messagebox.showerror("Le montage a échoué", value)

    def close(self):
        if self.runner and not messagebox.askokcancel("Montage en cours", "Une vidéo est en cours de création. Quitter et l'annuler ?"):
            return
        if self.player:
            self.player.stop()
        for runner in (self.runner, self.preview_runner, self.time_runner):
            if runner:
                runner.cancel()
        self.root.destroy()


if __name__ == "__main__":
    ctypes.windll.shcore.SetProcessDpiAwareness(1)  # texte net sur les écrans agrandis
    root = tk.Tk()
    if getattr(sys, "frozen", False):
        root.iconbitmap(default=sys.executable)
    App(root)
    root.update()
    # Barre de titre sombre (attribut 20 de Windows).
    ctypes.windll.dwmapi.DwmSetWindowAttribute(
        ctypes.windll.user32.GetParent(root.winfo_id()), 20, ctypes.byref(ctypes.c_int(1)), 4)
    root.mainloop()
