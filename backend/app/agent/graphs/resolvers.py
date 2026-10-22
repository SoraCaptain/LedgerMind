"""Entity resolution for the ledger agent graph.

Maps user/LLM-supplied free-text references (account / category / ledger names)
to DB rows, scoped per-user. All lookups degrade gracefully — callers decide
whether to HITL-clarify or fail the request.
"""

import difflib

from app.agent.i18n import LIST_SEP, fold_script, lang_of, tr


def _fold_cmp(s: str | None) -> str:
    """Folded+lowered comparison form: script variants (現金/现金) compare
    equal at matching boundaries (pin 6); the user's original text and the
    stored names are never rewritten."""
    return fold_script(s or "").lower()
from app.agent.observability import observe_query
from app.agent.tools.transactions_tools import _get_session
from app.models.account import Account
from app.models.category import Category
from app.models.ledger import Ledger

# ── Typo-tolerant name matching ─────────────────────────────────────────────
# Users frequently mistype entity names by one character (自贡强基金 vs 自贡强积金).
# difflib similarity over the user's own entities catches those; auto-pick only
# a clear winner so ambiguous near-misses go back to the user as suggestions.
_SIMILAR_THRESHOLD = 0.6   # min ratio to auto-pick a near-miss
_SIMILAR_GAP = 0.15        # best must beat the runner-up by this margin
_SUGGEST_THRESHOLD = 0.45  # lower bar for "did you mean" suggestions


def _rank_similar(name: str, names: list, threshold: float, limit: int = 3) -> list:
    """Rank candidate names by difflib similarity (case-insensitive), best first.
    Single-character references carry no signal — skip them entirely."""
    n = _fold_cmp(name)
    if len(n) < 2:
        return []
    scored = [
        (cand, difflib.SequenceMatcher(None, n, _fold_cmp(str(cand))).ratio())
        for cand in names
    ]
    scored = [(cand, s) for cand, s in scored if s >= threshold]
    scored.sort(key=lambda x: (-x[1], x[0]))
    return scored[:limit]


def _build_entity_context(
    user_id: int | None,
    current_ledger_id: int | None,
    current_ledger_name: str | None,
) -> str:
    """Build the known-entities block (accounts + ledgers) for the classifier prompt.
    Failures degrade to empty string — must never break classification."""
    try:
        db = _get_session()
        try:
            acc_q = db.query(Account)
            if user_id is not None:
                acc_q = acc_q.filter(Account.user_id == user_id)
            accs = acc_q.all()

            def _acc_type(a) -> str:
                t = a.type
                return t.value if hasattr(t, "value") else str(t)

            acc_parts = [
                f"{a.name}({_acc_type(a)}/{a.default_currency}"
                + (f";别名:{'/'.join(map(str, a.aliases))}" if a.aliases else "") + ")"
                for a in accs[:40]
            ]
            if len(accs) > 40:
                acc_parts.append(f"…还有{len(accs) - 40}个")
            acc_line = "账户：" + ("、".join(acc_parts) if acc_parts else "无")

            # Categories too, so the classifier echoes canonical names instead
            # of near-synonyms from the user's phrasing (旅游 vs 旅行).
            cat_q = db.query(Category)
            if user_id is not None:
                cat_q = cat_q.filter(Category.user_id == user_id)
            _CAT_TYPE_LABELS = {"expense": "支出", "income": "收入", "transfer": "转账", "adjustment": "调整"}
            cats = cat_q.order_by(Category.id).limit(20).all()

            def _cat_type(c) -> str:
                t = c.type
                return _CAT_TYPE_LABELS.get(t.value if hasattr(t, "value") else str(t), "")

            cat_parts = [f"{c.name}({_cat_type(c)})" for c in cats]
            if cat_q.count() > 20:
                cat_parts.append(f"…还有{cat_q.count() - 20}个")
            cat_line = "分类：" + ("、".join(cat_parts) if cat_parts else "无")

            led_q = db.query(Ledger)
            if user_id is not None:
                led_q = led_q.filter(Ledger.owner_id == user_id)
            leds = led_q.all()
            led_parts = []
            for l in leds[:20]:
                mark = ",当前" if l.id == current_ledger_id else ""
                led_parts.append(f"{l.name}({l.currency}{mark})")
            if len(leds) > 20:
                led_parts.append(f"…还有{len(leds) - 20}个")
            led_line = "账本：" + ("、".join(led_parts) if led_parts else "无")

            return "已知实体（实时查询）：\n" + acc_line + "\n" + cat_line + "\n" + led_line
        finally:
            db.close()
    except Exception:
        return ""


