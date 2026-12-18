"""Fail closed if a test accidentally requests a live credential backend or database."""

from pathlib import Path

import keyring
import pytest

from monarch_lens.storage import EncryptedDatabase


@pytest.fixture(autouse=True)
def isolated_finance_io(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def forbidden() -> None:
        pytest.fail("Tests must supply a fake Keychain backend")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(keyring, "get_keyring", forbidden)
    prepare = EncryptedDatabase._prepare_path

    def prepare_synthetic(database: EncryptedDatabase) -> None:
        if not database.path.is_relative_to(tmp_path):
            pytest.fail("Tests must use a temporary database")
        prepare(database)

    monkeypatch.setattr(EncryptedDatabase, "_prepare_path", prepare_synthetic)
