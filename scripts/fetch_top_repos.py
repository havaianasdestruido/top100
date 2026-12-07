#!/usr/bin/env python3
"""
Fetch the top 100 GitHub repositories for one or more programming languages
using the GitHub Search API, and write:

  data/JSONL/<language>.jsonl   -> one JSON object per line: the FULL raw
                                    repository object exactly as returned by
                                    the GitHub Search API. No fields are
                                    dropped, renamed, or reshaped.

  data/TOP_<LANGUAGE>_100.md    -> a human-readable Markdown table summary
                                    (rank, name, stars, forks, issues,
                                    license, last push, description).

Why this is lightweight on API calls
-------------------------------------
GitHub's Search API returns up to 100 items per page. Requesting
per_page=100 on GET /search/repositories therefore gets the "top 100
repos by stars" for a language in exactly ONE request. So:

    total API calls (happy path) == number of languages requested

No per-repo follow-up calls are made (that would be +100 calls/language).
The raw search result item already includes almost everything GitHub
returns for a repo (owner, license, topics, stats, timestamps, etc.), which
satisfies "all information GitHub returns" without the extra cost. If you
ever need the handful of fields that only the single-repo endpoint returns
(e.g. subscribers_count, network_count, parent/source for forks), see the
ENRICH_WITH_REPO_DETAILS flag below -- it's off by default because it
multiplies API usage by ~100x.

Rate limits handled
--------------------
- Authenticated (GITHUB_TOKEN in Actions): 30 requests/min for Search API.
- The script backs off on 403/429 responses using Retry-After /
  X-RateLimit-Reset headers, and adds a small pause between languages.
"""

import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from urllib import request, error

API_URL = "https://api.github.com/search/repositories"
PER_PAGE = 100  # GitHub's max per page -> "top 100" in a single call

# The canonical language list. Used whenever the LANGUAGES environment
# variable is empty, so that scheduled runs refresh *every* language
# instead of silently falling back to a short list.
DEFAULT_LANGUAGES = [
    # Mainstream languages
    "TypeScript", "Python", "JavaScript", "Java", "C#", "C++", "PHP",
    "Shell", "C", "Go", "Rust", "Ruby", "Kotlin", "Swift", "Dart",
    "HTML", "CSS", "SQL", "Scala", "Lua", "Groovy", "Objective-C",
    "Perl", "Haskell", "Assembly", "R", "Julia", "Elixir",
    "PowerShell", "Nix", "Zig", "Clojure", "Erlang", "OCaml",
    "Solidity", "Fortran", "Vim script", "F#", "Ada", "COBOL",
    "Crystal", "MATLAB", "Nim", "Prolog", "Scheme", "Common Lisp",

    # Additional programming languages
    "BASIC", "Visual Basic .NET", "ActionScript", "Pascal", "D",
    "Smalltalk", "Tcl", "Awk", "REXX", "PL/I", "J", "APL",
    "Factor", "Forth", "V", "Odin", "Mojo", "Gleam", "Ballerina",
    "Eiffel", "Modula-2", "Verilog", "VHDL", "SystemVerilog",
    "OpenCL", "Cuda", "GLSL", "HLSL", "WGSL", "WebAssembly",
    "Batchfile", "VBScript", "Gosu", "Xtend", "GDScript",
    "AngelScript", "Squirrel", "AutoHotkey", "AutoIt", "Q#",

    # Query, markup, and configuration languages
    "GraphQL", "SPARQL", "Cypher", "XQuery", "Jsonnet", "HCL",
    "PureScript",

    # Additional languages supported by GitHub Linguist
    "Apex", "AppleScript", "Astro", "Brainfuck", "CoffeeScript",
    "Dockerfile", "Emacs Lisp",
]

# Set to True to additionally call GET /repos/{owner}/{repo} for every
# result, which returns a few extra fields the search endpoint omits.
# WARNING: this turns 1 call/language into ~101 calls/language.
ENRICH_WITH_REPO_DETAILS = False

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
JSONL_DIR = DATA_DIR / "JSONL"


def get_token():
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")


def api_request(url, token):
    req = request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "top-repos-workflow")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    return req


def build_search_request(language, token):
    query = f"language:{language}"
    url = (
        f"{API_URL}?q={urllib.parse.quote(query)}"
        f"&sort=stars&order=desc&per_page={PER_PAGE}&page=1"
    )
    return api_request(url, token)


