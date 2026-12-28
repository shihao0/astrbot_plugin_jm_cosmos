"""
文件名生成器测试

覆盖“名称_jm号”格式、标题清洗、章节号与密码提示。
"""

from utils.filename import generate_album_filename, sanitize_title


class TestSanitizeTitle:
    """标题清洗"""

    def test_illegal_characters_replaced(self):
        # Windows 非法字符全部替换为空格并折叠空白
        assert sanitize_title('a/b\\c:d*e?f"g<h>i|j') == "a b c d e f g h i j"

    def test_strip_and_trailing_dot(self):
        assert sanitize_title("  标题...  ") == "标题"

    def test_empty(self):
        assert sanitize_title("") == ""
        assert sanitize_title("   ") == ""

    def test_long_title_truncated(self):
        long_title = "标" * 200
        cleaned = sanitize_title(long_title)
        assert len(cleaned) == 100

    def test_reserved_name_prefixed(self):
        assert sanitize_title("CON") == "_CON"
        assert sanitize_title("com1") == "_com1"


class TestGenerateAlbumFilename:
    """文件名生成"""

    def test_title_plus_id(self):
        name = generate_album_filename("1494118", title="紅骸個人翻譯[QD] Piercing Clouds 穿雲")
        assert name == "紅骸個人翻譯[QD] Piercing Clouds 穿雲_1494118"

    def test_title_with_illegal_chars(self):
        name = generate_album_filename("123", title="A/B:C")
        assert name == "A B C_123"
        assert "/" not in name and ":" not in name

    def test_chapter_suffix(self):
        name = generate_album_filename("123", chapter_idx=3, title="测试本子")
        assert name == "测试本子_123_Ch3"

    def test_password_suffix(self):
        name = generate_album_filename(
            "123", password="8888", title="测试", show_password=True
        )
        assert name == "测试_123#PW8888"

    def test_password_hidden_by_default(self):
        name = generate_album_filename("123", password="8888", title="测试")
        assert name == "测试_123"

    def test_empty_title_falls_back_to_id_with_timestamp(self):
        name = generate_album_filename("123", title="")
        assert name.startswith("123_")
        assert name.split("_")[-1].isdigit()
