"""Guard the separate validation scopes of messages and reasoning settings."""

from pathlib import Path

from bs4 import BeautifulSoup


def test_reasoning_validation_cannot_block_or_submit_a_message():
    template = Path(__file__).resolve().parents[1] / "templates/chat/chat.html"
    page = BeautifulSoup(template.read_text(encoding="utf-8"), "html.parser")
    composer = page.select_one("#form-message")
    budget = page.select_one("#reasoning-budget-input")
    apply_button = page.select_one("#reasoning-apply")

    assert page.select_one("#send-button").find_parent("form") is composer
    assert composer.select("[required], [pattern], [min], [max]") == []
    assert budget.has_attr("required")  # Apply still validates custom budgets.
    assert budget.find_parent("form") is None
    assert budget.get("form") is None
    assert apply_button["type"] == "button"
