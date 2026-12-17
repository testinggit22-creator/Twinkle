#!/usr/bin/env python3
"""
Terminal Photo & Video Player with Synced Looped Audio & Smooth Transitions
===========================================================================
Plays a photo slideshow, a video, or both in sequence inside any truecolor
terminal (including VS Code's integrated terminal) with looped background audio
and organic transitions (falling sand, petal breeze, radial ripple, rain,
and silky crossfade dissolve).

Zero third-party Python dependencies — uses only the Python standard library
plus `ffmpeg` / `ffprobe` for decoding and `afplay` / `ffplay` / `mpv` /
`aplay` / `winsound` for audio playback.
"""

import argparse
import base64
import glob
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import time

try:
    import select
except ImportError:
    select = None

try:
    import termios
    import tty
except ImportError:
    termios = None
    tty = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import winsound
except ImportError:
    winsound = None

RENDER_MODES = ["photo", "ascii", "floral", "pixel"]
TRANSITION_MODES = ["auto", "sand", "breeze", "ripple", "rain", "dissolve"]
CYCLE_TRANSITIONS = ["sand", "breeze", "ripple", "rain", "dissolve"]

ASCII_RAMP = " .'`^\",:;Il!i><~+_-?][}{1)(|/tfjrxnuvczXYUJCLQ0OZmwqpdbkhao*#MW&8%B@$"
FLORAL_GLYPHS = ["❀", "✿", "❁", "✽", "✾"]
SAND_GLYPHS = ["·", "•", "░", "▒", "∴", "∵"]
RAIN_GLYPHS = ["│", "┆", "┊", "·"]

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")

# Precomputed 0..256 byte-scaling translation tables for C-speed blending
_SCALE_TABLES = [bytes((b * w) >> 8 for b in range(256)) for w in range(257)]


