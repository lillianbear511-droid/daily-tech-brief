#!/usr/bin/env python3
"""
Daily Tech Brief — content builder.

Turns a prepared article script into a practice unit:
  content/<date>.json  ->  app/data/<date>.json + app/audio/<date>-*.mp3

Usage:
  python3 pipeline/generate.py --date 2026-10-24
  python3 pipeline/generate.py --date 2026-10-25 --voice en-US-AvaNeural
  python3 pipeline/generate.py --list-feeds           # print today's candidates

Requires: edge-tts (pip install edge-tts), ffmpeg.
No API key, no paid service. Voice output is Microsoft Neural TTS.
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date as date_cls
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTENT = ROOT / "content"
DATA = ROOT / "data"
AUDIO = ROOT / "audio"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import slots  # noqa: E402  (am/pm slugs shared with compose + push)

DEFAULT_VOICE = "en-US-AndrewNeural"
DEFAULT_RATE = "-18%"         # slower than news pace, lands near 130 wpm
FALLBACK_SAY_VOICE = "Samantha"

# edge-tts only returns audio-24khz-48kbitrate-mono-mp3. It used to be rebuilt
# at 44.1 kHz / 96 kbps to give the decoder room, but that tripled the file for
# no audible gain on speech — and a 930 KB clip needs 12 KB/s sustained just to
# play in real time, which a phone on a weak link cannot hold. 24 kHz / 32 kbps
# is the same 24 kHz the voice was synthesised at, one third of the bytes, and
# still clearly intelligible. Never resample upward, never encode above source.
OUT_SR = 24000
OUT_BITRATE = "32k"
GAP_MS = 220                  # breath between sentences, in the full audio only
FADE = 0.01                   # kills the clicks at each clip's first sample

FEEDS = {
    "The Verge": "https://www.theverge.com/rss/index.xml",
    "TechCrunch": "https://techcrunch.com/feed/",
    "Ars Technica": "https://feeds.arstechnica.com/arstechnica/index",
    "MIT Tech Review": "https://www.technologyreview.com/feed/",
}

# stories that make bad listening practice
SKIP_WORDS = ("raises", "funding round", "valuation", "acquires", "IPO",
              "layoffs", "deal of the day", "review:", "hands-on", "best ")


# ---------------------------------------------------------------- text utils

def split_sentences(text: str):
    """Split on sentence boundaries. Keeps abbreviations intact."""
    text = re.sub(r"\s+", " ", text).strip()
    protected = text
    for i, abbr in enumerate(("Mr.", "Ms.", "Dr.", "Prof.", "U.S.", "e.g.", "i.e.", "Inc.", "Corp.")):
        protected = protected.replace(abbr, f"\x00{i}\x00")
    parts = re.split(r"(?<=[.!?])\s+(?=[\"'\u201cA-Z0-9])", protected)
    out = []
    for p in parts:
        p = p.strip()
        for i, abbr in enumerate(("Mr.", "Ms.", "Dr.", "Prof.", "U.S.", "e.g.", "i.e.", "Inc.", "Corp.")):
            p = p.replace(f"\x00{i}\x00", abbr)
        if len(p.split()) >= 3:
            out.append(p)
    return out


def word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z']+", text))


# ---------------------------------------------------------------- TTS

def tts_edge(text: str, out_mp3: Path, voice: str, rate: str):
    import edge_tts

    async def run():
        comm = edge_tts.Communicate(text, voice, rate=rate)
        await comm.save(str(out_mp3))

    asyncio.run(run())


def tts_say(text: str, out_mp3: Path, wpm: int = 148):
    """Offline fallback when edge-tts is unavailable (needs no network)."""
    aiff = out_mp3.with_suffix(".aiff")
    subprocess.run(["say", "-v", FALLBACK_SAY_VOICE, "-r", str(wpm),
                    "-o", str(aiff), text], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(aiff),
                    "-codec:a", "libmp3lame", "-qscale:a", "4", str(out_mp3)], check=True)
    aiff.unlink(missing_ok=True)


def speak(text: str, out_mp3: Path, voice: str, rate: str, allow_fallback=True):
    """Synthesise one line, retrying transient failures.

    edge-tts hits a websocket endpoint that intermittently answers
    NoAudioReceived when it is throttling — the same word usually works two
    seconds later. One failure used to abort the whole build, so retry first
    and only then decide the service is really down.
    """
    last = None
    for attempt, wait in enumerate((0, 2.5, 6.0), start=1):
        if wait:
            time.sleep(wait)
        try:
            out_mp3.unlink(missing_ok=True)
            tts_edge(text, out_mp3, voice, rate)
            # NoAudioReceived can still leave a 0-byte or header-only file.
            if out_mp3.exists() and out_mp3.stat().st_size > 1000:
                return "edge" if attempt == 1 else f"edge*{attempt}"
            last = f"empty audio ({out_mp3.stat().st_size if out_mp3.exists() else 0} bytes)"
        except Exception as exc:                   # noqa: BLE001
            last = f"{exc.__class__.__name__}: {exc}"
        print(f"    TTS attempt {attempt} failed — {last}")

    # macOS-only offline engine. On Linux runners `say` does not exist, so
    # calling it turned a retryable hiccup into FileNotFoundError.
    if not allow_fallback or sys.platform != "darwin" or not shutil.which("say"):
        raise RuntimeError(f"edge-tts failed after 3 attempts — {last}")
    print("    falling back to say")
    tts_say(text, out_mp3)
    return "say"


def duration_seconds(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=True).stdout.strip()
        return round(float(out), 1)
    except Exception:                              # noqa: BLE001
        return 0.0


def verify_full_audio(path: Path, declared: float, segments: list):
    """Refuse to publish an mp3 that a player could only decode part of.

    ffprobe reads the header, so a truncated or mis-stitched file can still
    claim its full length while the player stops after a few seconds. Decode
    the entire stream to PCM and compare the real length against both the
    header and the sum of the clips that went into it.
    """
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path),
         "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
        capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError("full audio failed a complete decode: "
                           + proc.stderr.decode(errors="replace")[:200])
    decoded = len(proc.stdout) / 2 / 8000
    parts = (sum(s.get("duration", 0) for s in segments)
             + GAP_MS / 1000 * max(0, len(segments) - 1))
    if declared <= 0 or decoded <= 0:
        raise RuntimeError(f"full audio has no usable duration ({path.name})")
    if abs(decoded - declared) > 1.0:
        raise RuntimeError(f"full audio decodes to {decoded:.1f}s but the header "
                           f"says {declared:.1f}s — refusing to publish {path.name}")
    if parts and not (parts * 0.9 <= decoded <= parts * 1.15):
        raise RuntimeError(f"full audio is {decoded:.1f}s but {len(segments)} clips "
                           f"should make {parts:.1f}s — refusing to publish {path.name}")
    print(f"    audio verified · decoded {decoded:.1f}s / header {declared:.1f}s",
          flush=True)


def _ffmpeg(args):
    proc = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.strip()[:300]}")


def _to_wav(raw: Path, wav: Path):
    """Raw TTS clip -> clean 44.1 kHz mono PCM, faded at both ends."""
    _ffmpeg(["-i", str(raw),
             "-af", (f"highpass=f=70,"
                     f"afade=t=in:st=0:d={FADE},"
                     f"areverse,afade=t=in:st=0:d={FADE},areverse"),
             "-ar", str(OUT_SR), "-ac", "1", "-c:a", "pcm_s16le", str(wav)])


def _silence_wav(wav: Path):
    _ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={OUT_SR}:cl=mono",
             "-t", f"{GAP_MS / 1000}", "-c:a", "pcm_s16le", str(wav)])


def _wav_to_mp3(wav: Path, mp3: Path):
    _ffmpeg(["-i", str(wav), "-c:a", "libmp3lame", "-b:a", OUT_BITRATE,
             "-ar", str(OUT_SR), "-ac", "1", str(mp3)])


def join_wavs(wavs, out_mp3: Path):
    """Join prepared PCM clips with a short breath between, encode once.

    Never copy mp3 frames to do this: each clip's encoder padding survives a
    copy and lands on the next sentence as a click.
    """
    work = Path(tempfile.mkdtemp(prefix="dtb-"))
    try:
        silence = work / "gap.wav"
        _silence_wav(silence)
        seq = []
        for i, w in enumerate(wavs):
            if i:
                seq.append(silence)
            seq.append(w)
        args = []
        for p in seq:
            args += ["-i", str(p)]
        chain = "".join(f"[{i}:a]" for i in range(len(seq)))
        args += ["-filter_complex", f"{chain}concat=n={len(seq)}:v=0:a=1[out]",
                 "-map", "[out]", "-c:a", "pcm_s16le",
                 "-ar", str(OUT_SR), "-ac", "1", str(work / "joined.wav")]
        _ffmpeg(args)
        _wav_to_mp3(work / "joined.wav", out_mp3)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- build

def build(slug: str, voice: str, rate: str) -> dict:
    """slug is 'YYYY-MM-DD-am' / '-pm', or a bare date for a legacy day."""
    date_part, slot = slots.parse(slug)
    src = CONTENT / f"{slug}.json"
    if not src.exists():
        sys.exit(f"missing {src}\nCreate the article script first, then re-run.")

    meta = json.loads(src.read_text(encoding="utf-8"))
    lines = normalise_lines(meta)
    script = meta.get("script") or " ".join(l["en"] for l in lines)
    words = word_count(script)

    AUDIO.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)

    print(f"[{slug}] {len(lines)} sentences, {words} words")
    rawdir = Path(tempfile.mkdtemp(prefix="dtb-say-"))
    seg_meta, wavs = [], []
    try:
        for i, line in enumerate(lines, start=1):
            raw = rawdir / f"s{i}.mp3"
            engine = speak(line["en"], raw, voice, rate)
            wav = rawdir / f"s{i}.wav"
            _to_wav(raw, wav)              # 44.1 kHz, faded, clipped clean
            wavs.append(wav)
            out = AUDIO / f"{slug}-s{i}.mp3"
            _wav_to_mp3(wav, out)
            dur = duration_seconds(out)
            if dur < 0.5:
                raise RuntimeError(f"sentence {i} produced only {dur}s of audio — aborting")
            seg_meta.append({
                "id": i,
                "text": line["en"],
                "zh": line["zh"],
                "audio": f"audio/{out.name}",
                "duration": dur,
                "focus": line["focus"],
            })
            print(f"   s{i:<2} {dur:>5.1f}s  {engine:<4}  {line['en'][:52]}")
        # Join while the PCM clips still exist — they are the source of truth,
        # the per-sentence mp3s are just what the phone streams.
        full = AUDIO / f"{slug}-full.mp3"
        join_wavs(wavs, full)
    finally:
        shutil.rmtree(rawdir, ignore_errors=True)

    total = duration_seconds(full)
    verify_full_audio(full, total, seg_meta)

    payload = {
        "id": slug,
        "date": date_part,
        "slot": slot,
        "source": meta["source"],
        "source_url": meta.get("source_url", ""),
        "headline": meta["headline"],
        "audio": f"audio/{full.name}",
        "duration": total,
        "wpm": round(words / (total / 60), 1) if total else 0,
        "script": script,
        "sentences": seg_meta,
        "terms": meta.get("terms", []),
        "grammar": meta.get("grammar", []),
        "questions": meta.get("questions", []),
        "recall_prompts": meta.get("recall_prompts", ["What changed?", "Why does it matter?", "Who is affected?"]),
    }
    (DATA / f"{slug}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    rebuild_index()
    print(f"[{slug}] done · {total:.0f}s full audio · {payload['wpm']} wpm")
    return payload


def normalise_lines(meta: dict):
    """One shape for every day, old files included.

    New scripts arrive as `lines: [{en, zh, focus}]`, which keeps translation
    and tip glued to the sentence they belong to. Older files only have a
    `script` paragraph plus a parallel `focus` list, so fall back to splitting
    and zipping — never silently lose a sentence.
    """
    lines = []
    for item in meta.get("lines") or []:
        en = (item.get("en") or "").strip()
        if not en:
            continue
        lines.append({"en": en,
                      "zh": (item.get("zh") or "").strip(),
                      "focus": (item.get("focus") or "").strip()})
    if lines:
        return lines

    sentences = split_sentences(meta.get("script", ""))
    focus = meta.get("focus") or []
    zh = meta.get("translation") or []
    return [{"en": s,
             "zh": zh[i].strip() if i < len(zh) else "",
             "focus": focus[i].strip() if i < len(focus) else ""}
            for i, s in enumerate(sentences)]


def rebuild_index():
    days = []
    for f in sorted(DATA.glob("*.json")):
        if f.name == "index.json":
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:                          # noqa: BLE001
            continue
        # Files written before the second daily issue existed have no id/slot,
        # and their name is just the date — accept them as a one-issue day.
        slug = d.get("id") or f.stem
        try:
            date_part, slot = slots.parse(slug)
        except ValueError:
            print(f"  ! skipping {f.name}: not a brief file")
            continue
        days.append({
            "id": slug,
            "date": date_part,
            "slot": slot,
            "headline": d["headline"],
            "source": d["source"],
            "duration": d.get("duration", 0),
            "sentences": len(d.get("sentences", [])),
        })
    # Newest first; inside one day the evening issue is the later one.
    days.sort(key=lambda x: (x["date"], x["slot"]), reverse=True)
    (DATA / "index.json").write_text(
        json.dumps({"updated": datetime.now().isoformat(timespec="seconds"),
                    "days": days}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"index.json · {len(days)} issue(s)")


# ---------------------------------------------------------------- feed helper

def list_feeds():
    for name, url in FEEDS.items():
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            root = ET.fromstring(urllib.request.urlopen(req, timeout=20).read())
            items = root.findall(".//item") or [
                e for e in root.iter() if e.tag.endswith("entry")]
            print(f"\n== {name} ==")
            for it in items[:8]:
                title = (it.findtext("title") or "").strip()
                if not title or any(w in title.lower() for w in SKIP_WORDS):
                    continue
                link = it.findtext("link")
                if not link:
                    for child in it:
                        if child.tag.endswith("link") and child.get("href"):
                            link = child.get("href")
                            break
                print(f"  · {title}")
                print(f"    {link}")
        except Exception as exc:                   # noqa: BLE001
            print(f"\n== {name} == FAILED: {exc}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None,
                    help="YYYY-MM-DD, or a full slug like 2026-10-27-pm")
    ap.add_argument("--slot", default="auto",
                    help="am / pm / auto (pick by local hour) / none (single daily issue)")
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--rate", default=DEFAULT_RATE, help="e.g. -8%% or +0%%")
    ap.add_argument("--list-feeds", action="store_true")
    ap.add_argument("--reindex", action="store_true")
    args = ap.parse_args()

    if args.list_feeds:
        list_feeds()
        return
    if args.reindex:
        rebuild_index()
        return

    raw = args.date or date_cls.today().isoformat()
    if re.search(r"-(?:am|pm)$", raw):        # already a slug, do not double it
        slug = raw
    else:
        slug = slots.make(raw, slots.resolve(args.slot))
    build(slug, args.voice, args.rate)


if __name__ == "__main__":
    main()
