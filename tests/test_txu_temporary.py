"""Offline TXU layout, footnote diagnostics, and PUCT precedence regressions."""
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

import puc_tdu as m

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / 'tests/fixtures/txu_20261201_res_layout.txt').read_text()
TODAY = date(2026, 12, 7)
START = date(2026, 12, 1)
BASES = {'ONCOR': .068673, 'CNP': .065611, 'AEPCC': .056898,
         'AEPNC': .055751, 'TNMP': .07771, 'LUBBOCK': .06008}
MONTHLY = dict(zip(BASES, (4.06, 4.90, 3.24, 3.24, 7.56, 2.50)))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError('unexpected network access')
    monkeypatch.setattr(m, '_get', fail)


def txu(text=TEXT):
    return m.parse_txu_text(text, today=TODAY)


def puct(effective=START, base=False):
    values = {'ONCOR': (.069700, 73.76), 'CNP': (.065611, 70.51),
              'AEPCC': (.057, 60.15), 'AEPNC': (.056, 59.00), 'TNMP': (.093400, 100.96)}
    return [m.Rate(code, MONTHLY[code], BASES[code] if base else value, effective,
                   round(MONTHLY[code] + 1000 * BASES[code], 2) if base else bill,
                   'PUCT', puct_published_bill=True)
            for code, (value, bill) in values.items()]


def layout(names=None, prefix='', label_marker=''):
    """A ruler with unequal values makes incorrect positional mapping observable."""
    names = names or [label for _, label in m.TXU_HEADERS]
    width, left = 32, 70
    def row(label, cells):
        return label.ljust(left) + ''.join(cell.center(width) for cell in cells)
    return '\n'.join([
        'TDU Delivery Charges (Total Per Month & Total Per kWh by TDU)',
        row('Updated December 1, 2026', names),
        'TDU Delivery Charges Per Month:',
        row(prefix + 'Total TDU Charges Per Month' + label_marker + ':',
            [f'${i+1}.00' for i in range(len(names))]),
        row(prefix + 'Total TDU Charges Per kWh' + label_marker + ':',
            [f'{i+5}.12345¢' for i in range(len(names))]),
    ])


def test_december_fixture():
    rates = txu()
    assert len(rates) == 12
    for effective in (START, date(2026, 11, 13)):
        table = [r for r in rates if r.effective == effective]
        assert {r.utility: r.per_kwh for r in table} == BASES
        assert {r.utility: r.monthly for r in table} == MONTHLY
    metadata = rates[0].txu_table
    assert metadata.header_markers == (1, 2, 3)
    assert [(n.marker, n.name, n.amount, n.start, n.months) for n in metadata.footnotes] == [
        (2, 'Mobile Generation charge', .001027, START, 1),
        (3, 'Interim Surcharge', .01569, START, 1)]
    assert not rates[-1].txu_table.footnotes


@pytest.mark.parametrize('marker', [' 3', '²', '*', '†', '‡', '1,2', ' 1,2'])
def test_header_markers(marker):
    text = layout().replace('ONCOR', 'ONCOR' + marker)
    # Restore fixed width after inserting into a single-line synthetic header.
    text = text.replace('ONCOR' + marker + ' ' * len(marker), 'ONCOR' + marker, 1)
    rates = txu(text)
    assert [r.utility for r in rates] == list(BASES)
    assert rates[0].per_kwh == .0512345
    if '²' in marker:
        assert rates[0].txu_table.header_markers == (2,)
    if '1,2' in marker:
        assert rates[0].txu_table.header_markers == (1, 2)


@pytest.mark.parametrize('prefix', ['Note(s) ', 'arbitrary prefix ', '42 Note(s): '])
@pytest.mark.parametrize('marker', ['', '¹', ' 1,2', '*'])
def test_total_labels_anywhere(prefix, marker):
    rates = txu(layout(prefix=prefix, label_marker=marker))
    assert [r.monthly for r in rates] == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize('marker', ['¹', '2 ', '*'])
