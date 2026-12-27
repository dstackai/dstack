from pathlib import Path

from dstack._internal.core.models.profiles import Profile
from dstack.api.utils import load_profile


class TestLoadProfile:
    def test_loads_empty_profile_when_no_profiles(self, monkeypatch, tmpdir):
        test_dir = Path(tmpdir)
        repo_dir = test_dir / "repo"
        home_dir = test_dir / "home_dir"
        monkeypatch.setattr(Path, "home", lambda: home_dir)
        assert load_profile(repo_dir, profile_name=None) == Profile(name="default")