def smoothstep(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


# ---------------------------------------------------------------------------
# Audio Player (cross-platform, with seamless looping)
# ---------------------------------------------------------------------------
class AudioPlayer:
    """Manages audio playback with automatic looping across macOS, Linux, and Windows."""

    def __init__(self, audio_path, volume=1.0, loop=True):
        self.audio_path = audio_path
        self.volume = volume
        self.loop = loop
        self.proc = None
        self.is_paused = False

    def start(self):
        self.stop()
        if not self.audio_path or not os.path.exists(self.audio_path):
            return

        cmd = None
        if shutil.which("afplay"):
            cmd = ["afplay", "-v", str(self.volume), self.audio_path]
        elif shutil.which("ffplay"):
            cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", self.audio_path]
        elif shutil.which("mpv"):
            cmd = ["mpv", "--no-video", "--really-quiet", self.audio_path]
        elif shutil.which("aplay") and self.audio_path.lower().endswith(".wav"):
            cmd = ["aplay", "-q", self.audio_path]
        elif shutil.which("paplay") and self.audio_path.lower().endswith(".wav"):
            cmd = ["paplay", self.audio_path]

        if cmd:
            try:
                self.proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                self.proc = None
        elif winsound and self.audio_path.lower().endswith(".wav"):
            try:
                flags = winsound.SND_ASYNC | winsound.SND_FILENAME
                if self.loop:
                    flags |= winsound.SND_LOOP
                winsound.PlaySound(self.audio_path, flags)
            except Exception:
                pass

        self.is_paused = False

    def ensure_looping(self):
        """Restarts audio seamlessly if the track finished and looping is enabled."""
        if not self.loop or self.is_paused:
            return
        if self.proc is not None and self.proc.poll() is not None:
            self.start()

    def pause(self):
        if self.proc and not self.is_paused:
            if hasattr(signal, "SIGSTOP"):
                try:
                    self.proc.send_signal(signal.SIGSTOP)
                    self.is_paused = True
                except Exception:
                    pass

    def resume(self):
        if self.proc and self.is_paused:
            if hasattr(signal, "SIGCONT"):
                try:
                    self.proc.send_signal(signal.SIGCONT)
                    self.is_paused = False
                except Exception:
                    pass

    def stop(self):
        if self.proc:
            try:
                if self.is_paused and hasattr(signal, "SIGCONT"):
                    self.proc.send_signal(signal.SIGCONT)
                self.proc.terminate()
                self.proc.wait(timeout=0.5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        elif winsound:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        self.is_paused = False


# ---------------------------------------------------------------------------
# Ambient Falling Petals Overlay
# ---------------------------------------------------------------------------
class FallingPetal:
    """Gentle falling petal particle rendered over the scene when enabled."""

    def __init__(self, width, height):
        self.glyph = random.choice(FLORAL_GLYPHS)
        self.x = random.uniform(0, max(1, width - 1))
        self.y = random.uniform(0, max(1, height - 1))
        self.vy = random.uniform(2.5, 5.5)
        self.vx = random.uniform(-1.2, 1.2)
        self.phase = random.uniform(0, math.tau)
        self.color = random.choice([
            (255, 182, 193),
            (255, 140, 175),
            (255, 220, 230),
            (255, 105, 160),
        ])

    def update(self, dt, t, width, height):
        self.y += self.vy * dt
        self.x += (self.vx + math.sin(t * 1.8 + self.phase) * 1.6) * dt
        if self.y >= height:
            self.y = 0.0
            self.x = random.uniform(0, max(1, width - 1))
        if self.x < 0:
            self.x += width
        elif self.x >= width:
            self.x -= width


# ---------------------------------------------------------------------------
# Media Discovery & FFmpeg Helpers
# ---------------------------------------------------------------------------
def require_ffmpeg():
    if not shutil.which("ffmpeg"):
        print(
            "Error: `ffmpeg` is required to decode photos/videos.\n"
            "Install it with:\n"
            "  macOS:   brew install ffmpeg\n"
            "  Ubuntu:  sudo apt install ffmpeg\n"
            "  Windows: winget install Gyan.FFmpeg",
            file=sys.stderr,
        )
        sys.exit(1)


def discover_media(media_dir, photos_arg, video_arg, audio_arg):
    """Finds photos, video, and audio from explicit args or the default media/ folder."""
    photos = []
    video = None
    audio = None

    if photos_arg:
        if os.path.isdir(photos_arg):
            for name in sorted(os.listdir(photos_arg)):
                if name.lower().endswith(IMAGE_EXTS):
                    photos.append(os.path.join(photos_arg, name))
        elif os.path.isfile(photos_arg):
            photos.append(photos_arg)
        else:
            photos.extend(sorted(glob.glob(photos_arg)))
    elif os.path.isdir(media_dir):
        for name in sorted(os.listdir(media_dir)):
            if name.lower().endswith(IMAGE_EXTS):
                photos.append(os.path.join(media_dir, name))

    if video_arg:
        if os.path.isfile(video_arg):
            video = video_arg
    elif os.path.isdir(media_dir):
        for name in sorted(os.listdir(media_dir)):
            if name.lower().endswith(VIDEO_EXTS):
                video = os.path.join(media_dir, name)
                break

    if audio_arg:
        if os.path.isfile(audio_arg):
            audio = audio_arg
    elif os.path.isdir(media_dir):
        for name in sorted(os.listdir(media_dir)):
            if name.lower().endswith(AUDIO_EXTS):
                audio = os.path.join(media_dir, name)
                break

    return photos, video, audio


def prepare_audio_file(audio_path, video_path, cache_dir):
    """Returns a playable audio file path (extracts from video if no audio file is given)."""
    if audio_path and os.path.exists(audio_path):
        if (
            not shutil.which("afplay")
            and not shutil.which("ffplay")
            and not shutil.which("mpv")
            and not audio_path.lower().endswith(".wav")
        ):
            os.makedirs(cache_dir, exist_ok=True)
            wav_path = os.path.join(cache_dir, "cached_audio.wav")
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-i", audio_path, wav_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                )
                return wav_path
            except Exception:
                return audio_path
        return audio_path

    if video_path and os.path.exists(video_path):
        os.makedirs(cache_dir, exist_ok=True)
        extracted = os.path.join(cache_dir, "video_audio.wav")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", video_path, "-vn", "-acodec", "pcm_s16le", extracted],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            if os.path.exists(extracted) and os.path.getsize(extracted) > 1024:
                return extracted
        except Exception:
            pass
    return None


def decode_image_rgb(path, width, pixel_height):
    """Decodes an image scaled+letterboxed to (width, pixel_height) as raw RGB24 bytes."""
    vf = (
        f"scale={width}:{pixel_height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{pixel_height}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    cmd = [
        "ffmpeg", "-v", "error",
        "-i", path,
        "-vf", vf,
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-",
    ]
    try:
        data = subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
        expected = width * pixel_height * 3
        if len(data) >= expected:
            return data[:expected]
    except Exception:
        pass
    return None


def decode_image_png(path, max_px_w=960, max_px_h=540):
    """Encodes an image as a resized PNG for native terminal pixel mode."""
    vf = f"scale='min({max_px_w},iw)':'min({max_px_h},ih)':force_original_aspect_ratio=decrease"
    cmd = [
        "ffmpeg", "-v", "error",
        "-i", path,
        "-vf", vf,
        "-f", "image2pipe",
        "-vcodec", "png",
        "-",
    ]
    try:
        return subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
    except Exception:
        return None


def open_video_stream(path, width, pixel_height, fps):
    """Opens an ffmpeg subprocess streaming raw RGB24 frames at target fps."""
    vf = (
        f"fps={fps},"
        f"scale={width}:{pixel_height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{pixel_height}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    cmd = [
        "ffmpeg", "-v", "error",
        "-i", path,
        "-vf", vf,
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-",
    ]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def blend_rgb_fast(buf_a, buf_b, alpha):
    """C-speed linear blend between two equal-sized RGB24 buffers using translation tables."""
    if alpha <= 0.0:
        return buf_a
    if alpha >= 1.0:
        return buf_b
    w_b = int(round(alpha * 256))
    w_a = 256 - w_b
    sa = buf_a.translate(_SCALE_TABLES[w_a])
    sb = buf_b.translate(_SCALE_TABLES[w_b])
    return bytes(map(int.__add__, sa, sb))


# ---------------------------------------------------------------------------
# Smooth Organic Transitions (Sand, Breeze, Ripple, Rain, Dissolve)
# ---------------------------------------------------------------------------
def build_transition_frame(buf_a, buf_b, progress, width, term_height, kind):
    """
    Produces (blended_rgb, overlay_particles) for smooth photo-to-photo transitions.
    `overlay_particles` is a dict mapping (x, y) -> (glyph, (r, g, b)).
    """
    t = smoothstep(progress)
    if kind == "dissolve" or buf_a is None or buf_b is None:
        return blend_rgb_fast(buf_a, buf_b, t), {}

    pixel_h = term_height * 2
    row_stride = width * 3
    out = bytearray(buf_a)
    overlays = {}

    if kind == "sand":
        # Falling sand: each column has a deterministic grain stagger; the frontier
        # dissolves downward like falling sand particles revealing buf_b above.
        for x in range(width):
            col_jitter = ((x * 73 + 19) % 29) / 29.0 * 0.22
            wave = math.sin(x * 0.14) * 0.06
            col_p = smoothstep((t * 1.28) - col_jitter - wave)
            cut_py = int(col_p * (pixel_h + 10))
            feather = 10

            for py in range(pixel_h):
                off = py * row_stride + x * 3
                if py < cut_py - feather:
                    out[off:off + 3] = buf_b[off:off + 3]
                elif py < cut_py:
                    local_a = smoothstep((cut_py - py) / feather)
                    wb = int(local_a * 256)
                    wa = 256 - wb
                    out[off] = (buf_a[off] * wa + buf_b[off] * wb) >> 8
                    out[off + 1] = (buf_a[off + 1] * wa + buf_b[off + 1] * wb) >> 8
                    out[off + 2] = (buf_a[off + 2] * wa + buf_b[off + 2] * wb) >> 8

            # Falling sand grains near and below the frontier
            cell_y = cut_py // 2
            for dy in range(-1, 5):
                gy = cell_y + dy
                if 0 <= gy < term_height and ((x * 13 + gy * 7 + int(t * 20)) % 3 == 0):
                    src_py = min(pixel_h - 1, max(0, gy * 2))
                    soff = src_py * row_stride + x * 3
                    r, g, b = buf_a[soff], buf_a[soff + 1], buf_a[soff + 2]
                    # Warm golden sand tint blended with original pixel color
                    sr = min(255, (r * 2 + 245) // 3)
                    sg = min(255, (g * 2 + 215) // 3)
                    sb = min(255, (b * 2 + 145) // 3)
                    glyph = SAND_GLYPHS[(x + gy + int(t * 15)) % len(SAND_GLYPHS)]
                    overlays[(x, gy)] = (glyph, (sr, sg, sb))

    elif kind == "breeze":
        # Diagonal wind-swept petal breeze from top-left to bottom-right
        max_diag = width + pixel_h
        feather = max(12.0, max_diag * 0.16)
        front = t * (max_diag + feather)
        for py in range(pixel_h):
            row_off = py * row_stride
            for x in range(width):
                d = x + py * 0.85 + math.sin(py * 0.12 + t * 4.0) * 6.0
                if d < front - feather:
                    off = row_off + x * 3
                    out[off:off + 3] = buf_b[off:off + 3]
                elif d < front:
                    local_a = smoothstep((front - d) / feather)
                    wb = int(local_a * 256)
                    wa = 256 - wb
                    off = row_off + x * 3
                    out[off] = (buf_a[off] * wa + buf_b[off] * wb) >> 8
                    out[off + 1] = (buf_a[off + 1] * wa + buf_b[off + 1] * wb) >> 8
                    out[off + 2] = (buf_a[off + 2] * wa + buf_b[off + 2] * wb) >> 8
                    if py % 2 == 0 and ((x * 17 + py * 11 + int(t * 18)) % 19 == 0):
                        overlays[(x, py // 2)] = (
                            FLORAL_GLYPHS[(x + py) % len(FLORAL_GLYPHS)],
                            (255, 185, 210),
                        )

    elif kind == "ripple":
        # Smooth radial bloom expanding from the center
        cx = width * 0.5
        cy = pixel_h * 0.5
        max_r = math.hypot(cx, cy)
        feather = max(8.0, max_r * 0.18)
        front = t * (max_r + feather)
        for py in range(pixel_h):
            row_off = py * row_stride
            dy = (py - cy) * 1.0
            for x in range(width):
                r = math.hypot(x - cx, dy)
                if r < front - feather:
                    off = row_off + x * 3
                    out[off:off + 3] = buf_b[off:off + 3]
                elif r < front:
                    local_a = smoothstep((front - r) / feather)
                    wb = int(local_a * 256)
                    wa = 256 - wb
                    off = row_off + x * 3
                    out[off] = (buf_a[off] * wa + buf_b[off] * wb) >> 8
                    out[off + 1] = (buf_a[off + 1] * wa + buf_b[off + 1] * wb) >> 8
                    out[off + 2] = (buf_a[off + 2] * wa + buf_b[off + 2] * wb) >> 8

    elif kind == "rain":
        # Vertical rain streaks cascading down from top to bottom
        for x in range(width):
            streak = ((x * 37 + 11) % 17) / 17.0 * 0.32
            col_p = smoothstep((t * 1.35) - streak)
            cut_py = int(col_p * (pixel_h + 12))
            feather = 12
            for py in range(pixel_h):
                off = py * row_stride + x * 3
                if py < cut_py - feather:
                    out[off:off + 3] = buf_b[off:off + 3]
                elif py < cut_py:
                    local_a = smoothstep((cut_py - py) / feather)
                    wb = int(local_a * 256)
                    wa = 256 - wb
                    out[off] = (buf_a[off] * wa + buf_b[off] * wb) >> 8
                    out[off + 1] = (buf_a[off + 1] * wa + buf_b[off + 1] * wb) >> 8
                    out[off + 2] = (buf_a[off + 2] * wa + buf_b[off + 2] * wb) >> 8

            cell_y = cut_py // 2
            if 0 <= cell_y < term_height and (x % 3 == 0):
                overlays[(x, cell_y)] = (
                    RAIN_GLYPHS[(x + int(t * 20)) % len(RAIN_GLYPHS)],
                    (175, 220, 255),
                )

    return bytes(out), overlays


# ---------------------------------------------------------------------------
# Terminal Frame Renderers
# ---------------------------------------------------------------------------
def render_halfblock(rgb_bytes, width, term_height, petals, extra_overlays=None):
    """Renders RGB24 buffer of size (width, term_height * 2) using ▀ half-blocks."""
    overlay_map = dict(extra_overlays) if extra_overlays else {}
    for p in petals:
        px = int(p.x)
        py = int(p.y)
        if 0 <= px < width and 0 <= py < term_height:
            overlay_map[(px, py)] = (p.glyph, p.color)

    row_stride = width * 3
    lines = []
    for y in range(term_height):
        top_off = (y * 2) * row_stride
        bot_off = (y * 2 + 1) * row_stride
        parts = []
        last_fg = None
        last_bg = None

        for x in range(width):
            if (x, y) in overlay_map:
                glyph, (pr, pg, pb) = overlay_map[(x, y)]
                bg_idx = bot_off + x * 3
                br, bg_, bb = rgb_bytes[bg_idx], rgb_bytes[bg_idx + 1], rgb_bytes[bg_idx + 2]
                fg = (pr, pg, pb)
                bg = (br, bg_, bb)
                ch = glyph
            else:
                t_idx = top_off + x * 3
                b_idx = bot_off + x * 3
                fg = (rgb_bytes[t_idx], rgb_bytes[t_idx + 1], rgb_bytes[t_idx + 2])
                bg = (rgb_bytes[b_idx], rgb_bytes[b_idx + 1], rgb_bytes[b_idx + 2])
                ch = "▀"

            seq = ""
            if fg != last_fg:
                seq += f"\033[38;2;{fg[0]};{fg[1]};{fg[2]}m"
                last_fg = fg
            if bg != last_bg:
                seq += f"\033[48;2;{bg[0]};{bg[1]};{bg[2]}m"
                last_bg = bg
            parts.append(seq + ch)

        parts.append("\033[0m")
        lines.append("".join(parts))
    return "\n".join(lines)


def render_glyph_mode(rgb_bytes, width, term_height, petals, mode, extra_overlays=None):
    """Renders RGB24 buffer of size (width, term_height * 2) as truecolor ASCII or floral art."""
    overlay_map = dict(extra_overlays) if extra_overlays else {}
    for p in petals:
        px = int(p.x)
        py = int(p.y)
        if 0 <= px < width and 0 <= py < term_height:
            overlay_map[(px, py)] = (p.glyph, p.color)

    row_stride = width * 3
    ramp_len = len(ASCII_RAMP) - 1
    floral_len = len(FLORAL_GLYPHS)
    lines = []

    for y in range(term_height):
        top_off = (y * 2) * row_stride
        bot_off = (y * 2 + 1) * row_stride
        parts = []
        last_fg = None

        for x in range(width):
            if (x, y) in overlay_map:
                ch, fg = overlay_map[(x, y)]
            else:
                t_idx = top_off + x * 3
                b_idx = bot_off + x * 3
                r = (rgb_bytes[t_idx] + rgb_bytes[b_idx]) >> 1
                g = (rgb_bytes[t_idx + 1] + rgb_bytes[b_idx + 1]) >> 1
                b = (rgb_bytes[t_idx + 2] + rgb_bytes[b_idx + 2]) >> 1
                fg = (r, g, b)
                lum = (r * 77 + g * 150 + b * 29) >> 8
                if mode == "floral":
                    ch = " " if lum < 18 else FLORAL_GLYPHS[(x * 3 + y * 5 + lum // 32) % floral_len]
                else:
                    ch = ASCII_RAMP[(lum * ramp_len) // 255]

            if fg != last_fg:
                parts.append(f"\033[38;2;{fg[0]};{fg[1]};{fg[2]}m{ch}")
                last_fg = fg
            else:
                parts.append(ch)

        parts.append("\033[0m")
        lines.append("".join(parts))
    return "\n".join(lines)


def render_inline_png(png_bytes, width, term_height):
    """Formats an OSC 1337 inline image sequence (works in iTerm2 & VS Code with enableImages)."""
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return (
        f"\033[2J\033[H"
        f"\033]1337;File=inline=1;width={width};height={term_height};preserveAspectRatio=1:{b64}\a"
    )


def encode_rgb_to_png(rgb_bytes, width, height):
    """Encodes raw RGB24 bytes to PNG via ffmpeg for pixel mode video frames."""
    cmd = [
        "ffmpeg", "-v", "error",
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}",
        "-i", "-",
        "-f", "image2pipe",
        "-vcodec", "png",
        "-",
    ]
    try:
        return subprocess.check_output(cmd, input=rgb_bytes, stderr=subprocess.DEVNULL)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Non-blocking Keyboard Reader
# ---------------------------------------------------------------------------
def poll_key(is_interactive):
    if sys.platform == "win32" and msvcrt:
        if msvcrt.kbhit():
            return msvcrt.getch().decode("utf-8", errors="ignore")
    elif is_interactive and select:
        if select.select([sys.stdin], [], [], 0.0)[0]:
            return sys.stdin.read(1)
    return None


# ---------------------------------------------------------------------------
# Main Playback Loop
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Terminal Photo & Video Player with Looped Audio & Smooth Transitions"
    )
    parser.add_argument(
        "--photos",
        default=None,
        help="Path to a photo file, folder of photos, or glob pattern (default: auto-detect in ./media)",
    )
    parser.add_argument(
        "--video",
        default=None,
        help="Path to a video file (default: auto-detect in ./media)",
    )
    parser.add_argument(
        "--audio",
        default=None,
        help="Path to a background audio file (default: auto-detect in ./media or extract from video)",
    )
    parser.add_argument(
        "--mode",
        choices=RENDER_MODES,
        default="photo",
        help="Render mode: photo (truecolor half-block, default), ascii, floral, or pixel (OSC 1337)",
    )
    parser.add_argument(
        "--transition",
        choices=TRANSITION_MODES,
        default="auto",
        help="Photo transition style: auto (cycles sand/breeze/ripple/rain/dissolve), sand, breeze, ripple, rain, dissolve",
    )
    parser.add_argument(
        "--photo-duration",
        type=float,
        default=5.0,
        help="Seconds to show each photo including transition (default: 5.0s)",
    )
    parser.add_argument(
        "--fade",
        type=float,
        default=1.6,
        help="Transition duration between photos in seconds (default: 1.6s)",
    )
    parser.add_argument(
        "--order",
        choices=["photos-first", "video-first"],
        default="photos-first",
        help="Playback order when both photos and video are provided (default: photos-first)",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=30,
        help="Target framerate (default: 30 FPS)",
    )
    parser.add_argument(
        "--petals",
        action="store_true",
        help="Enable gentle falling petal overlay (toggle live with p)",
    )
    parser.add_argument(
        "--no-sound",
        action="store_true",
        help="Disable audio playback",
    )
    parser.add_argument(
        "--audio-delay",
        type=float,
        default=0.0,
        help="Audio offset calibration in seconds (adjust live with [ and ])",
    )
    parser.add_argument(
        "--no-loop",
        action="store_true",
        help="Play once instead of looping slideshow and music",
    )
    args = parser.parse_args()

    require_ffmpeg()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    media_dir = os.path.join(script_dir, "media")
    cache_dir = os.path.join(script_dir, ".media_cache")

    photos, video, audio_src = discover_media(media_dir, args.photos, args.video, args.audio)
    if not photos and not video:
        print(
            "No photos or video found.\n"
            "Either place your files in ./media/ or pass --photos / --video:\n"
            "  python3 play.py --photos ./my_pics --video ./clip.mp4 --audio ./song.mp3",
            file=sys.stderr,
        )
        sys.exit(1)

    loop_enabled = not args.no_loop
    playable_audio = None if args.no_sound else prepare_audio_file(audio_src, video, cache_dir)
    audio = AudioPlayer(playable_audio, loop=loop_enabled) if playable_audio else None

    mode_idx = RENDER_MODES.index(args.mode)
    trans_idx = TRANSITION_MODES.index(args.transition)
    show_petals = args.petals
    audio_offset = args.audio_delay
    fps = max(10, min(60, args.fps))
    frame_interval = 1.0 / fps
    fade_dur = min(args.fade, max(0.2, args.photo_duration * 0.7))

    if photos and video:
        stages = ["photos", "video"] if args.order == "photos-first" else ["video", "photos"]
    elif photos:
        stages = ["photos"]
    else:
        stages = ["video"]

    if sys.platform == "win32":
        os.system("")

    is_interactive = sys.stdin.isatty() and sys.stdout.isatty()
    old_term_settings = None
    if is_interactive and termios and tty:
        fd = sys.stdin.fileno()
        try:
            old_term_settings = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        except Exception:
            old_term_settings = None

    os.write(1, b"\033[?1049h\033[?25l\033[2J")

    video_proc = None

    def stop_video():
        nonlocal video_proc
        if video_proc:
            try:
                video_proc.terminate()
                video_proc.wait(timeout=0.5)
            except Exception:
                try:
                    video_proc.kill()
                except Exception:
                    pass
            video_proc = None

    def cleanup(sig=None, frame=None):
        stop_video()
        if audio:
            audio.stop()
        if is_interactive and old_term_settings and termios:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term_settings)
            except Exception:
                pass
        try:
            os.write(1, b"\033[?1049l\033[?25h\033[0m")
        except Exception:
            pass
        if sig:
            sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    try:
        cols, lines = shutil.get_terminal_size((100, 32))
        render_w = max(20, cols)
        render_h = max(8, lines - 2)
        pixel_h = render_h * 2

        petals = [FallingPetal(render_w, render_h) for _ in range(18)]
        photo_cache = {}
        photo_png_cache = {}

        def get_photo_rgb(idx, w, ph):
            key = (idx, w, ph)
            if key not in photo_cache:
                photo_cache[key] = decode_image_rgb(photos[idx], w, ph)
            return photo_cache[key]

        def get_photo_png(idx):
            if idx not in photo_png_cache:
                photo_png_cache[idx] = decode_image_png(photos[idx])
            return photo_png_cache[idx]

        # Pre-decode all photos up front so transitions are silky smooth with zero stutter
        for i in range(len(photos)):
            get_photo_rgb(i, render_w, pixel_h)

        if audio:
            audio.start()

        start_time = time.perf_counter()
        total_paused_time = 0.0
        pause_start = 0.0
        is_paused = False
        frame_idx = 0

        stage_idx = 0
        stage_start_elapsed = 0.0
        video_frame_bytes = render_w * pixel_h * 3
        last_video_rgb = None
        last_pixel_photo_idx = -1
        photos_total_dur = len(photos) * args.photo_duration

        while True:
            key = poll_key(is_interactive)
            if key:
                lk = key.lower()
                if lk == "q":
                    break
                elif lk == "r":
                    stop_video()
                    if audio:
                        audio.start()
                    start_time = time.perf_counter()
                    total_paused_time = 0.0
                    is_paused = False
                    frame_idx = 0
                    stage_idx = 0
                    stage_start_elapsed = 0.0
                    last_pixel_photo_idx = -1
                    continue
                elif key == " ":
                    if not is_paused:
                        is_paused = True
                        pause_start = time.perf_counter()
                        if audio:
                            audio.pause()
                    else:
                        is_paused = False
                        total_paused_time += time.perf_counter() - pause_start
                        if audio:
                            audio.resume()
                elif lk == "m":
                    mode_idx = (mode_idx + 1) % len(RENDER_MODES)
                    last_pixel_photo_idx = -1
                elif lk == "t":
                    trans_idx = (trans_idx + 1) % len(TRANSITION_MODES)
                elif lk == "p":
                    show_petals = not show_petals
                elif key == "[":
                    audio_offset -= 0.25
                elif key == "]":
                    audio_offset += 0.25
                elif lk in ("n", "b") and stages[stage_idx] == "photos" and len(photos) > 1:
                    cur_in_stage = (time.perf_counter() - start_time - total_paused_time - audio_offset) - stage_start_elapsed
                    cur_idx = int(cur_in_stage // args.photo_duration) % len(photos)
                    target_idx = (cur_idx + (1 if lk == "n" else -1)) % len(photos)
                    stage_start_elapsed = (
                        (time.perf_counter() - start_time - total_paused_time - audio_offset)
                        - target_idx * args.photo_duration
                    )
                    last_pixel_photo_idx = -1

            if audio:
                audio.ensure_looping()

            if is_paused:
                time.sleep(0.02)
                continue

            now = time.perf_counter()
            elapsed = (now - start_time) - total_paused_time - audio_offset
            if elapsed < 0:
                time.sleep(0.005)
                continue

            target_frame = int(elapsed * fps)
            if target_frame < frame_idx:
                time.sleep(0.002)
                continue
            frame_idx += 1

            # Handle terminal resize cleanly
            new_cols, new_lines = shutil.get_terminal_size((100, 32))
            if new_cols != cols or new_lines != lines:
                cols, lines = new_cols, new_lines
                render_w = max(20, cols)
                render_h = max(8, lines - 2)
                pixel_h = render_h * 2
                video_frame_bytes = render_w * pixel_h * 3
                last_pixel_photo_idx = -1
                if video_proc:
                    stop_video()
                    video_proc = open_video_stream(video, render_w, pixel_h, fps)

            curr_stage = stages[stage_idx]
            stage_elapsed = elapsed - stage_start_elapsed
            curr_mode = RENDER_MODES[mode_idx]
            curr_trans_setting = TRANSITION_MODES[trans_idx]

            rgb_to_draw = None
            pixel_png = None
            trans_overlays = None
            stage_label = ""
            finished_all = False

            if curr_stage == "photos":
                if not loop_enabled and stage_elapsed >= photos_total_dur:
                    if stage_idx + 1 < len(stages):
                        stage_idx += 1
                        stage_start_elapsed = elapsed
                        continue
                    else:
                        finished_all = True
                        p_idx = len(photos) - 1
                        rgb_to_draw = get_photo_rgb(p_idx, render_w, pixel_h)
                        stage_label = f"📷 [PHOTO {p_idx + 1}/{len(photos)} - COMPLETE]"
                else:
                    # Seamless looping across all photos (last photo transitions smoothly back to photo 0)
                    cycle_elapsed = stage_elapsed % photos_total_dur if len(photos) > 0 else 0.0
                    p_idx = min(len(photos) - 1, int(cycle_elapsed // args.photo_duration))
                    in_photo_t = cycle_elapsed - p_idx * args.photo_duration
                    cur_rgb = get_photo_rgb(p_idx, render_w, pixel_h)

                    next_idx = (p_idx + 1) % len(photos)
                    can_transition = (len(photos) > 1) and (loop_enabled or p_idx + 1 < len(photos))

                    if (
                        fade_dur > 0
                        and can_transition
                        and in_photo_t > args.photo_duration - fade_dur
                        and curr_mode != "pixel"
                    ):
                        nxt_rgb = get_photo_rgb(next_idx, render_w, pixel_h)
                        if cur_rgb and nxt_rgb:
                            prog = (in_photo_t - (args.photo_duration - fade_dur)) / fade_dur
                            active_kind = (
                                CYCLE_TRANSITIONS[p_idx % len(CYCLE_TRANSITIONS)]
                                if curr_trans_setting == "auto"
                                else curr_trans_setting
                            )
                            rgb_to_draw, trans_overlays = build_transition_frame(
                                cur_rgb, nxt_rgb, prog, render_w, render_h, active_kind
                            )
                        else:
                            rgb_to_draw = cur_rgb
                    else:
                        rgb_to_draw = cur_rgb

                    if curr_mode == "pixel" and p_idx != last_pixel_photo_idx:
                        pixel_png = get_photo_png(p_idx)
                        last_pixel_photo_idx = p_idx

                    name = os.path.basename(photos[p_idx])
                    stage_label = f"📷 [PHOTO {p_idx + 1}/{len(photos)}: {name}]"

            elif curr_stage == "video":
                if video_proc is None:
                    video_proc = open_video_stream(video, render_w, pixel_h, fps)
                raw = video_proc.stdout.read(video_frame_bytes) if video_proc and video_proc.stdout else b""
                if len(raw) < video_frame_bytes:
                    stop_video()
                    if stage_idx + 1 < len(stages):
                        stage_idx += 1
                        stage_start_elapsed = elapsed
                        continue
                    elif loop_enabled:
                        stage_idx = 0
                        stage_start_elapsed = elapsed
                        continue
                    else:
                        finished_all = True
                        rgb_to_draw = last_video_rgb
                        stage_label = "🎬 [VIDEO COMPLETE]"
                else:
                    last_video_rgb = raw
                    rgb_to_draw = raw
                    if curr_mode == "pixel":
                        pixel_png = encode_rgb_to_png(raw, render_w, pixel_h)
                    vname = os.path.basename(video)
                    stage_label = f"🎬 [VIDEO: {vname}]"

            active_petals = []
            if show_petals:
                for p in petals:
                    p.update(frame_interval, elapsed, render_w, render_h)
                active_petals = petals

            if curr_mode == "pixel":
                frame_body = render_inline_png(pixel_png, render_w, render_h) if pixel_png else ""
            elif rgb_to_draw:
                if curr_mode == "photo":
                    frame_body = render_halfblock(rgb_to_draw, render_w, render_h, active_petals, trans_overlays)
                else:
                    frame_body = render_glyph_mode(rgb_to_draw, render_w, render_h, active_petals, curr_mode, trans_overlays)
            else:
                frame_body = "\n" * (render_h - 1)

            el_min = int(elapsed // 60)
            el_sec = int(elapsed % 60)
            status = (
                f" {stage_label} | [{curr_mode.upper()}] [TX:{curr_trans_setting.upper()}] {el_min:02d}:{el_sec:02d} | "
                f"Space: Pause | m: Mode | t: Transition | n/b: Photo | p: Petals | q: Quit "
            )
            if len(status) > cols:
                status = status[:cols]
            else:
                status = status.ljust(cols)
            status_bar = f"\033[7m{status}\033[0m"

            if curr_mode == "pixel":
                out = f"{frame_body}\033[{render_h + 1};1H{status_bar}" if frame_body else f"\033[{render_h + 1};1H{status_bar}"
            else:
                out = f"\033[H{frame_body}\n{status_bar}"

            os.write(1, out.encode("utf-8", errors="replace"))

            if finished_all:
                while True:
                    k = poll_key(is_interactive)
                    if k:
                        if k.lower() == "q":
                            return
                        elif k.lower() == "r":
                            if audio:
                                audio.start()
                            start_time = time.perf_counter()
                            total_paused_time = 0.0
                            frame_idx = 0
                            stage_idx = 0
                            stage_start_elapsed = 0.0
                            break
                    time.sleep(0.05)

    finally:
        cleanup()


if __name__ == "__main__":
    main()
