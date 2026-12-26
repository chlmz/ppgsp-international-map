"""Reviews one pull request with the Claude API and writes the comment to post.

    review.py CHECKOUT BASE_SHA PR_JSON REQUEST_FILE OUTPUT_FILE

CHECKOUT is a clone at the pull request head. Its code is read as text and never run.
Claude gets no tools: one request goes out, one report comes back.

Data and media files are never sent, and media embedded in a text file is cut out of it. The review stops, and nothing is sent, if the pull
request adds or changes one, or if its diff, description or request matches a pattern for
participant data or credentials. A file that matches only outside the diff is left out.
The patterns cannot recognise a name or a clinical detail in free text.

assets.txt, next to this file, can list path patterns of images, audio and video that belong
to an app. Changing those does not stop the review. They are still never sent.
"""
import json
import os
import re
import secrets
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

MODEL = "claude-opus-5-6"
FALLBACK = "claude-opus-4-8"  # Used only if a safety classifier declines the request.
MAX_CHARS = 1_200_000  # About 400,000 tokens, or 1.6 USD of input at 4 USD per million.

DATA_FILE = re.compile(
    r"\.(csv|tsv|xlsx?|ods|dta|sav|sas7bdat|rds|rdata|parquet|feather|sqlite3?|db|jsonl|ipynb|smcl|"
    r"mp4|mov|avi|mkv|insv|lrv|wav|mp3|m4a|jpe?g|png|tiff?|heic|dng|pdf|docx?|zip|7z|"
    r"pem|key|pfx|p12|ppk)$|(^|/)\.env",
    re.I,
)
ASSET = re.compile(r"\.(mp4|mov|wav|mp3|m4a|jpe?g|png)$", re.I)
PATTERNS = {
    "CPF": re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"),
    "CNS": re.compile(r"(?<![\w.])(?:[12]\d{10}00[01]\d|[789]\d{14})(?!\w)"),
    "telefone": re.compile(r"\(\d{2}\)\s?9?\d{4}-\d{4}\b"),
    "credencial": re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY|sk-ant-[\w-]{10,}|github_pat_\w{20,}|"
        r"\bgh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
    ),
}
# The separators include line breaks, because JSON can put the value on the next line, and "+"
# and "-", which start a line of a diff.
PARTICIPANT = re.compile(
    r"(?i:participant\w*[\s\"':=_+\[-]{1,60}(?:ID)?)(\d{4,8})(?!\d)|(?<![A-Za-z0-9])(?:ID|id)[_-]?(\d{4,8})(?!\d)"
)
# A file written as base64, in one run or in lines, as in a data: URL of an HTML page.
EMBEDDED = re.compile(
    r"(?:[A-Za-z0-9+/_-]|\\/){1000,}+={0,2}|(?:^[^\w\n]{0,6}+[A-Za-z0-9+/]{60,}+[^\w\n]{0,8}+\n){12,}+", re.M
)
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")


class Stop(Exception):
    """The review cannot be done. The message is posted on the pull request."""


def is_placeholder(number):
    return int(number) < 1000 or len(set(number)) == 1


def find(text):
    found = {name for name, pattern in PATTERNS.items() if pattern.search(text)}
    if any(not is_placeholder(m[1] or m[2]) for m in PARTICIPANT.finditer(text)):
        found.add("ID de participante")
    return sorted(found)


def redact(text):
    for name, pattern in PATTERNS.items():
        text = pattern.sub(f"[{name}]", text)
    text = EMAIL.sub("[e-mail]", text)
    text = PARTICIPANT.sub("[ID de participante]", text)
    text = re.sub(r"(?<![\w.])\d{6}(?![\w.])", "[número]", text)
    # A mention must not notify anyone or start another bot, and an image could carry
    # private code to another server when GitHub shows the comment.
    text = text.replace("@", "@\u200b").replace("![", "!\u200b[")
    return re.sub(r"<(?=\s*/?\s*(?:img|picture|source|video|audio|svg)\b)", "<\u200b", text, flags=re.I)


def cut_embedded(text):
    # The line breaks stay, so that the line numbers sent are those of the file.
    return EMBEDDED.sub(lambda m: "[embedded file left out]" + "\n" * m[0].count("\n"), text)


def git(repo, *args):
    run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)
    return run.stdout.decode("utf-8", errors="replace")


def read_text(path):
    """The text that would be sent, or None for links, submodules and binary files."""
    if path.is_symlink() or not path.is_file():
        return None
    raw = path.read_bytes()
    return None if b"\0" in raw else raw.decode("utf-8", errors="replace")


