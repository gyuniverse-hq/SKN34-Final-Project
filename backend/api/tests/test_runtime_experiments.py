from datetime import UTC, datetime

from app.core.config import Settings
from app.services.runtime_experiments import from_settings, merge


def test_merge_prefers_override():
    settings = Settings(
        ar_palette_mode="legacy",
        ar_palette_experiment="",
        cart_recommendation_experiment="",
    )
    effective = merge(
        settings,
        {
            "arPaletteMode": "experiment",
            "arPaletteExperiment": "ab-test",
            "cartRecommendationExperiment": "cart1",
        },
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert effective.source == "override"
    assert effective.ar_palette_mode == "experiment"
    assert effective.ar_palette_experiment == "ab-test"
    assert effective.cart_recommendation_experiment == "cart1"


def test_from_settings_defaults():
    settings = Settings(ar_palette_mode="model")
    effective = from_settings(settings)
    assert effective.source == "env"
    assert effective.ar_palette_mode == "model"
