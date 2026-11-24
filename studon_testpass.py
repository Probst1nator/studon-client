"""A running StudOn test pass as data: question list, questions, Markdown and HTML.

Pure parsing, no network. `studon_client.py --test-export` fetches the pass
overview and every question page with GET requests (the same requests as
clicking through the overview) and calls these functions; the tests feed them
synthetic HTML.

Nothing here starts, saves, checks or submits a test. The marks in the output
are the user's current selections in the pass, not the model solution.

Question types with their own layout: Multiple Choice, Single Choice, Kprim,
cloze (selects and text gaps) and matching. Any other type falls back to the
text of its answer block with the inputs written out.
"""
import html as _html
import re
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
from bs4.element import Comment, NavigableString, Tag

STUDON_BASE = 'https://www.studon.fau.de/studon/'

KIND_LABELS = {
    'MultipleChoice': 'Multiple Choice (mehrere richtig)',
    'SingleChoice': 'Single Choice (eine richtig)',
    'ClozeTest': 'Lückentext',
    'MatchingQuestion': 'Zuordnung',
    'KprimChoice': 'Kprim (richtig/falsch je Aussage)',
    'TextQuestion': 'Freitext',
    'NumericQuestion': 'Numerisch',
    'OrderingQuestion': 'Anordnung',
}

_PLAYER_CLASS = re.compile(r'^ilTestPlayer\w*GUI$')


# --- URLs ------------------------------------------------------------------------

def player_summary_url(url: str) -> Optional[str]:
    """The pass overview link for any page of a running test pass, else None.

    A pass page carries `cmdClass=ilTestPlayer…GUI`, a `ref_id` and an
    `active_id`. The overview is the same link with `cmd=outQuestionSummary`.
    """
    parts = urlparse(url or '')
    query = parse_qs(parts.query)
    cmd_class = (query.get('cmdClass') or [''])[0]
    if not (_PLAYER_CLASS.match(cmd_class) and query.get('ref_id') and query.get('active_id')):
        return None
    query['cmd'] = ['outQuestionSummary']
    query.pop('sequence', None)
    query.pop('pmode', None)
    return urlunparse(parts._replace(query=urlencode({k: v[0] for k, v in query.items()}, safe=':')))


def is_question_link(url: str) -> bool:
    """True for a `cmd=showQuestion` link of the test player: the only page the export opens."""
    query = parse_qs(urlparse(url or '').query)
    return ((query.get('cmd') or [''])[0] == 'showQuestion'
            and bool(_PLAYER_CLASS.match((query.get('cmdClass') or [''])[0])))


def image_key(url: str) -> str:
    """An image URL without its query (StudOn's access tokens change on every page load)."""
    return (url or '').split('?')[0]


# --- overview --------------------------------------------------------------------

def parse_summary(html: str, page_url: str) -> Dict:
    """Title, questions and breadcrumb ref_ids of the pass overview (`cmd=outQuestionSummary`).

    Each question: nr, title, url (absolute), answered, marked.
    """
    soup = BeautifulSoup(html, 'html.parser')
    header = soup.find('h1', class_='il-page-content-header')
    title = header.get_text(' ', strip=True) if header else ''
    questions = []
    for tr in soup.find_all('tr'):
        cells = tr.find_all('td')
        if len(cells) < 4 or not cells[0].get_text(strip=True).isdigit():
            continue
        link = cells[1].find('a', href=True)
        if not link:
            continue
        texts = [c.get_text(' ', strip=True) for c in cells]
        questions.append({
            'nr': int(texts[0]),
            'title': texts[1],
            'url': urljoin(page_url, _html.unescape(link['href'])),
            'answered': texts[-2] == 'Ja',
            'marked': bool(texts[-1]) or bool(cells[-1].find('img')),
        })
    crumbs = []
    bar = soup.find(class_='breadcrumbs')
    if bar:
        for a in bar.find_all('a', href=True):
            m = re.search(r'/go/\w+/(\d+)', a['href']) or re.search(r'[?&]ref_id=(\d+)', a['href'])
            if m:
                crumbs.append(m.group(1))
    return {'title': title, 'questions': questions, 'breadcrumb_ref_ids': crumbs}


