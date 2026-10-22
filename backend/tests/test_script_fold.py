"""fold_script: Traditional→Simplified fold at MATCHING boundaries only
(pin 6, I18N_DESIGN.md). The map is complete char-level data generated
from OpenCC TSCharacters (i18n_fold_data.py) — these tests lock invariants
and spot-check known pairs rather than enumerate coverage.
"""

from app.agent.i18n import fold_script
from app.agent.i18n_fold_data import FOLD_MAP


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


def test_user_created_traditional_names_fold():
    # the reason the table is complete rather than keyword-curated
    assert fold_script("旅遊保險戶口") == "旅游保险户口"
    assert fold_script("樓下便利店") == "楼下便利店"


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


def test_ambiguous_char_takes_most_common_target():
    # 乾 maps to 干 (OpenCC first value); 乾隆-style retention is a
    # convert-time concern, irrelevant to compare-only folding
    assert fold_script("乾") == "干"


def test_table_invariants():
    # single-char → single-char, total function over its keys
    for k, v in FOLD_MAP.items():
        assert len(k) == 1 and len(v) == 1, (k, v)
    # NOT idempotent per-entry by design: OpenCC keeps chains where a char
    # is traditional in one context and simplified in another (薴→苧→宁);
    # harmless for compare-only folding — both sides use the same table
    # the pairs this feature depends on
    for t in "現寶達銀恆豐確認繼續頁補刪編輯轉":
        assert t in FOLD_MAP, t