def fetch_with_retry(req, max_retries=5):
    for attempt in range(1, max_retries + 1):
        try:
            with request.urlopen(req) as resp:
                remaining = resp.headers.get("X-RateLimit-Remaining")
                reset = resp.headers.get("X-RateLimit-Reset")
                body = json.loads(resp.read().decode("utf-8"))
                return body, remaining, reset
        except error.HTTPError as e:
            if e.code in (403, 429):
                retry_after = e.headers.get("Retry-After")
                reset = e.headers.get("X-RateLimit-Reset")
                if retry_after:
                    wait = int(retry_after) + 1
                elif reset:
                    wait = max(int(reset) - int(time.time()), 1) + 1
                else:
                    wait = 30 * attempt
                print(
                    f"  Rate limited (attempt {attempt}/{max_retries}). "
                    f"Sleeping {wait}s...",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            raise
    raise RuntimeError("Exceeded max retries due to rate limiting.")


def enrich_repo(repo, token):
    """Optional: fetch the single-repo endpoint for a few extra fields."""
    full_name = repo.get("full_name")
    if not full_name:
        return repo
    url = f"https://api.github.com/repos/{full_name}"
    req = api_request(url, token)
    try:
        details, _, _ = fetch_with_retry(req, max_retries=3)
        merged = dict(repo)
        merged.update(details)
        return merged
    except error.HTTPError:
        return repo


def file_stem(language):
    """The filename stem for a language.

    GitHub language names are mostly safe on disk, but a few contain a path
    separator: "PL/I" would turn data/JSONL/pl/i.jsonl into a missing
    subdirectory and crash the run. Separators become dashes, so PL/I is
    stored as pl-i.jsonl. Everything else keeps its natural lowercase name
    (c#.jsonl, c++.jsonl, "vim script".jsonl), which is what the site builder,
    the download URLs and the committed data already use.
    """
    stem = language.strip().lower()
    for ch in ("/", "\\"):
        stem = stem.replace(ch, "-")
    if stem in ("", ".", ".."):
        raise ValueError(f"Unusable language name: {language!r}")
    return stem


def write_jsonl(language, items):
    JSONL_DIR.mkdir(parents=True, exist_ok=True)
    path = JSONL_DIR / f"{file_stem(language)}.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for repo in items:
            f.write(json.dumps(repo, ensure_ascii=False))
            f.write("\n")
    return path


def md_escape(text):
    if text is None:
        return ""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def write_markdown(language, items, total_count):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / f"TOP_{file_stem(language).upper()}_100.md"
    lines = []
    lines.append(f"# Top {len(items)} {language} repositories on GitHub\n")
    lines.append(
        f"Ranked by stars. GitHub reports **{total_count:,}** total "
        f"repositories matching `language:{language}`. "
        f"Generated automatically by the `top-repos` workflow.\n"
    )
    lines.append(
        "| # | Repository | ⭐ Stars | 🍴 Forks | 🐛 Open Issues | "
        "License | Last Push | Description |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for i, repo in enumerate(items, start=1):
        name = md_escape(repo.get("full_name"))
        html_url = repo.get("html_url", "")
        stars = repo.get("stargazers_count", 0)
        forks = repo.get("forks_count", 0)
        issues = repo.get("open_issues_count", 0)
        license_obj = repo.get("license") or {}
        license_name = md_escape(
            license_obj.get("spdx_id") or license_obj.get("name") or "—"
        )
        pushed_at = md_escape((repo.get("pushed_at") or "")[:10])
        desc = md_escape(repo.get("description") or "")
        if len(desc) > 120:
            desc = desc[:117] + "..."
        lines.append(
            f"| {i} | [{name}]({html_url}) | {stars:,} | {forks:,} | "
            f"{issues:,} | {license_name} | {pushed_at} | {desc} |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_lists_md():
    """Write LISTS.md at the repo root, linking to every markdown file
    under data/ (and only markdown files -- the JSONL data is excluded)."""
    md_files = sorted(
        p for p in DATA_DIR.glob("*.md") if p.name != "LISTS.md"
    )
    lines = ["# Data Index\n", "Markdown files available under `data/`:\n"]
    if md_files:
        for p in md_files:
            title = p.stem.replace("_", " ").title()
            rel = p.relative_to(ROOT).as_posix()
            # Encode spaces and URL-significant characters such as '#' in Markdown
            # destinations so filenames remain valid links in rendered indexes.
            destination = urllib.parse.quote(rel, safe="/")
            lines.append(f"- [{title}]({destination})")
    else:
        lines.append("_No markdown files found in `data/` yet._")
    path = ROOT / "LISTS.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  -> {path.relative_to(ROOT)} ({len(md_files)} markdown file(s))")
    return path


def fetch_language(language, token):
    print(f"Fetching top {PER_PAGE} '{language}' repos...")
    req = build_search_request(language, token)
    body, remaining, reset = fetch_with_retry(req)
    items = body.get("items", [])
    total_count = body.get("total_count", 0)
    incomplete = body.get("incomplete_results", False)

    if ENRICH_WITH_REPO_DETAILS:
        enriched = []
        for repo in items:
            enriched.append(enrich_repo(repo, token))
            time.sleep(1)  # stay well under the core API's rate limit
        items = enriched

    # GitHub Search returns nothing for a handful of Linguist languages that
    # have no indexed repositories (OpenCL currently reports 0). There is no
    # "top 100" to publish for those, and an empty JSONL file would fail the
    # site build, so skip them and leave any previous data in place.
    if not items:
        print(
            f"  -> 0 repos | total_count={total_count}: nothing to publish, skipping.",
            file=sys.stderr,
        )
        return remaining, reset

    items.sort(key=lambda repo: repo.get("stargazers_count") or 0, reverse=True)
    jsonl_path = write_jsonl(language, items)
    md_path = write_markdown(language, items, total_count)

    print(
        f"  -> {len(items)} repos | total_count={total_count} "
        f"incomplete_results={incomplete} | rate_remaining={remaining}"
    )
    print(f"  -> {jsonl_path.relative_to(ROOT)}")
    print(f"  -> {md_path.relative_to(ROOT)}")
    return remaining, reset


def write_meta(items_by_language):
    """Write data/meta.json describing this run: when it happened, how many
    records were produced, and the newest repository update GitHub reported.
    The site builder uses this to stamp every page with a real refresh date."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    all_items = [r for items in items_by_language.values() for r in items]
    data_as_of = max(
        (r.get("updated_at") or r.get("pushed_at") or "" for r in all_items),
        default="",
    )
    meta = {
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_as_of": data_as_of,
        "languages": sorted(items_by_language),
        "records": len(all_items),
    }
    path = DATA_DIR / "meta.json"
    path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return path


def main():
    languages_env = os.environ.get("LANGUAGES", "")
    languages = [l.strip() for l in languages_env.split(",") if l.strip()]
    if not languages:
        # Fall back to the canonical list so scheduled runs cover everything.
        languages = list(DEFAULT_LANGUAGES)
        print(
            "No LANGUAGES env var set; using the default list of "
            f"{len(languages)} languages."
        )

    token = get_token()
    if not token:
        print(
            "Warning: no GH_TOKEN/GITHUB_TOKEN found; using unauthenticated "
            "requests (10 req/min search limit).",
            file=sys.stderr,
        )

    items_by_language = {}
    failed = []
    for idx, lang in enumerate(languages):
        try:
            remaining, reset = fetch_language(lang, token)
        except Exception as exc:  # keep going: one bad language must not abort the run
            failed.append((lang, exc))
            print(f"  !! {lang}: {type(exc).__name__}: {exc}", file=sys.stderr)
            remaining, reset = None, None
        else:
            items_by_language[file_stem(lang)] = read_jsonl(lang)
        is_last = idx == len(languages) - 1
        if is_last:
            continue
        if remaining is not None and remaining.isdigit() and int(remaining) <= 1:
            wait = max(int(reset) - int(time.time()), 1) + 1 if reset else 60
            print(f"Low on search rate limit, sleeping {wait}s before next language...")
            time.sleep(wait)
        else:
            # Search API allows 30 req/min authenticated; small buffer.
            time.sleep(2)

    write_lists_md()
    meta_path = write_meta(items_by_language)
    print(f"  -> {meta_path.relative_to(ROOT)}")

    if failed:
        names = ", ".join(lang for lang, _ in failed)
        print(
            f"Warning: {len(failed)} language(s) failed and were skipped: {names}",
            file=sys.stderr,
        )
        # Only fail the job when nothing at all came back, so a single
        # upstream hiccup cannot leave the site unpublished.
        if not items_by_language:
            raise SystemExit(1)


def read_jsonl(language):
    """Read back the JSONL we just wrote (used for the run summary)."""
    path = JSONL_DIR / f"{file_stem(language)}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


if __name__ == "__main__":
    main()