def build(repo, base, pr, request, assets=()):
    """Returns the text for Claude. Raises Stop if it must not be sent."""
    fields = git(repo, "diff", "--name-status", "--no-renames", "-z", f"{base}...HEAD").split("\0")
    changed = dict(zip(fields[1::2], fields[0::2]))
    data = [name for name in changed if DATA_FILE.search(name)]
    problems = [
        (str(PurePosixPath(name).with_name("*" + PurePosixPath(name).suffix)), "arquivo de dados ou mídia")
        for name in data
        if changed[name] != "D"
        and not (ASSET.search(name) and any(fnmatchcase(name, pattern) for pattern in assets))
    ]

    # Data files are left out of the diff. A deleted one is only counted.
    paths = [f":(top,exclude,literal){name}" for name in data]
    diff = cut_embedded(
        git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", f"{base}...HEAD", "--", ":/", *paths)
    )

    files, unreadable = {}, 0
    for name in filter(None, git(repo, "ls-files", "-z").split("\0")):
        text = None if DATA_FILE.search(name) else read_text(repo / name)
        if text is None:
            unreadable += 1
        else:
            files[name] = cut_embedded(text)

    # The tag is random, so text in the pull request cannot close it.
    tag = f"material-{secrets.token_hex(8)}"

    def block(kind, text, name=""):
        return f"<{tag} kind={json.dumps(kind)} name={json.dumps(name, ensure_ascii=False)}>\n{text}\n</{tag}>"

    about = f"{pr.get('title') or ''}\n\n{pr.get('body') or ''}"
    parts = [
        f"Review this pull request. Each piece of material is inside a <{tag}> tag.",
        block("request", request),
        block("pull request text", about),
        block("diff", diff),
    ]
    room = MAX_CHARS - sum(map(len, parts))
    if room < 0:
        raise Stop("A alteração é grande demais para uma única revisão. Divida-a em PRs menores.")

    risky = {name for name, text in files.items() if find(f"{name}\n{text}")}
    for label, text in (("o comentário", request), ("o título ou a descrição do PR", about)):
        problems += [(label, kind) for kind in find(text)]
    if kinds := find(diff):
        where = [name for name in sorted(risky) if name in changed] or ["uma linha do diff"]
        problems += [(name, " ou ".join(kinds)) for name in where]
    if problems:
        listed = "\n".join(f"- {kind}: {redact(label)}" for label, kind in problems[:20])
        raise Stop(
            "Encontrei algo que parece um dado de participante, uma credencial ou um arquivo de dados. "
            f"**Nada foi enviado ao Claude.**\n\n{listed}\n\nRetire-o do PR e peça a revisão novamente."
        )

    # Changed files go first, so that a large repository drops context and not the change.
    omitted = []
    for name in sorted(files.keys() - risky, key=lambda n: (n not in changed, n)):
        if name in changed:
            text = "\n".join(f"{n}\t{line}" for n, line in enumerate(files[name].splitlines(), 1))
            part = block("changed file at the PR head, with line numbers", text, name)
        else:
            part = block("unchanged file, for context", files[name], name)
        if len(part) > room:
            omitted.append(name)
            continue
        room -= len(part)
        parts.append(part)

    named = omitted[:200]
    parts.append(
        f"Left out: {unreadable} data, media, binary or linked file(s), "
        f"{len(risky)} file(s) that may hold identifiers outside the diff, and {len(omitted)} file(s) for size: "
        f"{json.dumps(named, ensure_ascii=False)}{' and more' if len(omitted) > len(named) else ''}.\n"
        "Write the report now, following the review rules."
    )
    return "\n\n".join(parts)


def ask(rules, material):
    import anthropic  # Only this function needs the SDK.

    # A key for the whole organization must name the workspace on each request.
    workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
    headers = {"anthropic-workspace-id": workspace} if workspace else None
    client = anthropic.Anthropic(timeout=1200.0, max_retries=2, default_headers=headers)
    try:
        with client.beta.messages.stream(
            model=MODEL,
            max_tokens=64000,
            output_config={"effort": "high"},
            system=rules,
            messages=[{"role": "user", "content": material}],
            betas=["server-side-fallback-2026-07-01"],
            fallbacks=[{"model": FALLBACK}],
        ) as stream:
            return stream.get_final_message()
    except anthropic.AuthenticationError:
        raise Stop("A chave guardada em `ANTHROPIC_API_KEY` não é válida ou foi revogada.") from None
    except anthropic.RateLimitError:
        raise Stop(
            "A organização do Claude Console atingiu o limite de uso. Espere alguns minutos e peça novamente. "
            "Se isso se repetir, confira os limites em https://platform.claude.com/settings/limits."
        ) from None
    except anthropic.APIStatusError as error:
        if error.status_code == 402:
            raise Stop("Não há mais créditos de API na organização do Claude Console. A revisão não foi feita.") from None
        raise Stop(f"A API do Claude respondeu com um erro ({error.status_code}): {redact(error.message)[:500]}") from None
    except anthropic.APIConnectionError:
        raise Stop("Não foi possível conectar à API do Claude. Tente novamente.") from None


def report(message):
    text = "".join(block.text for block in message.content if block.type == "text").strip()
    if message.stop_reason == "refusal":
        raise Stop("Um filtro de segurança do Claude recusou esta revisão.")
    if not text:
        raise Stop("O Claude terminou sem escrever um relatório. Tente novamente.")
    text = redact(text)
    if len(text) > 60000 or message.stop_reason != "end_turn":
        text = text[:60000] + "\n\n**[Relatório incompleto: foi cortado pelo tamanho.]**"
    return text


def main(repo, base, pr_file, request_file, output, key):
    rules = Path(__file__).with_name("REVIEW.md").read_text(encoding="utf-8")
    pr = json.loads(Path(pr_file).read_text(encoding="utf-8"))
    request = Path(request_file).read_text(encoding="utf-8")
    listed = Path(__file__).with_name("assets.txt")
    assets = listed.read_text(encoding="utf-8").split() if listed.exists() else []
    try:
        if not key:
            raise Stop("Falta o segredo `ANTHROPIC_API_KEY` em Settings → Secrets and variables → Actions.")
        message = ask(rules, build(Path(repo), base, pr, request, assets))
        usage = message.usage
        print(f"model={message.model} input={usage.input_tokens} output={usage.output_tokens}")
        body = f"## Revisão do Claude\n\n{report(message)}\n\n---\n{message.model} · "
        code = 0
    except Stop as stop:
        body = f"## Revisão do Claude: não foi feita\n\n{stop}\n\n---\n"
        code = 1
    body += f"commit `{pr['head']['sha'][:12]}` · apenas orientativa, não aprova nem integra"
    Path(output).write_text(body, encoding="utf-8")
    return code


if __name__ == "__main__":
    if len(sys.argv) != 6:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:], os.environ.get("ANTHROPIC_API_KEY", "").strip()))