def test_marker_after_colon(marker):
    text = layout().replace('Per kWh:', 'Per kWh: ' + marker)
    assert txu(text)[0].per_kwh == .0512345


def test_aliases_and_reordering():
    names = ['LP&L', 'TNMP', 'AEP Texas North', 'AEP Texas Central', 'CENTERPOINT', 'Oncor']
    rates = txu(layout(names))
    assert [r.utility for r in rates] == list(reversed(BASES))
    assert {r.utility: r.monthly for r in rates} == dict(zip(reversed(BASES), range(1, 7)))
    assert rates[-1].per_kwh == .1012345


def test_unknown_column_is_skipped_with_warning(capsys):
    names = [label for _, label in m.TXU_HEADERS]
    names.insert(2, 'NEW ELECTRIC CO')
    rates = txu(layout(names))
    assert len(rates) == 6
    assert rates[2].utility == 'AEPCC' and rates[2].monthly == 4
    assert rates[-1].per_kwh == .1112345
    assert 'NEW ELECTRIC CO' in capsys.readouterr().out
    with pytest.raises(ValueError, match='expected 7.*rejected line'):
        txu(layout(names).replace('11.12345¢', ''))


def test_optional_lubbock(capsys):
    rates = txu(layout([label for _, label in m.TXU_HEADERS][:-1]))
    assert {r.utility for r in rates} == set(m.UTILITIES)
    assert 'WARN TXU table: LUBBOCK missing' in capsys.readouterr().out


@pytest.mark.parametrize('name', ['UNRECOGNISED', 'CENTERPOINT ENERGY'])
def test_missing_or_duplicate_required_name(name):
    names = [label for _, label in m.TXU_HEADERS]
    names[0] = name
    with pytest.raises(ValueError, match="expected utility 'ONCOR'.*names read per column") as exc:
        txu(layout(names))
    assert name in str(exc.value)


def test_duplicate_rows_and_malformed_values_show_input():
    text = layout()
    line = text.splitlines()[-1]
    with pytest.raises(ValueError, match='exactly one') as exc:
        txu(text + '\n' + line)
    assert line in str(exc.value)
    for bad in ('6.12345oops¢', '+6.12345¢', '6,12.345¢'):
        with pytest.raises(ValueError, match='rejected line') as exc:
            txu(text.replace('6.12345¢', bad))
        assert bad in str(exc.value)


@pytest.mark.parametrize('duration,start,amount,expected', [
    ('2 months', '12/1/2026', '$0.001027', .001027),
    ('1 month', 'December 1, 2026', '0.001027 $', .001027),
    ('1 month', '12/1/26', '0.1027¢', .001027),
])
def test_footnote_wording(duration, start, amount, expected):
    text = TEXT.replace('For 1 month, beginning 12/1/26, invoices include a Mobile Generation charge of 0.1027¢',
                        f'For {duration}, beginning {start}, invoices include an Arbitrary Rider of {amount}')
    note = txu(text)[0].txu_table.footnotes[0]
    assert note.start == START and note.amount == expected and note.name == 'Arbitrary Rider'
    assert note.months == int(duration[0])


def test_unparsed_footnote_warns_with_raw_text_and_never_blocks(capsys):
    text = TEXT.replace('For 1 month, beginning 12/1/26', 'For a while, beginning someday')
    rates = txu(text)
    assert len(rates[0].txu_table.unparsed_footnotes) == 2
    output = capsys.readouterr().out
    assert 'WARN TXU unparsed' in output
    for raw in rates[0].txu_table.unparsed_footnotes:
        assert raw in output
    accepted, _ = m.merge_sources(puct(), rates)
    assert next(r for r in accepted if r.utility == 'ONCOR').per_kwh == .0697


def test_unparsed_exclusion_without_currency_symbol_warns(capsys):
    raw = '2 An unspecified invoice charge is not reflected in values above.'
    rates = txu(TEXT.replace(txu()[0].txu_table.footnotes[0].raw, raw))
    assert raw in rates[0].txu_table.unparsed_footnotes
    assert f'WARN TXU unparsed temporary-charge footnote: {raw}' in capsys.readouterr().out
    accepted, _ = m.merge_sources(puct(), rates)
    assert next(r for r in accepted if r.utility == 'ONCOR').per_kwh == .0697