# --- question pages ------------------------------------------------------------

def _question_block(soup: BeautifulSoup) -> Optional[Tag]:
    return soup.find('div', class_=re.compile(r'^ilc_question_(?!Standard)'))


def _page_extras(soup: BeautifulSoup):
    """Page content placed before and after the question block (figures, notes)."""
    std = soup.find('div', class_='ilc_question_Standard')
    before, after = [], []
    if std is None or std.parent is None:
        return before, after
    seen = False
    for sib in std.parent.find_all(recursive=False):
        if sib is std:
            seen = True
            continue
        if sib.name == 'div' and not sib.get('class') and (sib.get_text(strip=True) or sib.find('img')):
            (after if seen else before).append(sib)
    return before, after


def _is_content_image(img: Tag) -> bool:
    return '/data/' in (img.get('src') or '')


def _full_size(src: str) -> str:
    return re.sub(r'/thumb\.', '/', urljoin(STUDON_BASE, _html.unescape(src)))


def content_image_urls(html: str) -> List[str]:
    """Full-size URLs (with their current access token) of the images a question page shows."""
    soup = BeautifulSoup(html, 'html.parser')
    blocks = []
    q = _question_block(soup)
    before, after = _page_extras(soup)
    blocks = before + ([q] if q else []) + after
    urls: List[str] = []
    for block in blocks:
        for img in block.find_all('img'):
            if _is_content_image(img):
                url = _full_size(img['src'])
                if url not in urls:
                    urls.append(url)
    return urls


