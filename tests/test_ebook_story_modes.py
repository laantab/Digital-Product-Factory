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
    findings = validate_story_chapter(
        "A " * 25 + "\n\n[Insert illustration here]",
        minimum_words=20,
    )
    assert any(code == "TEMPLATE_RESIDUE" for code, _, _ in findings)


def test_standard_mode_has_no_story_prompt_or_story_only_word_floor():
    data = {"fields": {"topic": "container gardening"}}
    assert story_profile(data)["mode"] == "standard"
    assert story_prompt(data) == ""
    assert story_chapter_minimum(data) == 500
    assert story_book_bounds(data) == (4000, 12000)
