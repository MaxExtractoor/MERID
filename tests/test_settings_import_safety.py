"""Settings construction must never perform venue network I/O."""


def test_settings_init_does_not_fetch_kalshi_balance(monkeypatch):
    from merid.settings import Settings

    monkeypatch.setenv("MERID_ENV", "production")
    monkeypatch.setenv("MERID_TOTAL_CAPITAL_USD", "0")
    monkeypatch.delenv("MERID_REPLAY_TAPE", raising=False)

    def _forbidden_fetch(self):  # pragma: no cover - must never run
        raise AssertionError("Settings.__init__ attempted a live Kalshi balance fetch")

    monkeypatch.setattr(Settings, "_fetch_kalshi_balance", _forbidden_fetch)
    resolved = Settings()
    assert resolved.MERID_TOTAL_CAPITAL_USD == 0.0


def test_settings_init_preserves_explicit_capital(monkeypatch):
    from merid.settings import Settings

    monkeypatch.setenv("MERID_TOTAL_CAPITAL_USD", "123.45")
    resolved = Settings()
    assert resolved.MERID_TOTAL_CAPITAL_USD == 123.45
