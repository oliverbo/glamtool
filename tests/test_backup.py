from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from glamtool import backup
from glamtool.exporter import ExportError
from glamtool.ghost import GhostPost


def post(day):
    return GhostPost(str(day), 'Title', 'published', f'2026-01-{day:02}T10:00:00Z',
                     'https://example.com/post', None, 'title', '<p>Hello</p>')


def test_config_paths(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    config = tmp_path / 'config'
    config.write_text('backup_root = "~/backups"\n[tags.song-pick]\n'
                      '[tags.review]\ndirectory = "reviews"\n')
    assert backup.load_config(config) == {
        'song-pick': tmp_path / 'backups/song-pick', 'review': tmp_path / 'reviews'}


@pytest.mark.parametrize('text', [
    '', '[tags.song-pick]', 'backup_root = "backups"\n[tags."../escape"]',
    '[tags.a]\ndirectory = "same"\n[tags.b]\ndirectory = "same/nested"',
    '[tags.a]\ndirectory = 42',
])
def test_invalid_config(tmp_path, text):
    config = tmp_path / 'config'
    config.write_text(text)
    with pytest.raises(ValueError):
        backup.load_config(config)


def test_export_routes_and_resumes_inclusively(tmp_path):
    calls = []
    def list_posts(**kwargs):
        calls.append(kwargs)
        return [post(1), replace(post(2), published_at='2027-01-02T10:00:00Z')]
    ghost = SimpleNamespace(list_posts=list_posts)
    with httpx.Client() as client:
        assert backup.backup_tag('song-pick', tmp_path, ghost, client) == 2
        assert (tmp_path / '2026/2026-01-01-title/post.md').exists()
        assert (tmp_path / '2027/2027-01-02-title/post.md').exists()
        assert backup.latest_day(tmp_path) == date(2027, 1, 2)
        backup.backup_tag('song-pick', tmp_path, ghost, client)
    assert calls[0]['filter_'] == 'status:published+tag:song-pick'
    assert calls[1]['filter_'].endswith("published_at:>='2027-01-02'")


def test_failure_stops_before_later_posts_and_retry_keeps_boundary(tmp_path, monkeypatch):
    ghost = SimpleNamespace(list_posts=lambda **kwargs: [post(1), post(2), post(3)])
    real_export = backup.export_post
    seen = []
    def export(item, destination, client):
        seen.append(item.id)
        if item.id == '2':
            raise ExportError('image failed')
        return real_export(item, destination, client)
    monkeypatch.setattr(backup, 'export_post', export)
    with httpx.Client() as client, pytest.raises(ExportError):
        backup.backup_tag('song-pick', tmp_path, ghost, client)
    assert seen == ['1', '2']
    assert backup.latest_day(tmp_path) == date(2026, 1, 1)


def test_pagination_has_no_default_count_limit(tmp_path, monkeypatch):
    pages = []
    def list_posts(**kwargs):
        pages.append(kwargs['page'])
        return [post(1)] * 100 if kwargs['page'] == 1 else [post(2)]
    monkeypatch.setattr(backup, 'export_post', lambda *args: SimpleNamespace(path=tmp_path))
    assert backup.backup_tag('song-pick', tmp_path, SimpleNamespace(list_posts=list_posts), None) == 101
    assert pages == [1, 2]


def test_help_and_argument_validation():
    runner = CliRunner()
    assert runner.invoke(backup.app, ['--help']).exit_code == 0
    assert runner.invoke(backup.app, []).exit_code == 2
    assert runner.invoke(backup.app, ['song-pick', '--all']).exit_code == 2


def test_all_continues_other_tags_and_reports_failure(tmp_path, monkeypatch):
    monkeypatch.setenv('GHOST_URL', 'https://example.com')
    monkeypatch.setenv('GHOST_CONTENT_KEY', 'test')
    config = tmp_path / 'config'
    config.write_text('backup_root = "backups"\n[tags.a]\n[tags.b]\n')
    seen = []
    def run(tag, *args):
        seen.append(tag)
        if tag == 'a':
            raise ExportError('failed')
        return 0
    monkeypatch.setattr(backup, 'backup_tag', run)
    result = CliRunner().invoke(backup.app, ['--config', str(config), '--all'])
    assert result.exit_code == 1, result.output
    assert seen == ['a', 'b']


def test_corrupt_existing_backup_fails_closed(tmp_path):
    folder = tmp_path / '2026/2026-01-01-title'
    folder.mkdir(parents=True)
    (folder / 'post.md').write_text('---\ntags: []\n---\n')
    with pytest.raises(ValueError, match='publication'):
        backup.latest_day(tmp_path)