def _resolve_account_tiers(db, name: str, user_id: int | None = None) -> tuple:
    """Resolve an account scoped to a user. Tier order matters:

    1. case-insensitive exact name — a literal account ALWAYS wins, so typing
       "Alipay" hits the account named 'alipay' even when 支付宝 exists too;
    2. unique case-insensitive contains-match (multiple → ambiguous);
    3. typo-tolerant similarity (auto-pick only a clear winner);
    4. user-managed aliases (``accounts.aliases``, case-insensitive) — the
       LAST tier, so an alias never hijacks a real account name. Several
       accounts claiming the same alias → ambiguous.

    The old hardcoded bilingual map (alipay→支付宝 …) ran before contains and
    redirected "alipay" to 支付宝 even when a literal 'alipay' account existed.
    Seeded default accounts now carry bilingual aliases instead.

    Returns (account|None, reason) with reason in
    exact|fuzzy|similar|alias|not_found|ambiguous."""
    name = (name or "").strip()
    if not name:
        return None, "not_found"
    q = db.query(Account)
    if user_id is not None:
        q = q.filter(Account.user_id == user_id)
    folded = _fold_cmp(name)
    all_accs = q.all()
    # tiers 1-2 compare folded forms (現金≡现金, pin 6); several distinct
    # names collapsing to one folded form is a genuine ambiguity
    exact = [a for a in all_accs if _fold_cmp(a.name) == folded]
    if len(exact) == 1:
        return exact[0], "exact"
    if len(exact) >= 2:
        return None, "ambiguous"
    matches = [a for a in all_accs if folded in _fold_cmp(a.name)]
    if len(matches) == 1:
        return matches[0], "fuzzy"
    if len(matches) >= 2:
        return None, "ambiguous"
    # Typo tier: the user typed a near-miss (e.g. 自贡强基金 vs 自贡强积金).
    # Auto-pick only a clear winner; ties fall through to not_found, where the
    # clarify text offers near-misses as "did you mean" suggestions.
    similar = _rank_similar(name, [a.name for a in all_accs], _SIMILAR_THRESHOLD, limit=2)
    if similar:
        best_name, best_score = similar[0]
        if len(similar) == 1 or best_score - similar[1][1] >= _SIMILAR_GAP:
            for a in all_accs:
                if a.name == best_name:
                    return a, "similar"
    # Alias tier (last): bridges LLM-normalized references (现金→cash) via the
    # account's own aliases. Anything reaching here matched no name tier.
    alias_hits = [a for a in all_accs if a.aliases and folded in
                  [_fold_cmp(x) for x in (a.aliases or [])]]
    if len(alias_hits) == 1:
        return alias_hits[0], "alias"
    if len(alias_hits) >= 2:
        return None, "ambiguous"
    return None, "not_found"


def _resolve_account(db, name: str, user_id: int | None = None) -> tuple:
    acc, reason = _resolve_account_tiers(db, name, user_id)
    observe_query("account-resolved", {"name": name},
                  {"reason": reason, "account_id": acc.id if acc else None})
    return acc, reason


def _account_clarify_text(db, name: str | None, user_id: int | None, reason: str,
                          role: str = "", lang: str = "zh") -> str:
    """User-facing prompt when an account reference cannot be resolved.
    Shared by record/transfer/receipt paths so every caller asks the same
    way. lang="zh" is the default — callers without graph state keep
    today's Chinese; the record flow passes its state language."""
    lang = lang_of({"reply_lang": lang})
    name = (name or "").strip()
    label = tr(lang, "acct.label_to" if role else "acct.label")
    acc_q = db.query(Account)
    if user_id is not None:
        acc_q = acc_q.filter(Account.user_id == user_id)

    all_accs = acc_q.all()
    if reason == "ambiguous":
        folded_name = _fold_cmp(name)
        candidates = [a.name for a in all_accs if folded_name in _fold_cmp(a.name)]
        if not candidates:  # ambiguity came from the alias tier, not contains
            candidates = [
                a.name for a in all_accs
                if a.aliases and folded_name in [_fold_cmp(x) for x in a.aliases]
            ]
        return tr(lang, "acct.ambiguous", name=name, label=label,
                  candidates=LIST_SEP[lang].join(candidates))

    if not all_accs:
        return tr(lang, "acct.none")
    names = [a.name for a in all_accs[:10]]
    acc_list = LIST_SEP[lang].join(names) + (
        tr(lang, "acct.more", n=len(all_accs) - 10) if len(all_accs) > 10 else ""
    )
    if not name:
        return tr(lang, "acct.ask", label=label, acc_list=acc_list)
    hints = _suggest_entities(db, name, user_id, lang)
    hint_line = tr(lang, "acct.hint", hints=LIST_SEP[lang].join(hints)) if hints else ""
    return tr(lang, "acct.not_found", label=label, name=name,
              hint_line=hint_line, acc_list=acc_list)


def _best_hint_name(needle: str, names: list) -> str | None:
    """Best reference hit among `names`: contains-match first, then similarity."""
    n = (needle or "").strip()
    if len(n) >= 2:
        for cand in names:
            if n in str(cand):
                return cand
    for cand, _ in _rank_similar(n, names, _SIMILAR_THRESHOLD, limit=1):
        return cand
    return None


