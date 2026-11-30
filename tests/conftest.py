import pytest


@pytest.fixture(autouse=True)
def _private_user_folder(tmp_path_factory, monkeypatch):
    """Tests never touch the real ~/.espalier (recent projects)."""
    monkeypatch.setenv("ESPALIER_HOME", str(tmp_path_factory.mktemp("espalier-user")))
