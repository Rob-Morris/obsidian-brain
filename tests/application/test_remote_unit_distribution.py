"""Model root-owned OS ancestors; keep real alias/target filesystem behavior."""
from pathlib import Path
import os
import stat
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / 'cli'
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))
import _remote_unit as entry

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected POSIX filesystem admission')


@pytest.fixture
def protected_layout(tmp_path, monkeypatch):
    root = tmp_path / 'distribution'
    (root / 'cli').mkdir(parents=True)
    (root / 'cli/_remote_unit.py').write_bytes(Path(entry.__file__).read_bytes())
    template = root / 'template-vault'
    template.mkdir()
    (template / 'AGENTS.md').write_text('Installed agent instructions.\n')
    shipped = Path(__file__).resolve().parents[2] / 'template-vault/CLAUDE.md'
    (template / 'CLAUDE.md').symlink_to(shipped.readlink())
    interpreter = tmp_path / 'python3.12'
    interpreter.write_bytes(b'protected interpreter fixture')
    interpreter.chmod(0o755)
    foreign = set()
    ancestors = set(root.parents) | set(interpreter.parents)
    native_stat, native_resolve = Path.stat, Path.resolve

    def observed(path, *args, **kwargs):
        values = list(native_stat(path, *args, **kwargs))
        values[4] = 10001 if path in foreign else 0
        if path in ancestors:
            values[0] &= ~0o022  # Model protected OS ancestors, including a Linux /tmp fixture root.
        return os.stat_result(values)

    def resolved(path, *args, **kwargs):
        return interpreter if path == Path('/usr/bin/python3') else native_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', observed)
    monkeypatch.setattr(Path, 'resolve', resolved)
    return root, template, foreign


def test_shipped_relative_instruction_alias_admits_protected_installed_entry(protected_layout):
    root, template, _foreign = protected_layout
    assert (template / 'CLAUDE.md').is_symlink()
    assert stat.S_ISLNK((template / 'CLAUDE.md').lstat().st_mode)
    assert entry.privileged_unit_command(root) == [
        '/usr/bin/python3', '-I', '-S', '-B', str(root / 'cli/_remote_unit.py')]


@pytest.mark.parametrize('change', [
    'absolute', 'parent-traversal', 'chain', 'directory', 'broken', 'cycle',
    'foreign-alias', 'foreign-target', 'writable-target', 'hardlinked-target',
    'redirected-parent',
])
def test_alias_never_substitutes_for_protected_target_authority(protected_layout, change):
    root, template, foreign = protected_layout
    alias, target = template / 'CLAUDE.md', template / 'AGENTS.md'
    if change in {'absolute', 'parent-traversal', 'chain', 'directory', 'broken', 'cycle', 'redirected-parent'}:
        alias.unlink()
        if change == 'absolute':
            alias.symlink_to(target)
        elif change == 'parent-traversal':
            alias.symlink_to('../template-vault/AGENTS.md')
        elif change == 'chain':
            (template / 'second.md').symlink_to('AGENTS.md')
            alias.symlink_to('second.md')
        elif change == 'directory':
            (template / 'directory').mkdir()
            alias.symlink_to('directory')
        elif change == 'broken':
            alias.symlink_to('missing.md')
        elif change == 'cycle':
            alias.symlink_to('CLAUDE.md')
        else:
            external = root.parent / 'external'
            external.mkdir()
            (external / 'AGENTS.md').write_text('Untrusted replacement.\n')
            (template / 'redirect').symlink_to(external, target_is_directory=True)
            alias.symlink_to('redirect/AGENTS.md')
    elif change == 'foreign-alias':
        foreign.add(alias)
    elif change == 'foreign-target':
        foreign.add(target)
    elif change == 'writable-target':
        target.chmod(0o666)
    else:
        os.link(target, template / 'hardlink.md')
    with pytest.raises((ValueError, OSError, RuntimeError)):
        entry.privileged_unit_command(root)
