"""fold_script: Traditional→Simplified fold at MATCHING boundaries only
(pin 6, I18N_DESIGN.md). Slice 1 delivers the pure function + vendored
table; keyword/resolver integration is slice 2. These tests lock the
delivered coverage — extend them alongside the table, never the table
alone.
"""

from app.agent.i18n import fold_script


def test_menu_answer_words_fold():
    assert fold_script("確認") == "确认"
    assert fold_script("繼續") == "继续"
    assert fold_script("刪除") == "删除"
    assert fold_script("編輯") == "编辑"


def test_seed_entities_fold():
    assert fold_script("現金") == "现金"
    assert fold_script("支付寶") == "支付宝"
    assert fold_script("八達通") == "八达通"
    assert fold_script("恒生銀行") == "恒生银行"


def test_already_simplified_unchanged():
    assert fold_script("现金支付宝继续") == "现金支付宝继续"


def test_mixed_text_folds_only_traditional_chars():
    assert fold_script("午餐45支付寶") == "午餐45支付宝"


def test_pure_no_input_mutation():
    s = "確認支付寶"
    fold_script(s)
    assert s == "確認支付寶"  # the fold NEVER rewrites the caller's text


def test_empty_and_none_safe():
    assert fold_script("") == ""
    assert fold_script(None) == ""
