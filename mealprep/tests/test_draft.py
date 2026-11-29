"""Draft tests: the Anthropic client is a fake (no network); macros must come from the FDC fixture db."""
import json
from types import SimpleNamespace

import pytest
import yaml

from mealprep import draft, recipe

RAW = {
    "name": "Garlic Chicken and Broccoli", "servings_basis": 4, "keeps_days": 7, "freezes": True,
    "tags": ["Chicken"],
    "ingredients": [
        {"food": "chicken thigh fillets", "category": "protein", "qty": "600 g"},
        {"food": "garlic", "category": "veg", "qty": "2 cloves"},
        {"food": "unobtainium", "category": "sauce", "qty": "a handful"}],
    "steps": [{"do": "Brown {chicken thigh fillets} with {garlic} and {nonsense}", "minutes": 10, "hands_on": 20}],
    "kcal": 99999,  # extra field the model must not be able to smuggle in
}


def fake(payload=RAW, stop="end_turn", text=None):
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(
            type="text", text=text if text is not None else json.dumps(payload))])
    return SimpleNamespace(messages=SimpleNamespace(create=create), calls=calls)


def test_prompt_has_targets_and_guidance():
    system, user = draft.build_prompt("spicy chicken")
    assert "keeps_days" in system and "sturdy" in system and "Prefer chicken thighs" not in system and "reheat" in system
    assert "protein >= 45" in system and "net carbs <= 35" in system
    assert "spicy chicken" in user
    assert "Season every vegetable and every starch" in system and "season to taste" in system


def test_request_uses_structured_output_and_latest_model(fdc_db):
    c = fake()
    draft.draft_data("x", client=c)
    kw = c.calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["output_config"]["format"]["schema"] == draft.SCHEMA
    assert "kcal" not in draft.SCHEMA["properties"]


def test_mapping_flags_and_ignores_model_macros(fdc_db):
    data, flags = draft.draft_data("x", client=fake())
    assert data["draft"] is True and data["keeps_days"] == 4 and "kcal" not in data
    comps = {i["food"]: i for items in data["components"].values() for i in items}
    assert comps["chicken thigh fillets"]["fdc"] == 4 and comps["chicken thigh fillets"]["qty"] == "600 g"
    assert comps["garlic"]["fdc"] == 3
    bad = comps["unobtainium"]
    assert bad["per_100g"] == {"kcal": 0} and bad["qty"] == "1 g" and "UNMAPPED" in bad["note"] and "QTY" in bad["note"]
    assert any(f.startswith("unobtainium") for f in flags)
    step = data["steps"][0]
    assert "{chicken thigh fillets}" in step["do"] and "{nonsense}" not in step["do"] and step["hands_on"] == 10


def test_draft_recipe_writes_valid_file(fdc_db, tmp_path):
    path, r, flags = draft.draft_recipe("x", tmp_path, client=fake())
    assert path.parent == tmp_path and recipe.load_file(path).name == r.name
    assert yaml.safe_load(path.read_text())["draft"] is True
    with pytest.raises(FileExistsError):
        draft.draft_recipe("x", tmp_path, client=fake())


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_bad_stop_reason(fdc_db, stop):
    with pytest.raises(recipe.RecipeError):
        draft.draft_data("x", client=fake(stop=stop))


def test_invalid_json(fdc_db):
    with pytest.raises(recipe.RecipeError):
        draft.draft_data("x", client=fake(text="nope"))


def _cli_envelope(monkeypatch, envelope, returncode=0, stderr=""):
    calls = []

    def run(cmd, input=None, capture_output=None, text=None, timeout=None):
        calls.append(SimpleNamespace(cmd=cmd, input=input, timeout=timeout))
        return SimpleNamespace(stdout=json.dumps(envelope) if envelope is not None else "",
                               stderr=stderr, returncode=returncode)
    monkeypatch.setattr(draft.subprocess, "run", run)
    return calls