def test_monthly_only_difference_uses_puct(capsys):
    published = replace(puct()[0], monthly=4.56, per_kwh=BASES['ONCOR'])
    accepted, agreements = m.merge_sources([published], [txu()[0]])
    assert (accepted[0].monthly, accepted[0].per_kwh) == (4.56, BASES['ONCOR'])
    assert accepted[0].origin == 'PUCT; TXU differs: $4.06/0.068673'
    assert not agreements
    warning = capsys.readouterr().out
    assert 'PUCT $4.56/0.06867300 vs TXU $4.06/0.06867300' in warning
    assert '(gap 0.00000000, monthly gap $0.50); using PUCT' in warning



def run_update(path, published=None, table=None, today='12/07/2026', apply=True):
    with patch.object(m, 'fetch_all', return_value=puct() if published is None else published), \
         patch.object(m, 'fetch_txu', return_value=txu() if table is None else table):
        return m.main([str(path), '--today', today] + (['--apply'] if apply else []))


def csv_copy(tmp_path):
    path = tmp_path / 'tdsp_charges.csv'
    path.write_bytes((ROOT / 'data/tdsp_charges.csv').read_bytes())
    return path


def test_december_puct_wins_and_csv_is_idempotent(tmp_path, capsys):
    path = csv_copy(tmp_path)
    before = path.read_bytes()
    assert run_update(path, apply=False) == 2
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    output = capsys.readouterr().out
    assert ('WARN ONCOR 12/01/2026: PUCT $4.06/0.06970000 vs TXU $4.06/0.06867300 '
            '(gap 0.00102700 = TXU footnote 2 Mobile Generation charge 0.1027¢ for 1 month); using PUCT') in output
    assert ('WARN TNMP 12/01/2026: PUCT $7.56/0.09340000 vs TXU $7.56/0.07771000 '
            '(gap 0.01569000 = TXU footnote 3 Interim Surcharge 1.569¢ for 1 month); using PUCT') in output
    assert output.count('WARN ONCOR 12/01/2026') == 1
    assert output.count('WARN TNMP 12/01/2026') == 1
    assert '[PUCT; TXU differs: 0.068673]' in output
    assert '[PUCT; TXU differs: 0.07771]' in output
    assert 'perKwh 0.05689800  effective 12/01/2026  [PUCT + TXU]' in output
    assert run_update(path) == 0
    expected = before.replace(
        b'ONCOR,4.06,0.068673,10/04/2026,02/28/2027',
        b'ONCOR,4.06,0.068673,10/04/2026,11/30/2026').replace(
        b'TNMP,7.56,0.07771,10/01/2026,02/28/2027',
        b'TNMP,7.56,0.07771,10/01/2026,11/30/2026')
    expected += (b'ONCOR,4.06,0.069700,12/01/2026,02/28/2027\n'
                 b'TNMP,7.56,0.093400,12/01/2026,02/28/2027\n')
    assert path.read_bytes() == expected
    assert run_update(path) == 0
    assert run_update(path, apply=False) == 0
    assert path.read_bytes() == expected
    assert list(tmp_path.iterdir()) == [path]


def test_january_txu_base_wins_over_older_puct(tmp_path):
    path = csv_copy(tmp_path)
    assert run_update(path) == 0
    before = path.read_bytes()
    # The new sheet still carries December as a prior table. Validate its accepted
    # PUCT value against December's CSV row, then select January's newer TXU value.
    january = TEXT.split('Prior TDU Delivery Charges:')[0].replace(
        'December 1, 2026', 'January 1, 2027')
    table = txu(january + '\n' + TEXT)
    assert run_update(path, table=table, today='01/05/2027') == 0
    after = path.read_bytes()
    assert b'ONCOR,4.06,0.069700,12/01/2026,12/31/2026\n' in after
    assert b'ONCOR,4.06,0.068673,01/01/2027,02/28/2027\n' in after
    assert after != before
    assert run_update(path, table=table, today='01/05/2027') == 0
    assert path.read_bytes() == after


