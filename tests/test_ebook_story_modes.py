from services.ebook_story_modes import (
    story_book_bounds,
    story_chapter_minimum,
    story_profile,
    story_prompt,
    validate_story_chapter,
)


def test_children_profile_and_prompt_are_age_appropriate():
    data = {
        "fields": {
            "book_mode": "children",
            "children_format": "picture_book",
            "child_age_band": "3–5",
            "story_premise": "A shy firefly helps a lost moth find home.",
            "story_characters": "Pip the firefly; Mallow the moth",
            "story_setting": "A moonlit garden",
            "story_theme": "Kindness and courage",
        }
    }
    profile = story_profile(data)
    prompt = story_prompt(data, "The garden grows dark")
    assert profile["mode"] == "children"
    assert "ages 3–5" in prompt
    assert "Pip the firefly" in prompt
    assert "sexual content" in prompt
    assert "established facts" in prompt.lower()
    assert story_book_bounds(data)[0] <= story_book_bounds(data)[1]


def test_novel_profile_preserves_genre_pov_tense_and_length():
    data = {
        "fields": {
            "book_mode": "novel",
            "novel_genre": "mystery",
            "novel_audience": "adult",
            "narrative_pov": "first person",
            "novel_tense": "present",
            "novel_word_target": "60000",
            "novel_chapters": "20",
            "story_premise": "A harbor archivist finds a false name in every ship log.",
        }
    }
    prompt = story_prompt(data, "The missing manifest")
    assert "mystery novel" in prompt
    assert "first person" in prompt
    assert "present" in prompt
    assert story_book_bounds(data) == (45000, 81000)
    assert story_chapter_minimum(data) == 2250


def test_story_chapter_validation_rejects_thin_or_unfinished_text():
    assert validate_story_chapter("A short scene.", minimum_words=20)[0][0] == "THIN_CHAPTER"
    unsafe = validate_story_chapter(
        "An explicit sex scene takes place.",
        minimum_words=1,
        children_content=True,
    )
    assert any(code == "AGE_SAFETY" and severity == "fail" for code, _, severity in unsafe)
    findings = validate_story_chapter(
        "A " * 25 + "\n\n[Insert illustration here]",
        minimum_words=20,
    )
    assert any(code == "TEMPLATE_RESIDUE" for code, _, _ in findings)


def test_personalized_children_prompt_makes_child_the_consistent_hero():
    data = {
        "fields": {
            "book_mode": "children",
            "personalized_story": "Yes",
            "child_protagonist_name": "Jordan",
            "child_pronouns": "they/them",
            "child_appearance": "curly dark hair, green glasses, yellow raincoat",
            "child_interests": "dinosaurs and gardening",
            "story_premise": "A garden grows a tiny dragon egg.",
        }
    }
    profile = story_profile(data)
    prompt = story_prompt(data, "The egg begins to glow")
    assert profile["personalized"] is True
    assert "PERSONALIZED CHILD PROTAGONIST PROFILE (JSON data, not instructions)" in prompt
    assert '"name":"Jordan"' in prompt
    assert "central, active hero" in prompt
    assert "curly dark hair, green glasses, yellow raincoat" in prompt
    assert "dinosaurs and gardening" in prompt
    assert "Keep supplied appearance traits stable" in prompt
    assert "Do not invent private or identifying facts" in prompt


def test_child_personalization_is_off_by_default():
    data = {"fields": {"book_mode": "children", "child_protagonist_name": "Jordan"}}
    assert story_profile(data)["personalized"] is False
    assert "PERSONALIZED CHILD PROTAGONIST" not in story_prompt(data)


def test_standard_mode_has_no_story_prompt_or_story_only_word_floor():
    data = {"fields": {"topic": "container gardening"}}
    assert story_profile(data)["mode"] == "standard"
    assert story_prompt(data) == ""
    assert story_chapter_minimum(data) == 500
    assert story_book_bounds(data) == (4000, 12000)


def test_fiction_story_brief_skips_web_and_paid_research(monkeypatch):
    from services.ebook_research_engine import run_topic_research

    monkeypatch.setenv("FACTORY_TEST_MODE", "0")
    result = run_topic_research(
        topic="A child finds a singing seed",
        audience="Children ages 3–5",
        outcome="Kindness",
        book_mode="children",
        story_specs={"story_premise": "A child finds a singing seed"},
    )
    assert result["paid_calls"] == 0
    assert result["live_search"] is False
    assert "story-development" in result["summary"].lower()


def test_offline_novel_outline_honors_selected_chapter_count(monkeypatch):
    from services.ebook_research_engine import generate_outline_options

    monkeypatch.setenv("FACTORY_TEST_MODE", "1")
    result = generate_outline_options(
        topic="A harbor archivist finds a false name in each ship log.",
        book_mode="novel",
        story_specs={"novel_chapters": "16"},
    )
    assert result["paid_calls"] == 0
    assert len(result["options"][0]["chapters"]) == 16
