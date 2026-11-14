from app.services.entities import python_index_to_utf16_offset, utf16_length, utf16_offset_to_python_index


def test_utf16_offsets_account_for_emoji():
    text = "📍 Мёд"

    assert utf16_length("📍") == 2
    assert python_index_to_utf16_offset(text, 2) == 3
    assert utf16_offset_to_python_index(text, 3) == 2