def january_puct():
    return [r if r.utility not in ('ONCOR', 'TNMP') else
            replace(r, effective=date(2027, 1, 1), per_kwh=BASES[r.utility],
                    bill_1000=round(r.monthly + 1000 * BASES[r.utility], 2))
            for r in puct()]


def test_january_puct_base_with_december_txu_history(tmp_path, capsys):
    path = csv_copy(tmp_path)
    assert run_update(path) == 0
    before = path.read_bytes()
    capsys.readouterr()
    assert run_update(path, published=january_puct(), today='01/05/2027') == 0
    expected = before.replace(
        b'ONCOR,4.06,0.069700,12/01/2026,02/28/2027',
        b'ONCOR,4.06,0.069700,12/01/2026,12/31/2026').replace(
        b'TNMP,7.56,0.093400,12/01/2026,02/28/2027',
        b'TNMP,7.56,0.093400,12/01/2026,12/31/2026')
    expected += (b'ONCOR,4.06,0.068673,01/01/2027,02/28/2027\n'
                 b'TNMP,7.56,0.077710,01/01/2027,02/28/2027\n')
    assert path.read_bytes() == expected
    assert 'could not be attributed' not in capsys.readouterr().out
    for apply in (True, False):
        assert run_update(path, published=january_puct(), today='01/05/2027', apply=apply) == 0
        assert path.read_bytes() == expected
        output = capsys.readouterr().out
        assert 'No change. CSV is current.' in output
        assert 'could not be attributed' not in output


@pytest.mark.parametrize('utility,value', [('ONCOR', b'0.071000'), ('TNMP', b'0.095000')])
def test_january_unexplained_csv_history_still_fails(tmp_path, utility, value):
    path = csv_copy(tmp_path)
    assert run_update(path) == 0
    original = (b'ONCOR,4.06,0.069700' if utility == 'ONCOR' else b'TNMP,7.56,0.093400')
    changed = original.rsplit(b',', 1)[0] + b',' + value
    path.write_bytes(path.read_bytes().replace(original, changed))
    before = path.read_bytes()
    with pytest.raises(SystemExit, match=f'SOURCE CONFLICT for {utility}.*CSV'):
        run_update(path, published=january_puct(), today='01/05/2027')
    assert path.read_bytes() == before


@pytest.mark.parametrize('mutation', ['ambiguous', 'wrong_date', 'wrong_monthly', 'missing', 'puct'])
def test_csv_footnote_exception_requires_unique_matching_txu_note(mutation):
    base = txu()[0]
    note = base.txu_table.footnotes[0]
    row = dict(utility='ONCOR', monthly='4.06', perKwh='0.069700',
               startDate='12/01/2026', endDate='12/31/2026')
    m.validate_csv_sources([base], [row])
    if mutation == 'ambiguous':
        notes = (note, replace(note, marker=9, name='Another matching charge'))
    elif mutation == 'wrong_date':
        notes = (replace(note, start=date(2026, 11, 1)),)
    elif mutation == 'wrong_monthly':
        notes = (replace(note, monthly=.50),)
    else:
        notes = ()
    base = replace(base, txu_table=replace(base.txu_table, footnotes=notes))
    if mutation == 'puct':
        base = replace(base, source='PUCT', txu_table=None, puct_published_bill=True)
    with pytest.raises(SystemExit, match='SOURCE CONFLICT for ONCOR.*CSV'):
        m.validate_csv_sources([base], [row])


def test_csv_footnote_exception_handles_monthly_credit():
    base = txu()[0]
    note = replace(base.txu_table.footnotes[0], amount=-.001027, monthly=-.4413)
    base = replace(base, txu_table=replace(base.txu_table, footnotes=(note,)))
    row = dict(utility='ONCOR', monthly='3.62', perKwh='0.067646',
               startDate='12/01/2026', endDate='12/31/2026')
    m.validate_csv_sources([base], [row])
    with pytest.raises(SystemExit, match='SOURCE CONFLICT for ONCOR.*CSV'):
        m.validate_csv_sources([base], [dict(row, monthly='4.06')])


