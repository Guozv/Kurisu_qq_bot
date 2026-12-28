import pytest

from packages.core.academic_review import is_transcript


@pytest.mark.parametrize(
    "valid,rows",
    [
        (True, "课程名称 学分 成绩 课程名称 学分 成绩\n2025-2026学年 第1学期 合成甲 1.5 82\n合成乙 0.0通过"),
        (True, "课程代码 | 课程名称 | 性质 | 学分 | 成绩\nTEST392 | 甲 | 必修 | 1 | 良好"),
        (True, "A=课程名称 | B=学分 | C=修读状态\nA=合成乙 | B=2 | C=在修"),
        (False, "学生成绩单\n课程名称 学分 成绩\n学号 1 95"),
        (False, "课程名称 课程代码 课程性质 课内学时学分\n课程甲 AA002 选修 2 32 3"),
        (False, "课程名称 成绩 学分\n甲 77 2"),
        (False, "虚构材料\n成绩单\n总学分 30"),
    ],
)
def test_supplement_needs_supported_table_and_rows(valid, rows):
    assert is_transcript([("第 1 页", rows)]) is valid
