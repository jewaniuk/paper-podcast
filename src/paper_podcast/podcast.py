"""Making one podcast episode: pick, fetch text, write the script, voice it, save, tag."""

import base64
import io
import logging
import random
import re
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import TypeVar

import anthropic
import lameenc
from pypdf import PdfReader
from google import genai
from google.genai import errors
from google.genai._interactions import InternalServerError  # the Interactions API raises its own 5xx class
from mutagen.id3 import COMM, ID3, TIT2, TPE1, WOAF

from paper_podcast import sources
from paper_podcast.config import CLAUDE_TEXT_MODEL, GEMINI_TTS_MODEL, PODCASTS_DIR, env
from paper_podcast.identifiers import arxiv_id
from paper_podcast.pick import split_kinds, to_read
from paper_podcast.zotero import Zotero

T = TypeVar("T")
HOSTS = {"Alex": "Kore", "Sam": "Puck"}  # speaker name -> Gemini voice
SAMPLE_RATE = 24000  # Gemini tts output: 16-bit mono pcm at 24 kHz
TTS_CHUNK_CHARS = 3500  # tts requests are limited in length, so the script is voiced in pieces
SCRIPTS_DIR = Path(__file__).parents[2] / "scripts"  # generated scripts, never committed
RETRY_WAITS = (120, 240, 480, 960)  # seconds between 5 attempts, about 30 minutes in all
SERVER_ERRORS = (  # 5xx, such as gemini's 503 "high demand" or claude's 529 "overloaded"
    errors.ServerError,
    InternalServerError,
    anthropic.InternalServerError,
)
PROMPT_FILE = Path(__file__).parents[2] / "prompts" / "podcast.md"  # edit this file to change the episode style

for _name in ("pypdf", "fontTools"):  # pypdf floods the log with font warnings
    logging.getLogger(_name).setLevel(logging.ERROR)


def is_paused(directory: Path = PODCASTS_DIR) -> bool:
    """Checks for the `paused` directory that stops new episodes.

    Args:
        directory: The iCloud `Podcasts/` directory.

    Returns:
        True if `paused` exists inside it.
    """
    return (directory / "paused").is_dir()


def set_paused(paused: bool, directory: Path = PODCASTS_DIR) -> None:
    """Creates or removes the `paused` directory.

    Args:
        paused: True to pause, False to resume.
        directory: The iCloud `Podcasts/` directory.
    """
    flag = directory / "paused"
    if paused:
        flag.mkdir(parents=True, exist_ok=True)
    elif flag.is_dir():
        flag.rmdir()


def eligible(items: list[dict]) -> list[dict]:
    """Unread papers that haven't been podcasted or marked as lacking a PDF.

    Args:
        items: Zotero item dicts.

    Returns:
        The papers that may still be picked; articles never are.
    """
    skip = {"podcasted", "no-pdf"}
    papers, _ = split_kinds(to_read(items))
    return [i for i in papers if not skip & {t["tag"] for t in i["data"].get("tags", [])}]


def file_name(item: dict, today: date) -> str:
    """Builds `<YYYY-MM-DD> <first author> <year> - <title>.mp3`.

    Args:
        item: A Zotero item dict.
        today: The episode date.

    Returns:
        A file name safe on iCloud and macOS (no slashes or colons);
        articles have no first author, so their publication stands in.
    """
    data = item["data"]
    creators = data.get("creators") or []
    who = creators[0].get("lastName", "") if creators else data.get("publicationTitle", "")
    year = (data.get("date") or "")[:4]
    title = re.sub(r'[\\/:*?"<>|]', "", data["title"]).strip()[:120]
    return f"{today:%Y-%m-%d} {who} {year} - {title}.mp3"


def pdf_text(pdf: bytes) -> str:
    """Extracts the text of a PDF.

    Args:
        pdf: The PDF file's bytes.

    Returns:
        The text of every page, joined by newlines.
    """
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)