@pytest.mark.parametrize('mutation', ['wrong_amount', 'ambiguous', 'wrong_date', 'monthly', 'missing'])
def test_footnotes_never_gate_puct_precedence(mutation, capsys):
    text, published = TEXT, puct()
    if mutation == 'wrong_amount':
        text = text.replace('0.1027¢', '0.1037¢')
    elif mutation == 'ambiguous':
        text = text.replace('1.569¢', '0.1027¢')
    elif mutation == 'wrong_date':
        text = text.replace('beginning 12/1/26', 'beginning 11/1/26')
    elif mutation == 'monthly':
        published[0] = replace(published[0], monthly=4.08)
    else:
        for note in txu()[0].txu_table.footnotes:
            text = text.replace(note.raw, '')
    accepted, agreements = m.merge_sources(published, txu(text))
    oncor = next(r for r in accepted if r.utility == 'ONCOR')
    assert (oncor.monthly, oncor.per_kwh) == (published[0].monthly, .0697)
    assert 'ONCOR' not in agreements
    output = capsys.readouterr().out
    warning = next(line for line in output.splitlines() if line.startswith('WARN ONCOR'))
    assert 'gap 0.00102700' in warning and 'using PUCT' in warning
    if mutation == 'ambiguous':
        assert 'footnote 2' in warning and 'footnote 3' in warning
    else:
        assert ' = TXU footnote' not in warning
    if mutation == 'monthly':
        assert 'monthly gap $0.02' in warning
        assert oncor.origin == 'PUCT; TXU differs: $4.06/0.068673'


@pytest.mark.parametrize('source', ['PUCT', 'TXU'])
@pytest.mark.parametrize('field,value', [('monthly', 4.08), ('per_kwh', .069701)])
def test_source_duplicates_do_not_hide_disagreements(source, field, value, capsys):
    published, table = puct(), txu()
    accepted, _ = m.merge_sources(published + published, table + table)
    assert len(accepted) == 6
    assert capsys.readouterr().out.count('WARN ONCOR 12/01/2026') == 1
    candidates = published if source == 'PUCT' else table
    candidates.append(replace(candidates[0], **{field: value}))
    for ordered in (candidates, list(reversed(candidates))):
        with pytest.raises(SystemExit, match='SOURCE CONFLICT.*same-source disagreement'):
            m.merge_sources(ordered if source == 'PUCT' else published,
                            ordered if source == 'TXU' else table)


@pytest.mark.parametrize('value,accepted', [(.0697, True), (.068673, False), (.071, False)])
def test_csv_checks_accepted_puct_at_every_date(value, accepted):
    rows = [dict(utility='ONCOR', monthly='4.06', perKwh=str(value),
                 startDate='12/01/2026', endDate='12/31/2026')]
    table = txu() + [replace(txu()[0], effective=date(2027, 1, 1), txu_table=None)]
    if accepted:
        rates, _ = m.merge_sources(puct(), table, rows)
        assert next(r for r in rates if r.utility == 'ONCOR').effective == date(2027, 1, 1)
    else:
        with pytest.raises(SystemExit, match='SOURCE CONFLICT for ONCOR.*CSV'):
            m.merge_sources(puct(), table, rows)


