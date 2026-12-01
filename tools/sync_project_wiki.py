"""Publish selected, versioned Markdown to the current project's GitHub Wiki."""

import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import tempfile
from urllib.parse import quote, unquote, urlsplit


PAGE_NAME = re.compile(r"[A-Za-z0-9_-]+\.md")
INLINE_LINK = re.compile(r"(!?)\[([^\]\n]*)\]\(([^\s)]+)([^)\n]*)\)")
REFERENCE_LINK = re.compile(r"^(\s*\[[^\]\n]+\]:\s*)(\S+)")
CODE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def source_pages(root: Path, source_dir: str, explicit_pages: str) -> dict[str, str]:
    """Return a map from repository paths to Wiki filenames."""
    if source_dir:
        selected = {
            path.relative_to(root).as_posix(): path.name
            for path in sorted((root / source_dir).glob("*.md"))
        }
    else:
        selected = json.loads(explicit_pages)

    if not isinstance(selected, dict) or not all(
        isinstance(source, str) and isinstance(destination, str)
        for source, destination in selected.items()
    ):
        raise ValueError("The Wiki source map must contain string paths and page names.")
    if "Home.md" not in selected.values() or len(set(selected.values())) != len(selected):
        raise ValueError("Wiki sources must provide one Home.md and unique page names.")
    for source, destination in selected.items():
        path = root / source
        if (
            not path.resolve().is_relative_to(root.resolve())
            or path.is_symlink()
            or not path.is_file()
            or not PAGE_NAME.fullmatch(destination)
        ):
            raise ValueError(f"Invalid Wiki source or page name: {source} → {destination}")
    return selected


def render_page(root: Path, source: str, pages: dict[str, str], repo: str, branch: str) -> str:
    """Resolve Wiki page links and keep other local references in the source repository."""
    origin = f"https://github.com/{repo}"
    parent = str(PurePosixPath(source).parent)

    def resolve(target: str, image: bool = False) -> str:
        """Translate a project-relative Markdown destination into its public URL."""
        parsed = urlsplit(target)
        if parsed.netloc or parsed.scheme or not parsed.path:
            if repo == "PonomarevRA/small-yuki" and branch == "master":
                return re.sub(r"^(" + re.escape(origin) + r"/(?:blob|tree|raw)/)main/", r"\g<1>master/", target)
            return target

        path = posixpath.normpath(posixpath.join(parent, unquote(parsed.path)))
        if path == ".." or path.startswith(("../", "/")):
            return target
        wiki_name = pages.get(path) or pages.get(f"{path}.md")
        if wiki_name and not image:
            url = f"{origin}/wiki/{quote(wiki_name.removesuffix('.md'))}"
        else:
            route = "raw" if image else "blob"
            if not image and (root / path).is_dir():
                route = "tree"
            url = f"{origin}/{route}/{quote(branch, safe='')}/{quote(path)}"
        if parsed.query:
            url += "?" + parsed.query
        if parsed.fragment:
            url += "#" + parsed.fragment
        return url

    fence = ""
    output = []
    for line in (root / source).read_text(encoding="utf-8").splitlines(keepends=True):
        marker = CODE_FENCE.match(line)
        if marker:
            token = marker[1]
            if not fence:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not line[marker.end():].strip():
                fence = ""
        elif not fence:
            line = INLINE_LINK.sub(
                lambda match: (
                    f"{match[1]}[{match[2]}]"
                    f"({resolve(match[3], image=bool(match[1]))}{match[4]})"
                ),
                line,
            )
            line = REFERENCE_LINK.sub(lambda match: match[1] + resolve(match[2]), line)
        output.append(line)
    return "".join(output)


def git(checkout: Path, env: dict[str, str], *args: str) -> str:
    """Run Git without printing credential-bearing diagnostic output."""
    result = subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=checkout,
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Git Wiki {args[0]} failed. Check wiki initialization and write access.")
    return result.stdout.strip()


def update_checkout(checkout: Path, pages: dict[str, str], env: dict[str, str]) -> bool:
    """Stage only selected pages and report whether their content changed."""
    for filename, contents in pages.items():
        destination = checkout / filename
        if destination.is_symlink() or (destination.exists() and not destination.is_file()):
            raise ValueError(f"Invalid Wiki destination: {filename}")
        destination.write_text(contents, encoding="utf-8")
    git(checkout, env, "add", "--", *pages)
    return bool(git(checkout, env, "diff", "--cached", "--name-only"))


def main() -> None:
    """Read the trusted checkout, prepare the Wiki commit, and push without force."""
    root = Path.cwd().resolve()
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["GITHUB_REF_NAME"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid GitHub repository name.")
    if not os.environ.get("WIKI_TOKEN"):
        raise RuntimeError("Configure WIKI_TOKEN with write access to this project's Wiki.")

    sources = source_pages(root, os.getenv("WIKI_SOURCE_DIR", ""), os.getenv("WIKI_PAGES", "{}"))
    rendered = {}
    for source, filename in sources.items():
        rendered[filename] = render_page(root, source, sources, repo, branch)

    with tempfile.TemporaryDirectory(prefix="github-wiki-") as directory:
        temporary = Path(directory)
        askpass = temporary / "askpass"
        askpass.write_text(
            '#!/bin/sh\ncase "$1" in *Username*) echo x-access-token;; *) printf "%s\\n" "$WIKI_TOKEN";; esac\n',
            encoding="utf-8",
        )
        askpass.chmod(0o700)
        env = os.environ.copy()
        env.update(GIT_ASKPASS=str(askpass), GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        checkout = temporary / "wiki"
        git(temporary, env, "clone", "--", f"https://github.com/{repo}.wiki.git", str(checkout))
        if not update_checkout(checkout, rendered, env):
            print("Wiki already matches the source documentation.")
            return
        git(
            checkout, env, "-c", "user.name=github-actions[bot]",
            "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", f"Sync Wiki from {os.environ['GITHUB_SHA'][:12]}",
        )
        git(checkout, env, "push", "origin", "HEAD")
        print(f"Updated the Wiki from {len(rendered)} source pages.")


if __name__ == "__main__":
    main()
