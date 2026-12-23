"""Small, configurable incremental backup workflow, separate from the main CLI."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import re
import json
import tomllib

import httpx
import typer
from rich.console import Console

from .exporter import ExportError, export_post

app = typer.Typer(add_completion=False)
console = Console()
FIELDS = "id,title,status,published_at,url,slug,html,updated_at,feature_image,feature_image_alt,feature_image_caption"


def load_config(path: Path) -> dict[str, Path]:
    with path.expanduser().open("rb") as stream:
        config = tomllib.load(stream)
    tags = config.get("tags")
    if not isinstance(tags, dict) or not tags:
        raise ValueError("Configure at least one [tags.<slug>] table")
    root = config.get("backup_root")

    def directory(value: object) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Backup directories must be nonempty strings")
        result = Path(value).expanduser()
        return result if result.is_absolute() else path.expanduser().absolute().parent / result

    destinations = {}
    for tag, options in tags.items():
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", tag):
            raise ValueError(f"Invalid tag slug: {tag}")
        if not isinstance(options, dict):
            raise ValueError(f"tags.{tag} must be a table")
        if "directory" in options:
            destinations[tag] = directory(options["directory"])
        elif root is not None:
            destinations[tag] = directory(root) / tag
        else:
            raise ValueError(f"Set backup_root or tags.{tag}.directory")
    resolved = [value.resolve() for value in destinations.values()]
    for index, destination in enumerate(resolved):
        if any(destination == other or destination in other.parents or other in destination.parents
               for other in resolved[:index]):
            raise ValueError("Tag backup directories must not overlap")
    return destinations


def latest_day(destination: Path) -> date | None:
    """Only completed export folders count; use publication dates, never mtimes."""
    days = []
    for markdown in destination.glob("[0-9][0-9][0-9][0-9]/*/post.md"):
        publication = None
        lines = markdown.read_text(encoding="utf-8").splitlines()
        if lines and lines[0] == "---":
            for line in lines[1:]:
                if line == "---":
                    break
                if line.startswith("published: "):
                    publication = json.loads(line.removeprefix("published: "))
                    break
        if not isinstance(publication, str):
            raise ValueError(f"Missing publication metadata: {markdown}")
        days.append(date.fromisoformat(publication[:10]))
    return max(days, default=None)


def backup_tag(tag: str, destination: Path, ghost, client: httpx.Client) -> int:
    start = latest_day(destination)
    filter_ = f"status:published+tag:{tag}"
    if start:
        filter_ += f"+published_at:>='{start.isoformat()}'"
    exported = 0
    page = 1
    while True:
        posts = ghost.list_posts(limit=100, page=page, fields=FIELDS,
                                 filter_=filter_, order="published_at asc,id asc")
        for post in posts:
            if not post.published_at:
                raise ValueError(f"Post {post.id} has no publication date")
            year = str(date.fromisoformat(post.published_at[:10]).year)
            # Stop at the first error: later successes must never hide a failed post.
            result = export_post(post, destination / year, client)
            console.print(f"Exported {tag}: {result.path}")
            exported += 1
        if len(posts) < 100:
            return exported
        page += 1


@app.command()
def backup(
    tag: str | None = typer.Argument(None, help="Configured tag slug to back up."),
    all_tags: bool = typer.Option(False, "--all", help="Back up every configured tag."),
    config: Path = typer.Option(Path("~/.glamtool-backup"), "--config", help="TOML configuration file."),
):
    """Back up published Ghost posts into configured tag/year directories."""
    if (tag is None) == (not all_tags):
        raise typer.BadParameter("Supply either a tag or --all")
    try:
        destinations = load_config(config)
        if tag is not None and tag not in destinations:
            raise ValueError(f"Tag is not configured: {tag}")
        # Load credentials only when actually backing up, so --help needs no secrets.
        from .config import settings
        from .ghost import GhostContentClient
        ghost = GhostContentClient(settings.ghost_url, settings.ghost_content_key)
        failed = False
        with httpx.Client(timeout=20.0, follow_redirects=True, base_url=settings.ghost_url) as client:
            for slug in destinations if all_tags else [tag]:
                try:
                    count = backup_tag(slug, destinations[slug], ghost, client)
                    console.print(f"{slug}: exported {count} post(s).")
                except (ExportError, ValueError, OSError, httpx.HTTPError) as exc:
                    failed = True
                    console.print(f"[red]{slug}: backup stopped:[/red] {exc}")
        if failed:
            raise typer.Exit(1)
    except (ValueError, OSError, httpx.HTTPError) as exc:
        console.print(f"[red]Could not back up posts:[/red] {exc}")
        raise typer.Exit(1)


def main():
    app()