def test_csv_same_date_difference_writes_nothing(tmp_path):
    path = csv_copy(tmp_path)
    path.write_bytes(path.read_bytes().replace(
        b'ONCOR,4.06,0.068673,10/04/2026,', b'ONCOR,4.06,0.068673,12/01/2026,'))
    before = path.read_bytes()
    with pytest.raises(SystemExit, match='SOURCE CONFLICT for ONCOR.*CSV'):
        run_update(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize('puct_available', [True, False])
def test_no_gap_footnotes_do_not_change_csv(tmp_path, capsys, puct_available):
    path = csv_copy(tmp_path)
    before = path.read_bytes()
    assert run_update(path, published=puct(base=True) if puct_available else []) == 0
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert 'WARN TXU footnote 3 Interim Surcharge' in capsys.readouterr().out


def test_unattached_no_gap_footnote_warns_and_never_blocks_rates(capsys):
    accepted, _ = m.merge_sources(puct(base=True), txu(TEXT.replace('ONCOR2', 'ONCOR ')))
    assert len(accepted) == 6
    output = capsys.readouterr().out
    assert 'WARN TXU footnote 2 Mobile Generation charge' in output
    assert 'WARN TXU footnote 3 Interim Surcharge' in output


def test_markers_follow_reordered_names():
    names = ['TNMP³', 'LP&L', 'AEP Texas North', 'AEP Texas Central', 'CENTERPOINT', 'Oncor²']
    table = txu(layout(names))
    assert {r.utility: r.txu_table.utility_markers for r in table} == {
        'TNMP': (3,), 'LUBBOCK': (), 'AEPNC': (), 'AEPCC': (), 'CNP': (), 'ONCOR': (2,)}


def test_rounded_puct_gap_explanation_needs_bill_support(capsys):
    table = txu(TEXT.replace('0.1027¢', '0.1¢'))
    for bill, explains in [(73.73, True), (73.80, False)]:
        published = [replace(puct()[0], per_kwh=.070, bill_1000=bill)]
        rates, _ = m.merge_sources(published, table)
        assert next(r for r in rates if r.utility == 'ONCOR').per_kwh == .070
        warning = next(line for line in capsys.readouterr().out.splitlines() if line.startswith('WARN ONCOR'))
        assert ('TXU footnote 2' in warning) is explains


def test_credit_with_monthly_part_explains_each_utility_gap(capsys):
    aug = (ROOT / 'tests/fixtures/txu_20260828_res_layout.txt').read_text()
    aug = aug.replace('beginning 7/30/2026', 'beginning 8/28/2026')
    rates = m.parse_txu_text(aug, today=date(2026, 8, 30))
    table = [r for r in rates if r.effective == date(2026, 8, 28)]
    note = table[0].txu_table.footnotes[0]
    assert (note.amount, note.monthly, note.months) == (-.005819, -.4413, 1)
    published = [replace(r, source='PUCT', txu_table=None,
                         per_kwh=round(r.per_kwh + note.amount, 8),
                         monthly=round(r.monthly + note.monthly, 2), bill_1000=None)
                 for r in table if r.utility in ('AEPCC', 'AEPNC')]
    accepted, _ = m.merge_sources(published, table)
    output = capsys.readouterr().out
    for p in published:
        chosen = next(r for r in accepted if r.utility == p.utility)
        assert (chosen.monthly, chosen.per_kwh) == (p.monthly, p.per_kwh)
        warning = next(line for line in output.splitlines() if line.startswith('WARN ' + p.utility))
        assert 'gap -0.00581900, monthly gap $-0.44' in warning
        assert 'TXU footnote' in warning and '-0.5819¢ and $-0.4413/month for 1 month' in warning


def test_standalone_marker_is_never_glued_to_a_neighbouring_name():
    tables = {r.utility: r.txu_table.utility_markers for r in txu() if r.effective == START}
    assert tables['ONCOR'] == (2,) and tables['LUBBOCK'] == () and tables['TNMP'] == ()
    assert [n for n in m._txu_header_names(TEXT) if 'LUBBOCK' in n] == ['LUBBOCK POWER AND LIGHT']


def test_ordinary_ahead_and_history_conflicts_unchanged():
    future = dict(utility='ONCOR', monthly='4.06', perKwh='0.068673',
                  startDate='01/01/2027', endDate='02/28/2027')
    rate = replace(puct()[0], effective=date(2026, 12, 15), per_kwh=.071234)
    closes, adds, unchanged, ahead, extends = m.plan_updates([future], [rate])
    assert not closes and not adds and not unchanged and not extends
    assert ahead == [(rate, future)]
    with pytest.raises(SystemExit, match='SOURCE CONFLICT'):
        m.validate_csv_sources([replace(rate, effective=date(2027, 1, 1))], [future])
