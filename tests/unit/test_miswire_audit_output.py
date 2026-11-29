"""miswire-audit 终端输出的声明边界。"""

from tree_sitter_analyzer.miswire_audit import AuditResult, render_card, render_terminal


def test_terminal_report_keeps_counts_and_omits_cleaner_multiplier() -> None:
    """Issue #1973: 未登记的倍数不能出现在命令输出里。"""
    result = AuditResult(
        project_root="/repo",
        total_call_edges=1000,
        naive_miswires=2960,
        tsa_miswires=3,
        call_edges_available=True,
        languages={"go": 2, "python": 4},
    )
    text = render_terminal(result)
    assert "2,960" in text
    assert "mis-wires 3" in text
    assert "cleaner" not in text
    assert "×" not in text


def test_card_keeps_counts_and_omits_cleaner_multiplier() -> None:
    """Issue #1973: markdown 卡片同样不发布未登记倍数。"""
    result = AuditResult(
        project_root="/repo",
        total_call_edges=1000,
        naive_miswires=2960,
        tsa_miswires=3,
        call_edges_available=True,
        languages={"python": 1},
    )
    text = render_card(result)
    assert "2,960" in text
    assert "cleaner" not in text
    assert "×" not in text
