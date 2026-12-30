"""CLI for the attachment-analysis & raw-data archive pipeline."""

import json
import os

import click

from . import apply as apply_mod
from . import collector, config, store


@click.group()
def cli():
    """WeCom attachment analysis & raw-data archive."""


@cli.command("collect")
@click.option("--decrypted-dir", default="./wxwork_decrypted", help="Host decrypted DB dir")
@click.option("--media-dir", default=lambda: os.path.expanduser("~/Documents/WXWork/Cache"),
              envvar="WECOM_MEDIA_ROOT", help="WeCom Cache dir (source of original attachments)")
@click.option("--media-archive-dir", default="./media_archive", help="reader's synced media archive")
@click.option("--archive-root", default=None, help=f"Archive root (default: {config.DEFAULT_ARCHIVE_ROOT})")
@click.option("--context-window", default=5, type=int, help="Messages before/after to capture")
@click.option("--max-records", default=None, type=int, help="Cap new records (for smoke test)")
def collect_cmd(decrypted_dir, media_dir, media_archive_dir, archive_root, context_window, max_records):
    """Phase 1: collect new attachments + context, dedup, write full & incremental sets."""
    result = collector.collect(
        decrypted_dir=decrypted_dir,
        media_dir=media_dir,
        media_archive_dir=media_archive_dir,
        archive_root=archive_root,
        context_window=context_window,
        max_records=max_records,
    )
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


@cli.command("apply")
@click.argument("analysis_file", type=click.Path(exists=True))
@click.option("--archive-root", default=None)
def apply_cmd(analysis_file, archive_root):
    """Phase 2: merge WorkBuddy analysis JSON into archived records."""
    result = apply_mod.apply_file(analysis_file, archive_root=archive_root)
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


@cli.command("status")
@click.option("--archive-root", default=None)
def status_cmd(archive_root):
    """Show archive sets, totals, and pending analysis batches."""
    root = os.path.abspath(archive_root or config.archive_root())
    click.echo(json.dumps(store.status(root), ensure_ascii=False, indent=2))


@cli.command("refresh-transcripts")
@click.option("--decrypted-dir", default="./wxwork_decrypted")
@click.option("--archive-root", default=None)
def refresh_cmd(decrypted_dir, archive_root):
    """Backfill WeCom built-in voice transcripts into archived records."""
    click.echo(json.dumps(collector.refresh_transcripts(decrypted_dir, archive_root),
                          ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cli()
