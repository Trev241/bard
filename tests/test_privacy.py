import json

from bot.core.privacy import PrivacyRedactor


def test_privacy_redactor_masks_personal_info_and_restores():
    redactor = PrivacyRedactor()
    original = (
        "Alice emailed alice@example.com at https://secret.test/a?token=1 "
        "from 555-123-4567 and mentioned <@123456789012345678> 😂"
    )

    result = redactor.redact(original, names=["Alice"])

    assert "Alice" not in result.text
    assert "alice@example.com" not in result.text
    assert "secret.test" not in result.text
    assert "555-123-4567" not in result.text
    assert "123456789012345678" not in result.text
    assert "😂" in result.text
    assert result.categories["email"] == 1
    assert result.categories["url"] == 1
    assert result.categories["phone"] == 1
    assert result.categories["mention"] == 1
    assert result.categories["name"] >= 1
    assert redactor.restore(result.text, result.mapping) == original


def test_privacy_redactor_keeps_link_punctuation_outside_placeholder():
    redactor = PrivacyRedactor()
    original = "visit (https://example.com/path), then [docs](https://docs.test/start)."

    result = redactor.redact(original)

    assert "[[PII_1]])," in result.text
    assert "[[PII_2]])." in result.text
    assert redactor.restore(result.text, result.mapping) == original


def test_privacy_redactor_uses_custom_rule_file(tmp_path):
    rules_path = tmp_path / "privacy_rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "version": 1,
                "rules": [
                    {
                        "name": "employee_id",
                        "category": "employee_id",
                        "pattern": r"\bEMP-\d{4}\b",
                        "flags": "",
                    }
                ],
                "terms": [{"value": "Project Falcon", "category": "project"}],
            }
        ),
        encoding="utf-8",
    )
    redactor = PrivacyRedactor(rules_path, redact_names=False)

    result = redactor.redact("EMP-1234 worked on Project Falcon")

    assert "EMP-1234" not in result.text
    assert "Project Falcon" not in result.text
    assert result.categories == {"employee_id": 1, "project": 1}
    assert redactor.restore(result.text, result.mapping) == (
        "EMP-1234 worked on Project Falcon"
    )
