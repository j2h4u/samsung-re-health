from pathlib import Path

import pytest

from samsung_health_cloud.account_storage import verify_no_symlink_components
from samsung_health_cloud.exceptions import SamsungHealthCloudError


def test_lexical_paths_preserve_unknown_user_and_reject_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = tmp_path.resolve()
    monkeypatch.chdir(tmp_path)

    def missing_home(_path: Path) -> Path:
        raise RuntimeError("user home unavailable")

    with monkeypatch.context() as paths:
        paths.setattr(Path, "expanduser", missing_home)
        assert (
            verify_no_symlink_components("~nonexistent-user-for-test/a/../b")
            == tmp_path / "~nonexistent-user-for-test/b"
        )
    (tmp_path / "real").mkdir()
    try:
        (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("Windows runner does not have permission to create symlinks")
    with pytest.raises(SamsungHealthCloudError, match="symlinks are forbidden"):
        verify_no_symlink_components("link/file")