def get_text(data: dict) -> str | None:
    """Gets a paper's text from its PDF, trying publisher, arXiv, then Unpaywall.

    Args:
        data: The `data` dict of a Zotero item.

    Returns:
        Text, or None if no PDF could be had.
    """
    doi = data.get("DOI")
    aid = arxiv_id(data.get("url", ""))
    attempts = [
        lambda: doi and sources.publisher_pdf(doi),
        lambda: aid and sources.arxiv_pdf(aid),
        lambda: doi and sources.unpaywall_pdf(doi, env("UNPAYWALL_EMAIL")),
    ]
    for attempt in attempts:
        pdf = attempt()
        if pdf:
            return pdf_text(pdf)
    return None


def with_retry(call: Callable[[], T], waits: tuple[int, ...] = RETRY_WAITS) -> T:
    """Calls Claude or Gemini, retrying on server errors with a growing wait.

    Args:
        call: Function making one request.
        waits: Seconds to sleep before each retry; the call is tried
            `len(waits) + 1` times.

    Returns:
        Whatever `call` returns.

    Raises:
        errors.ServerError | InternalServerError | anthropic.InternalServerError:
            If the last attempt fails too.
    """
    for wait in waits:
        try:
            return call()
        except SERVER_ERRORS as error:
            print(f"server error ({error}), retrying in {wait} s")
            time.sleep(wait)
    return call()


def write_script(client: anthropic.Anthropic, data: dict, text: str) -> str:
    """Has Claude write the two-host script.

    Args:
        client: Claude client.
        data: The item's `data` dict.
        text: Paper text.

    Returns:
        The script, one `Alex:`/`Sam:` line per turn.

    Raises:
        RuntimeError: If Claude stops early (refusal or token limit), so a
            partial script is never saved and reused.
    """
    prompt = (
        PROMPT_FILE.read_text()
        .replace("{title}", data["title"])
        .replace("{text}", text[:200_000])  # replace, not format, so braces in the paper are safe
    )

    def ask() -> anthropic.types.Message:
        # streamed, since a long paper in and a long script out can outlast a plain request's timeout
        with client.messages.stream(
            model=CLAUDE_TEXT_MODEL, max_tokens=64000, messages=[{"role": "user", "content": prompt}]
        ) as stream:
            return stream.get_final_message()

    message = with_retry(ask)
    if message.stop_reason != "end_turn":
        raise RuntimeError(f"claude stopped early ({message.stop_reason}), no script saved")
    return "".join(block.text for block in message.content if block.type == "text").strip()


def _turns(script: str) -> list[tuple[str, str]]:
    """Splits a script into (speaker, text) turns, ignoring lines with no known speaker."""
    turns = []
    for line in script.splitlines():
        speaker, _, text = line.partition(":")
        if speaker.strip() in HOSTS and text.strip():
            turns.append((speaker.strip(), text.strip()))
    return turns


