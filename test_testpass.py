"""Tests for the test-pass parsers and the HTML allowlist sanitiser.

All pages are synthetic: invented titles, ids and questions shaped like the
StudOn markup the parsers look for. Run with: pytest -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import studon_testpass as tp  # noqa: E402

PLAYER = 'https://www.studon.fau.de/studon/ilias.php?cmdClass=ilTestPlayerFixedQuestionSetGUI&ref_id=7&active_id=3'


def test_player_summary_url_and_question_link():
    summary = tp.player_summary_url(PLAYER + '&cmd=showQuestion&sequence=2')
    assert 'cmd=outQuestionSummary' in summary and 'sequence' not in summary
    assert tp.player_summary_url('https://www.studon.fau.de/studon/ilias.php?ref_id=7') is None
    assert tp.is_question_link(PLAYER + '&cmd=showQuestion')
    assert not tp.is_question_link(PLAYER + '&cmd=outQuestionSummary')
    assert tp.image_key('https://x/y.png?token=1') == 'https://x/y.png'


def test_parse_summary():
    html = ('<html><body><h1 class="il-page-content-header">Probe Test</h1>'
            '<div class="breadcrumbs"><a href="/studon/go/crs/99">Kurs</a></div>'
            '<table><tr><td>1</td><td><a href="ilias.php?cmd=showQuestion&amp;sequence=1">Frage A</a></td>'
            '<td>Ja</td><td></td></tr>'
            '<tr><td>2</td><td><a href="ilias.php?cmd=showQuestion&amp;sequence=2">Frage B</a></td>'
            '<td>Nein</td><td>markiert</td></tr></table></body></html>')
    out = tp.parse_summary(html, PLAYER)
    assert out['title'] == 'Probe Test'
    assert [q['nr'] for q in out['questions']] == [1, 2]
    assert out['questions'][0]['answered'] is True and out['questions'][0]['marked'] is False
    assert out['questions'][1]['answered'] is False and out['questions'][1]['marked'] is True
    assert out['questions'][0]['url'].startswith('https://www.studon.fau.de/studon/ilias.php?cmd=showQuestion')
    assert out['breadcrumb_ref_ids'] == ['99']


def _mc_page(extra=''):
    return ('<html><body><h1 class="ilc_page_title_PageTitle">Frage A</h1>'
            '<div class="ilc_question_MultipleChoice">'
            '<div class="ilc_qtitle_Title">Welche sind <b>richtig</b>?</div>'
            '<div class="ilc_qanswer_Answer"><input type="checkbox" checked="checked" onclick="x()">'
            '<label>Eins</label></div>'
            '<div class="ilc_qanswer_Answer"><input type="checkbox"><label>Zwei</label></div>'
            + extra + '</div></body></html>')


def test_parse_multiple_choice_marks_the_selection():
    q = tp.parse_question(_mc_page())
    assert q['title'] == 'Frage A' and q['kind'] == 'MultipleChoice'
    assert '- [x] Eins' in q['markdown'] and '- [ ] Zwei' in q['markdown']
    assert 'Welche sind **richtig**?' in q['markdown']


def test_parse_cloze_falls_back_to_the_answer_block():
    html = ('<html><body><h1 class="ilc_page_title_PageTitle">Lücke</h1>'
            '<div class="ilc_question_ClozeTest"><div class="ilc_qtitle_Title">Text</div>'
            '<div class="ilAssClozeTest">Der <select><option>a</option>'
            '<option selected>b</option></select> Wert</div></div></body></html>')
    q = tp.parse_question(html)
    assert q['kind'] == 'ClozeTest' and 'Wert' in q['markdown']


def test_free_text_question_keeps_its_stem_in_markdown_and_html():
    html = ('<html><body><h1 class="ilc_page_title_PageTitle">Freitext</h1>'
            '<div class="ilc_question_TextQuestion"><div class="ilc_qtitle_Title">Erkläre den Stamm</div>'
            '<textarea>Meine Antwort</textarea></div></body></html>')
    q = tp.parse_question(html)
    assert q['markdown'].count('Erkläre den Stamm') == 1
    assert 'Erkläre den Stamm' in q['html']


def test_parse_question_without_a_question_block_raises():
    try:
        tp.parse_question('<html><body>nothing</body></html>')
    except ValueError:
        return
    raise AssertionError('expected ValueError')


def test_question_html_goes_through_the_allowlist():
    page = _mc_page('<script>alert(1)</script>'
                    '<div class="x" style="x" onmouseover="y()"><a href="javascript:z()">link</a>'
                    '<img src="https://evil.example/t.png"><iframe src="https://evil.example"></iframe></div>')
    q = tp.parse_question(page)
    low = q['html'].lower()
    for bad in ('<script', 'alert', 'onclick', 'onmouseover', 'style=', 'class=', '<a ', 'javascript',
                '<iframe', '<input', 'evil.example'):
        assert bad not in low, bad
    assert 'Eins' in q['html'] and 'link' in q['html']


def test_render_markdown_and_html():
    q = tp.parse_question(_mc_page())
    q.update(nr=1, answered=True, marked=False)
    md = tp.render_markdown('Probe <Test>', 'https://www.studon.fau.de/x', '2026-01-01', [q])
    assert md.startswith('# Probe <Test>') and 'Status: beantwortet' in md
    page = tp.render_html('Probe <Test>', [q])
    assert '<title>Probe &lt;Test&gt;</title>' in page and '<section>' in page


# --- the sanitiser itself ---------------------------------------------------------

def test_sanitizer_keeps_allowed_tags_and_cell_spans():
    src = '<table><tbody><tr><td colspan="2" rowspan="3" class="c" style="x">a</td><th>b</th></tr></tbody></table>'
    assert tp.sanitize_html(src) == \
        '<table><tbody><tr><td colspan="2" rowspan="3">a</td><th>b</th></tr></tbody></table>'
    assert tp.sanitize_html('<p>x<br>y <sub>1</sub><sup>2</sup> <code>c</code></p>') == \
        '<p>x<br>y <sub>1</sub><sup>2</sup> <code>c</code></p>'


def test_sanitizer_drops_events_styles_and_unknown_attributes():
    out = tp.sanitize_html('<div onclick="a()" style="b" class="c" id="d" data-x="e">t</div>'
                           '<span title="s" onmouseover="x">u</span>')
    assert out == '<div>t</div><span>u</span>'
    assert tp.sanitize_html('<td colspan="x" rowspan="1 onload">c</td>') == '<td>c</td>'


def test_sanitizer_drops_dangerous_elements_with_their_content():
    out = tp.sanitize_html('a<script>alert(1)</script>b<style>p{}</style>c<iframe>x</iframe>'
                           '<object>o</object><svg><script>s</script></svg><form action="/x">f</form>'
                           '<a href="javascript:q()">l</a>d<!-- note -->e<?pi?>')
    assert out == 'abcflde'
    assert 'script' not in out and 'alert' not in out and 'javascript' not in out


def test_sanitizer_image_sources():
    assert tp.sanitize_html('<img src="images/a.png" onerror="x()" alt="t">') == '<img src="images/a.png">'
    assert tp.sanitize_html('<img src="data:image/png;base64,AAAA">') == '<img src="data:image/png;base64,AAAA">'
    for bad in ('https://evil.example/a.png', 'http://x/a.png', '//evil/a.png', '/etc/passwd',
                '../secret.png', 'javascript:alert(1)', 'data:text/html;base64,AAAA',
                'data:image/svg+xml;base64,AAAA', 'file:///etc/passwd', ''):
        assert tp.sanitize_html(f'<img src="{bad}">') == '', bad
    assert tp.sanitize_html('<img>') == ''


def test_sanitizer_escapes_text_and_closes_open_tags():
    assert tp.sanitize_html('1 < 2 &amp; <b>3') == '1 &lt; 2 &amp; <b>3</b>'
    assert tp.sanitize_html('<p>a</b>b') == '<p>ab</p>'
    assert tp.sanitize_html('<b><i>x</b>y') == '<b><i>x</i></b>y'
