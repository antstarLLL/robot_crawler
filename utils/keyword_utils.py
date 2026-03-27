import re
from typing import Iterable, Optional


DOWNLOAD_KEYWORDS = [
    "download",
    "dataset",
    "datasets",
    "files",
    "access",
    "hugging face",
    "hf.co",
    "zenodo",
    "google drive",
    "drive.google",
    "kaggle",
    "get data",
    "get",
    "archive",
    "data",
]

MODAL_ACCEPT_KEYWORDS = [
    "i agree",
    "accept",
    "agree",
    "i consent",
    "submit",
    "continue",
    "confirm",
    "ok",
]

CAPTCHA_KEYWORDS = [
    "captcha",
    "recaptcha",
    "verify you are human",
    "are you human",
    "human verification",
    "verify",
]

FILE_EXTENSIONS = [
    ".zip",
    ".tar.gz",
    ".tgz",
    ".tar",
    ".gz",
    ".jsonl",
    ".json",
    ".h5",
    ".hdf5",
    ".pt",
    ".pth",
    ".npz",
    ".csv",
    ".parquet",
    ".ckpt",
    ".safetensors",
]

HOSTING_DOMAINS = [
    "huggingface.co",
    "hf.co",
    "zenodo.org",
    "drive.google.com",
    "docs.google.com",
    "kaggle.com",
    "github.com",
    "github.io",
]

_WS_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    text = text or ""
    text = _WS_RE.sub(" ", text).strip().lower()
    return text


def contains_any_keyword(text: str, keywords: Iterable[str]) -> bool:
    t = normalize_text(text)
    return any(normalize_text(k) in t for k in keywords if k)


def score_text_for_download(text: str, keywords: Iterable[str]) -> int:
    """
    Very lightweight heuristic:
    +2 for filename-like words (download/dataset/files/access)
    +1 for generic data words
    """
    t = normalize_text(text)
    score = 0
    for k in keywords:
        kk = normalize_text(k)
        if not kk:
            continue
        if kk in t:
            if kk in {"download", "dataset", "datasets", "files", "access", "archive"}:
                score += 2
            else:
                score += 1
    return score


def is_probably_captcha(text: str, extra: Optional[str] = None) -> bool:
    blob = normalize_text(text)
    if extra:
        blob += " " + normalize_text(extra)
    # Avoid too many false positives by requiring a stronger keyword.
    return any(normalize_text(k) in blob for k in ["captcha", "recaptcha", "human verification"])


def looks_like_direct_download_url(url: str) -> bool:
    u = (url or "").lower()
    if not u:
        return False
    # Common file extensions
    return any(u.endswith(ext) for ext in FILE_EXTENSIONS)


def looks_like_hosting_page_url(url: str) -> bool:
    u = (url or "").lower()
    if not u:
        return False
    return any(d in u for d in HOSTING_DOMAINS)


def score_hosting_url(url: str) -> int:
    """
    Prefer "final" hosting pages over generic org/user pages.
    Higher is better.
    """
    u = (url or "").strip()
    ul = u.lower()
    score = 0

    # Hugging Face: prefer datasets repo pages.
    if "huggingface.co" in ul or "hf.co" in ul:
        score += 10
        if "/datasets/" in ul:
            score += 30
        if "/models/" in ul:
            score += 15
        # Penalize generic org/user root.
        if ul.rstrip("/").count("/") <= 2 and "/datasets/" not in ul and "/models/" not in ul:
            score -= 20

    # Zenodo record pages are usually the target.
    if "zenodo.org" in ul:
        score += 10
        if "/record/" in ul or "/records/" in ul:
            score += 20

    # Google Drive: file/folder links are useful.
    if "drive.google.com" in ul or "docs.google.com" in ul:
        score += 8
        if "/file/" in ul or "/folders/" in ul:
            score += 10

    # Kaggle datasets
    if "kaggle.com" in ul:
        score += 8
        if "/datasets/" in ul:
            score += 12

    # Bonus for obvious dataset naming patterns.
    if "bones-studio/seed" in ul:
        score += 100

    return score


def is_generic_hosting_home(url: str) -> bool:
    """
    Detect generic hosting "home" pages that are usually not the final dataset.
    Example: https://huggingface.co/<org>
    """
    ul = (url or "").strip().lower()
    if "huggingface.co" in ul:
        # https://huggingface.co/<name> (no /datasets or /models)
        if "/datasets/" not in ul and "/models/" not in ul:
            # count path segments after domain
            try:
                path = ul.split("huggingface.co", 1)[1]
                path = path.split("?", 1)[0].split("#", 1)[0]
                parts = [p for p in path.split("/") if p]
                return len(parts) == 1
            except Exception:
                return False
    return False


def is_high_confidence_hosting_target(url: str) -> bool:
    """
    Hosting links we are confident are "final-ish" download pages.
    """
    ul = (url or "").strip().lower()
    if not ul:
        return False
    if "huggingface.co" in ul:
        return "/datasets/" in ul or "/models/" in ul
    if "zenodo.org" in ul:
        return "/record/" in ul or "/records/" in ul
    if "drive.google.com" in ul or "docs.google.com" in ul:
        return "/file/" in ul or "/folders/" in ul
    if "kaggle.com" in ul:
        return "/datasets/" in ul
    # GitHub org root is NOT high confidence
    if "github.com" in ul:
        return "/releases" in ul or "/archive" in ul
    return False


def find_best_matching_text(target_text: str, candidate_texts: Iterable[str]) -> Optional[str]:
    t = normalize_text(target_text)
    best = None
    best_score = -1
    for c in candidate_texts:
        s = score_text_for_download(c, DOWNLOAD_KEYWORDS)
        if s > best_score:
            best_score = s
            best = c
    return best