def test_no_key_uses_claude_cli(fdc_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    calls = _cli_envelope(monkeypatch, {"is_error": False, "result": "", "structured_output": RAW})
    data, flags = draft.draft_data("x")
    cmd = calls[0].cmd
    assert cmd[:2] == ["claude", "-p"] and "--output-format" in cmd and "json" in cmd
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == draft.SCHEMA
    assert cmd[cmd.index("--model") + 1] == draft.MODEL and calls[0].timeout == draft.CLI_TIMEOUT_S
    assert calls[0].input == "Recipe idea: x"
    assert data["draft"] is True and any(f.startswith("unobtainium") for f in flags)


def test_cli_result_text_fallback(fdc_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _cli_envelope(monkeypatch, {"is_error": False, "result": json.dumps(RAW)})
    assert draft.draft_data("x")[0]["name"] == "Garlic Chicken and Broccoli"


def test_cli_quota_message(fdc_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _cli_envelope(monkeypatch, {"is_error": True, "result": "Claude usage limit reached. Resets at 5pm"}, returncode=1)
    with pytest.raises(recipe.RecipeError, match="quota exhausted"):
        draft.draft_data("x")


def test_cli_bad_output(fdc_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _cli_envelope(monkeypatch, None, returncode=2, stderr="boom")
    with pytest.raises(recipe.RecipeError, match="no JSON"):
        draft.draft_data("x")
    _cli_envelope(monkeypatch, {"is_error": False, "result": "not json"})
    with pytest.raises(recipe.RecipeError, match="invalid JSON"):
        draft.draft_data("x")


def test_cli_timeout(fdc_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def run(*a, **k):
        raise draft.subprocess.TimeoutExpired(cmd="claude", timeout=1)
    monkeypatch.setattr(draft.subprocess, "run", run)
    with pytest.raises(recipe.RecipeError, match="timed out"):
        draft.draft_data("x")


def test_cli_missing_binary(fdc_db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def run(*a, **k):
        raise FileNotFoundError("claude")
    monkeypatch.setattr(draft.subprocess, "run", run)
    with pytest.raises(recipe.RecipeError, match="no `claude` CLI"):
        draft.draft_data("x")


def test_brief_prompt_has_every_field():
    b = draft.Brief(cuisine="Thai", protein="pork loin", technique="sous-vide", avoid=["some unknown recipe"], notes="no peanuts")
    system, user = draft.build_prompt(b)
    for want in ("Cuisine: Thai", "Main protein: pork loin", "Technique: sous-vide", "some unknown recipe", "no peanuts"):
        assert want in user
    assert "Recipe idea" not in user and "thigh" not in system.lower()


def test_avoid_lists_library_recipe_ingredients(fdc_db, tmp_path, monkeypatch):
    path, r, _ = draft.draft_recipe("x", tmp_path, client=fake())
    monkeypatch.setattr(draft.recipe, "load", lambda name: r)
    assert "garlic" in draft._avoid_text("whatever")


def test_draft_from_brief_returns_path_and_uses_model(fdc_db, tmp_path):
    c = fake()
    p = draft.draft_from_brief(draft.Brief(protein="pork loin"), tmp_path, model="claude-haiku-4-5", client=c)
    assert p.parent == tmp_path and p.exists()
    assert c.calls[0]["model"] == "claude-haiku-4-5" and "Main protein: pork loin" in c.calls[0]["messages"][0]["content"]
    assert "kcal" not in yaml.safe_load(p.read_text())
    assert "protein=pork loin" in yaml.safe_load(p.read_text())["source"]


def test_model_env_default(fdc_db, monkeypatch):
    monkeypatch.setenv("MEALPREP_DRAFT_MODEL", "env-model")
    c = fake()
    draft.draft_data(draft.Brief(idea="x"), client=c)
    assert c.calls[0]["model"] == "env-model"


def test_draft_from_brief_errors_raise(fdc_db, tmp_path):
    with pytest.raises(recipe.RecipeError, match="empty brief"):
        draft.draft_from_brief(draft.Brief(), tmp_path, client=fake())
    draft.draft_from_brief(draft.Brief(idea="x"), tmp_path, client=fake())
    with pytest.raises(FileExistsError):
        draft.draft_from_brief(draft.Brief(idea="x"), tmp_path, client=fake())
    with pytest.raises(recipe.RecipeError):
        draft.draft_from_brief(draft.Brief(idea="x"), tmp_path, client=fake(stop="refusal"))


# ---- adapt mode (VONS-a33731)

def test_adapt_prompt_carries_the_base_recipe_and_instructions():
    b = draft.Brief(base="Title: Beef Stew\nIngredients:\n- chuck (protein): 900 g", base_url="https://x/stew")
    system, user = draft.build_prompt(b)
    assert "ADAPT MODE" in system and "Beef Stew" in user and "chuck" in user
    assert "ADAPT MODE" not in draft.build_prompt(draft.Brief(idea="x"))[0]
    assert not b.is_empty()


def test_adapted_draft_records_source_url_and_kind(fdc_db):
    raw = {"name": "Beef Stew", "servings_basis": 4, "keeps_days": 4, "freezes": True, "tags": [],
           "ingredients": [{"food": "chicken breast", "category": "protein", "qty": "800 g"}],
           "steps": [{"do": "Cook {chicken breast}.", "minutes": 20, "hands_on": 5}]}
    data, _ = draft.to_recipe_data(raw, draft.Brief(base="b", base_url="https://x/stew"))
    assert data["source"] == "https://x/stew" and data["source_kind"] == "tested-adapted"
    assert "adapted" in data["notes"]
    plain, _ = draft.to_recipe_data(raw, draft.Brief(idea="stew"))
    assert "source_kind" not in plain