def _md(node, image_ref: Callable[[str], str]) -> str:
    """Markdown for a node. Selects become `[ a | **b** ✓ | c ]`, images `![](…)`."""
    if isinstance(node, Comment):
        return ''
    if isinstance(node, NavigableString):
        return re.sub(r'\s+', ' ', str(node))
    if not isinstance(node, Tag) or node.name in ('script', 'style'):
        return ''
    classes = node.get('class') or []
    if 'ilc_qimgd_ImageDetailsLink' in classes:
        return ''
    if node.name == 'select':
        options = []
        for o in node.find_all('option'):
            if o.get('value') == '-1':
                continue
            text = o.get_text(' ', strip=True)
            options.append(f'**{text}** ✓' if o.has_attr('selected') else text)
        return ' [ ' + ' | '.join(options) + ' ] '
    if node.name == 'input':
        kind = node.get('type', 'text')
        if kind in ('checkbox', 'radio'):
            return '[x] ' if node.has_attr('checked') else '[ ] '
        if kind == 'text':
            return f" [ {node.get('value') or '____'} ] "
        return ''
    if node.name == 'textarea':
        return f"\n\n> {node.get_text(strip=True) or '____'}\n\n"
    if node.name == 'img':
        return f'\n\n![]({image_ref(_full_size(node["src"]))})\n\n' if _is_content_image(node) else ''
    inner = ''.join(_md(c, image_ref) for c in node.children)
    if node.name in ('sub', 'sup'):
        return f'<{node.name}>{inner.strip()}</{node.name}>'
    if node.name in ('strong', 'b') and inner.strip():
        return f'**{inner.strip()}**'
    if node.name in ('em', 'i') and inner.strip():
        return f'*{inner.strip()}*'
    if node.name == 'br':
        return '\n'
    if node.name == 'hr':
        return '\n\n---\n\n'
    if node.name in ('p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'figure'):
        return '\n' + inner + '\n'
    if node.name in ('td', 'th'):
        return inner + ' '
    return inner


def _tidy(text: str) -> str:
    """Strip each line and keep at most one blank line between paragraphs."""
    out: List[str] = []
    blank = False
    for line in (l.strip() for l in text.split('\n')):
        if not line:
            blank = True
            continue
        if blank and out:
            out.append('')
        out.append(line)
        blank = False
    return '\n'.join(out).strip()


def _one_line(text: str) -> str:
    return re.sub(r'\s*\n+\s*', ' ', text).strip()


def parse_question(html: str, image_ref: Callable[[str], str] = lambda url: url) -> Dict:
    """One question page → title, kind, kind_label, markdown body and an HTML fragment.

    *image_ref* maps a full-size image URL to the reference written into the
    output (a local path after the caller downloaded it).
    """
    soup = BeautifulSoup(html, 'html.parser')
    heading = soup.find('h1', class_='ilc_page_title_PageTitle')
    title = heading.get_text(' ', strip=True) if heading else ''
    q = _question_block(soup)
    if q is None:
        raise ValueError('no question block on this page')
    kind = next(c for c in q['class'] if c.startswith('ilc_question_')).replace('ilc_question_', '')
    before, after = _page_extras(soup)
    stem = q.find('div', class_='ilc_qtitle_Title')

    body: List[str] = []
    if before:
        body += [_tidy(''.join(_md(b, image_ref) for b in before)), '']
    if stem:
        body += [_tidy(_md(stem, image_ref)), '']

    pairs: List[tuple] = []
    def_ids: Dict[str, str] = {}
    term_ids: Dict[str, str] = {}
    if kind in ('MultipleChoice', 'SingleChoice'):
        for answer in q.find_all('div', class_='ilc_qanswer_Answer'):
            box = answer.find('input')
            label = answer.find('label')
            if box is None or label is None:
                continue
            mark = '[x]' if box.has_attr('checked') else '[ ]'
            body.append(f'- {mark} {_one_line(_tidy(_md(label, image_ref)))}')
    elif kind == 'KprimChoice':
        body += ['| Aussage | Deine Wahl |', '|---|---|']
        for row in q.find_all('div', class_='ilc_qanswer_Answer'):
            radios = row.find_all('input')
            if not radios:
                continue
            cols = row.find_all('div', recursive=False)
            statement = _one_line(_tidy(_md(cols[-1], image_ref)))
            choice = '–'
            for r in radios:
                if r.has_attr('checked'):
                    choice = 'richtig' if r.get('value') == '1' else 'falsch'
            body.append(f'| {statement} | {choice} |')
    elif kind == 'MatchingQuestion':
        definitions = q.find_all('div', attrs={'data-type': 'definition'})
        terms = q.find_all('div', attrs={'data-type': 'term'})
        def_ids = {d['data-id']: f'D{i}' for i, d in enumerate(definitions, 1)}
        term_ids = {t['data-id']: f'T{i}' for i, t in enumerate(terms, 1)}
        body.append('Ziele:')
        for d in definitions:
            part = d.find('div', class_='ilMatchingQuestionDefinition') or d
            body.append(f"- {def_ids[d['data-id']]}: {_one_line(_tidy(_md(part, image_ref)))}")
        body += ['', 'Zum Zuordnen:']
        for t in terms:
            body.append(f"- {term_ids[t['data-id']]}: {_one_line(_tidy(_md(t, image_ref)))}")
        pairs = re.findall(r"addMatching\('(\d+)',\s*'(\d+)'\)", html)
        if pairs:
            body += ['', 'Deine Zuordnung: ' + ', '.join(
                f'{def_ids.get(d, d)} ← {term_ids.get(t, t)}' for d, t in pairs)]
    else:
        answers = q.find('div', class_=re.compile(r'\bilc_answers\b|\bilAssClozeTest\b'))
        if answers is None:
            answers = q
            if stem:
                stem.extract()
        body.append(_tidy(_md(answers, image_ref)))
    if after:
        body += ['', _tidy(''.join(_md(a, image_ref) for a in after))]

    return {
        'title': title,
        'kind': kind,
        'kind_label': KIND_LABELS.get(kind, kind),
        'markdown': '\n'.join(body).strip(),
        'html': _html_fragment(before, q, after, image_ref, def_ids, term_ids, pairs),
    }


def _html_fragment(before, q, after, image_ref, def_ids, term_ids, pairs) -> str:
    """The question as StudOn shows it: inputs disabled, scripts gone, images local."""
    blocks = before + [q] + after
    for block in blocks:
        for img in block.find_all('img'):
            if _is_content_image(img):
                img['src'] = image_ref(_full_size(img['src']))
                for attr in ('width', 'height', 'style'):
                    img.attrs.pop(attr, None)
            else:
                img.decompose()
        for a in block.find_all(class_='ilc_qimgd_ImageDetailsLink'):
            a.unwrap()
        for el in block.find_all(['input', 'select', 'textarea']):
            el['disabled'] = 'disabled'
        for el in block.find_all(['script', 'button']):
            el.decompose()
        for c in block.find_all(string=lambda s: isinstance(s, Comment)):
            c.extract()
    for el in q.find_all('div', attrs={'data-type': 'definition'}):
        el.insert(0, BeautifulSoup(f'<span class="tag">{def_ids.get(el["data-id"], "")}</span>', 'html.parser'))
    for el in q.find_all('div', attrs={'data-type': 'term'}):
        el.insert(0, BeautifulSoup(f'<span class="tag">{term_ids.get(el["data-id"], "")}</span>', 'html.parser'))
    extra = ''
    if pairs:
        rows = ''.join(f'<tr><td>{def_ids.get(d, d)}</td><td>← {term_ids.get(t, t)}</td></tr>' for d, t in pairs)
        extra = f'<p class="note">Deine Zuordnung:</p><table class="pairs">{rows}</table>'
    return ''.join(str(b) for b in blocks) + extra


# --- output ----------------------------------------------------------------------

def render_markdown(title: str, source_url: str, fetched_at: str, questions: List[Dict]) -> str:
    """One Markdown file: a header, then each question with its status and body."""
    parts = [
        f'# {title}\n',
        f'Testdurchlauf mit {len(questions)} Fragen, geladen am {fetched_at}. '
        f'Quelle: {source_url}\n',
        'Markiert ist **deine aktuelle Auswahl** im Testdurchlauf, nicht die Musterlösung. '
        'Lücken: `[ a | **b** ✓ | c ]` heißt b ist ausgewählt.\n',
    ]
    for q in questions:
        status = 'beantwortet' if q.get('answered') else 'noch offen'
        if q.get('marked'):
            status += ', markiert'
        parts.append(f"---\n\n## {q['nr']}. {q['title']} · {q['kind_label']}\n\n"
                     f"*Status: {status}*\n\n{q['markdown']}\n")
    return '\n'.join(parts)


_CSS = '''body{font-family:system-ui,sans-serif;max-width:900px;margin:0 auto;padding:16px;background:#fff;color:#1a1a1a;line-height:1.5}
section{border-top:1px solid #ccc;padding:12px 0 20px}h2 small{font-weight:normal;color:#666;font-size:.7em}
img{max-width:100%;height:auto}.draggable img,.droparea img,.ilc_qanswer_Answer label img{max-width:340px}
.ilc_qanswer_Answer{display:flex;gap:8px;align-items:flex-start;margin:4px 0}.ilAssClozeTest,.ilAssClozeTest .ilc_qanswer_Answer{display:block}
select{font-size:1em}.tag{display:inline-block;background:#ddd;border-radius:4px;padding:0 6px;margin-right:6px;font-weight:bold}
.droparea,.draggable{border:1px solid #ddd;border-radius:6px;padding:6px;margin:6px 0}.note{color:#555}
table.pairs td{border:1px solid #ccc;padding:2px 10px}
@media (prefers-color-scheme: dark){body{background:#161616;color:#e6e6e6}.tag{background:#444}h2 small,.note{color:#aaa}}'''


def render_html(title: str, questions: List[Dict]) -> str:
    """One self-contained HTML page (images by relative path) that shows the questions as on StudOn."""
    sections = []
    for q in questions:
        status = 'beantwortet' if q.get('answered') else 'noch offen'
        sections.append(f"<section><h2>{q['nr']}. {_html.escape(q['title'])} "
                        f"<small>{_html.escape(q['kind_label'])} · {status}</small></h2>{q['html']}</section>")
    return ('<!doctype html><html lang="de"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{_html.escape(title)}</title><style>{_CSS}</style></head><body>'
            f'<h1>{_html.escape(title)}</h1><p>Markiert ist deine aktuelle Auswahl, nicht die Musterlösung.</p>'
            + ''.join(sections) + '</body></html>')