def _chunks(turns: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    pieces, current, size = [], [], 0
    for turn in turns:
        if current and size + len(turn[1]) > TTS_CHUNK_CHARS:
            pieces.append(current)
            current, size = [], 0
        current.append(turn)
        size += len(turn[1])
    return pieces + [current]


def synthesize(client: genai.Client, script: str) -> bytes:
    """Voices the script with Gemini multi-speaker text-to-speech.

    Uses the Interactions API, which the Gemini 3 TTS models require: each
    turn is sent as a text block tagged with its speaker.

    Args:
        client: Gemini client.
        script: Lines starting `Alex:` or `Sam:`.

    Returns:
        mp3 bytes (mono, 64 kbit/s).
    """
    speakers = [{"speaker": name, "voice": voice} for name, voice in HOSTS.items()]
    encoder = lameenc.Encoder()
    encoder.set_bit_rate(64)
    encoder.set_in_sample_rate(SAMPLE_RATE)
    encoder.set_channels(1)
    encoder.set_quality(2)
    mp3 = b""
    for piece in _chunks(_turns(script)):
        content = [
            {"type": "text", "text": text, "annotations": [{"type": "speech_metadata", "speaker": speaker}]}
            for speaker, text in piece
        ]
        interaction = with_retry(
            lambda: client.interactions.create(
                model=GEMINI_TTS_MODEL,
                input=[{"type": "user_input", "content": content}],
                response_format={"type": "audio", "mime_type": "audio/l16"},  # raw pcm, so chunks can be joined
                generation_config={"speech_config": {"speakers": speakers}},
            )
        )
        mp3 += encoder.encode(base64.b64decode(interaction.output_audio.data))
    return mp3 + encoder.flush()


def tag_mp3(path: Path, item: dict) -> None:
    """Writes title, author, DOI and Zotero link into the mp3.

    Args:
        path: The saved mp3.
        item: The Zotero item dict it was made from.
    """
    data = item["data"]
    creators = data.get("creators") or []
    link = f"zotero://select/library/items/{item['key']}"
    tags = ID3()
    tags.add(TIT2(encoding=3, text=data["title"]))
    if creators:
        tags.add(TPE1(encoding=3, text=creators[0].get("lastName", "")))
    tags.add(COMM(encoding=3, lang="eng", desc="", text=f"DOI: {data.get('DOI', '-')}\n{link}"))
    tags.add(WOAF(url=link))
    tags.save(path)


def upgrade_preprint(zotero: Zotero, item: dict) -> dict:
    """Replaces a preprint with its journal version in Zotero, if one exists.

    Args:
        zotero: Zotero client.
        item: A Zotero item dict.

    Returns:
        The updated item (now a `journalArticle` with a DOI), or the same
        item if it is not a preprint or has not been published.
    """
    data = item["data"]
    aid = arxiv_id(data.get("url", "")) if data["itemType"] == "preprint" else None
    doi = sources.published_doi(aid) if aid else None
    journal = sources.crossref(doi) if doi else None
    if journal is None:
        return item
    kept = {k: data[k] for k in ("tags", "collections") if k in data}
    saved = zotero.write([{"key": item["key"], "version": item["version"], **journal, **kept}])[0]
    return item if "failed" in saved else saved


def run(directory: Path = PODCASTS_DIR, only_key: str | None = None, pdf: Path | None = None) -> None:
    """Makes one episode, unless paused.

    Picks random eligible items (swapping a preprint for its journal
    version first, if published) until one yields text (items without one
    are tagged `no-pdf`), writes and voices the script, saves the mp3 and
    tags the item `podcasted`.

    Args:
        directory: The iCloud `Podcasts/` directory.
        only_key: Zotero item key to make the episode from, for testing; skips
            the random pick and the `to-read` and `podcasted` checks, but an
            article still yields no episode.
        pdf: A PDF the user downloaded, used instead of the source chain; needs
            `only_key` to say which item it belongs to.
    """
    if is_paused(directory):
        print("paused, nothing to do")
        return
    zotero = Zotero()
    items = zotero.items()
    pool = [i for i in split_kinds(items)[0] if i["key"] == only_key] if only_key else eligible(items)
    random.shuffle(pool)
    for item in pool:
        item = upgrade_preprint(zotero, item)
        text = pdf_text(pdf.read_bytes()) if pdf else get_text(item["data"])
        if text is None:
            zotero.add_tags(item, ["no-pdf"])
            continue
        name = file_name(item, date.today())
        script_file = SCRIPTS_DIR / name.replace(".mp3", ".txt")
        if not script_file.exists():  # a retry after a failed voicing reuses the script
            SCRIPTS_DIR.mkdir(exist_ok=True)
            claude = anthropic.Anthropic(api_key=env("ANTHROPIC_API_KEY"))
            script_file.write_text(write_script(claude, item["data"], text))
        script = script_file.read_text()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        gemini = genai.Client(api_key=env("GEMINI_API_KEY"), http_options={"api_version": "v1beta"})
        path.write_bytes(synthesize(gemini, script))
        tag_mp3(path, item)
        zotero.add_tags(item, ["podcasted"])
        print(f"saved {path}")
        return
    print("no eligible items left")
