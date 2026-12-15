from pathlib import Path

import pytest

from dstack._internal.cli.utils.ssh import PrivateSSHKey, resolve_private_ssh_key
from dstack._internal.core.errors import CLIError
from tests._internal.utils.test_ssh import PRIVATE_KEY, PUBLIC_KEY


class TestResolvePrivateSSHKey:
    def test_resolves_private_key(self, tmp_path: Path):
        private_key_path = tmp_path / "id_ed25519"
        private_key_path.write_text(PRIVATE_KEY)
        (tmp_path / "id_ed25519.pub").write_text(PUBLIC_KEY)

        assert resolve_private_ssh_key(private_key_path) == PrivateSSHKey(
            public=PUBLIC_KEY, private=PRIVATE_KEY, private_path=private_key_path
        )

    def test_raises_if_public_key_given(self, tmp_path: Path):
        public_key_path = tmp_path / "id_ed25519.pub"
        public_key_path.write_text(PUBLIC_KEY)

        with pytest.raises(CLIError, match="Expected a private key"):
            resolve_private_ssh_key(public_key_path)

    def test_raises_if_key_does_not_exist(self, tmp_path: Path):
        with pytest.raises(CLIError, match="Unable to read the SSH key"):
            resolve_private_ssh_key(tmp_path / "id_ed25519")

    def test_raises_if_key_type_is_not_supported(self, tmp_path: Path):
        key_path = tmp_path / "id_ed25519"
        key_path.write_text("garbage")

        with pytest.raises(CLIError, match="Unsupported or invalid SSH key"):
            resolve_private_ssh_key(key_path)