def _suggest_entities(db, name, user_id: int | None, lang: str = "zh", limit: int = 3) -> list:
    """Cross-table near-miss search for an unresolvable account reference.

    Instead of a flat "not found", look in several tables for what the user
    might have meant: the user's accounts (typo-level similarity), then ledgers
    and categories (the reference may actually point at another entity type).
    Returns display hints like 账户「自贡强积金」 / 账本「基金」 / 分类「基金投资」
    (labels localized; the entity names themselves never are)."""
    n = str(name or "").strip()
    if not n:
        return []
    hints: list[str] = []
    try:
        acc_q = db.query(Account)
        if user_id is not None:
            acc_q = acc_q.filter(Account.user_id == user_id)
        for cand, _ in _rank_similar(n, [a.name for a in acc_q.all()], _SUGGEST_THRESHOLD, limit):
            hints.append(tr(lang, "hint.account", name=cand))

        led_q = db.query(Ledger)
        if user_id is not None:
            led_q = led_q.filter(Ledger.owner_id == user_id)
        led_hit = _best_hint_name(n, [l.name for l in led_q.all()])
        if led_hit:
            hints.append(tr(lang, "hint.ledger", name=led_hit))

        if user_id is not None:
            cat_hit = _best_hint_name(n, [
                c.name for c in db.query(Category).filter(Category.user_id == user_id).all()
            ])
            if cat_hit:
                hints.append(tr(lang, "hint.category", name=cat_hit))
    except Exception:
        return hints
    return hints


# Fallback synonyms for near-miss category words, checked LAST — after the
# name tiers, so a real category always wins over a synonym redirect
# (regression: 「旅游 699.53 …」 never matched the seeded 旅行 and was
# silently recorded as 其它).
_CATEGORY_SYNONYMS: dict[str, str] = {
    "旅游": "旅行",
    "出行": "交通",
    "房租": "住房",
    "看病": "医疗",
    "就医": "医疗",
}


def _resolve_category_tiers(db, name: str | None, user_id: int | None):
    """Resolve a category scoped to a user. Tier order mirrors
    _resolve_account: case-insensitive exact name → unique CI contains-match
    → typo similarity (clear winner only) → synonym table. Returns None when
    nothing matches — callers decide whether to warn or HITL.

    categories.user_id is NOT NULL (per-user, no global defaults) — an
    unscoped lookup can silently attach another user's same-named category."""
    name = (name or "").strip()
    if not name or user_id is None:
        return None
    q = db.query(Category).filter(Category.user_id == user_id)
    folded = _fold_cmp(name)
    all_cats = q.all()
    # tiers compare folded forms (餐飲≡餐饮, pin 6)
    exact = [c for c in all_cats if _fold_cmp(c.name) == folded]
    if len(exact) == 1:
        return exact[0]
    matches = [c for c in all_cats if folded in _fold_cmp(c.name)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) >= 2:
        return None  # ambiguous substring — let the caller surface it
    # no contains hit: typo tier, then synonyms
    similar = _rank_similar(name, [c.name for c in all_cats], _SIMILAR_THRESHOLD, limit=2)
    if similar:
        best_name, best_score = similar[0]
        if len(similar) == 1 or best_score - similar[1][1] >= _SIMILAR_GAP:
            for c in all_cats:
                if c.name == best_name:
                    return c
    target = _CATEGORY_SYNONYMS.get(name) or _CATEGORY_SYNONYMS.get(folded)
    if target:
        return next((c for c in all_cats if _fold_cmp(c.name) == _fold_cmp(target)), None)
    return None


def _resolve_category(db, name: str | None, user_id: int | None):
    cat = _resolve_category_tiers(db, name, user_id)
    observe_query("category-resolved", {"name": name},
                  {"category_id": cat.id if cat else None})
    return cat


def _resolve_ledger(ledgers: list[dict], name: str | None, currency: str | None) -> tuple:
    """Resolve a ledger from list_ledgers_tool output.
    Order: exact name → exact currency → unique name contains-match.
    Returns (ledger|None, reason) with reason in exact|currency|fuzzy|ambiguous|not_found|no_target."""
    name = (name or "").strip()
    currency = (currency or "").strip().upper()
    if not name and not currency:
        return None, "no_target"
    if name:
        for l in ledgers:
            if l.get("name") == name:
                return l, "exact"
    if currency:
        matches = [l for l in ledgers if (l.get("currency") or "").upper() == currency]
        if len(matches) == 1:
            return matches[0], "currency"
        if len(matches) >= 2:
            return None, "ambiguous"
    if name:
        matches = [l for l in ledgers if name in (l.get("name") or "")]
        if len(matches) == 1:
            return matches[0], "fuzzy"
        if len(matches) >= 2:
            return None, "ambiguous"
    return None, "not_found"
