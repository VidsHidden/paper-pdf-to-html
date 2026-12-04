# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = [
#   "pymupdf==2.1", "pymupdf4llm==2.1", "pymupdf-layout==2.1",
#   "beautifulsoup4==4.15.0", "markdown-it-py==4.0.0", "playwright==1.65.2"
# ]
# ///
"""Build a portable English or English/Simplified Chinese paper reader."""
import argparse
import json
from hashlib import sha256
from html import escape
from pathlib import Path
import re
import sys

from bs4 import BeautifulSoup, NavigableString, Tag

from translate import MARKER, cache_path, chrome_path, is_valid, read_translations, store, translate
from models import prepare as prepare_models
from api_translate import Config, translate_api

ASSETS=Path(__file__).resolve().parents[1]/'assets'
NODES='header h1,h2,h3,h4,h5,h6,p,figcaption,th,td,li'
TECH=re.compile(r'(?<![A-Za-z0-9])(?:\d+(?:[.,]\d+)*(?:[–-]\d+(?:\.\d+)?)?\s*(?:°C|[μµnmp]?[lLgMsV]|nm|μm|µm|kDa|rpm|mmHg|h|min|%)\b|\d+(?:\.\d+)?\s*%|[⁰¹²³⁴⁵⁶⁷⁸⁹]+[A-Z]|[A-Za-z][A-Za-z0-9_]*(?<=\d)[A-Za-z0-9_]*)(?![A-Za-z0-9\]])')
FIG=re.compile(r'(?:(Extended\s+Data|Supplementary|Supporting|扩展数据|补充)\s*)?(Fig(?:ure)?\.?|Table|图|表)\s*([A-Z]?\d+)([a-z]?)',re.I)
CAPTION_TITLE={
  'abstract':'摘要','introduction':'引言','methods':'方法','materials and methods':'材料与方法',
  'results':'结果','discussion':'讨论','conclusions':'结论','conclusion':'结论',
  'references':'参考文献','acknowledgements':'致谢','acknowledgments':'致谢',
  'data availability':'数据可用性','code availability':'代码可用性',
}
def fig_id(match):
    prefix,kind,number,_panel = match.groups()
    prefixes={'扩展数据':'extended data','补充':'supplementary'}
    prefix=prefixes.get(prefix,prefix)
    kind='table' if kind.casefold() in ('table','表') else 'figure'
    return '-'.join(x.lower().replace(' ','-') for x in (prefix,kind,number) if x)

def link_in_prose(text, ids):
    output=[]
    last=0
    for match in FIG.finditer(text):
        anchor=fig_id(match)
        if anchor not in ids:
            continue
        output.append(escape(text[last:match.start()]))
        output.append(f'<a class="figref" href="#{anchor}">{escape(match.group())}</a>')
        last=match.end()
    return ''.join(output)+escape(text[last:])

def article_dom(work):
    return BeautifulSoup((work/'article.html').read_text(encoding='utf-8'),'html.parser')

def nodes(dom):
    return [n for n in dom.select(NODES) if not n.select(NODES)
            and not n.find_parent(['pre','code'])
            and not n.find_parent('figure', class_='source-page')
            and re.search('[A-Za-z]{2,}',n.get_text())]

def translation_rows(dom):
    result=[]
    in_refs=False
    section=""
    numbered = {id(item) for group in numbered_references(dom) for item in group.find_all('li')}
    for node in nodes(dom):
        if id(node) in numbered:
            continue
        plain=node.get_text(' ',strip=True)
        if re.fullmatch('h[2-6]',node.name):
            section=plain
            in_refs=plain.lower() in ('references','bibliography','literature cited')
        elif in_refs and node.name in ('p','li'):
            continue
        protected=[]
        def save(html):
            protected.append(html)
            return f'[Z{len(protected)}]'
        def flatten(child):
            if isinstance(child,NavigableString):
                return TECH.sub(lambda m:' '+save(escape(m.group()))+' ',str(child))
            if not isinstance(child,Tag):
                return ''
            if child.name in ('a','sup','sub','math','code'):
                return save(str(child))
            if child.name=='br':
                return ' '
            return ''.join(flatten(c) for c in child.children)
        text=re.sub(r'\s+',' ',''.join(flatten(c) for c in node.children)).strip()
        if not text:
            continue
        # Include inline-token contents in the key so corrections and retries cannot reuse stale text.
        identity=sha256((text+'\0'+'\0'.join(protected)).encode()).hexdigest()[:16]
        result.append({'id':identity,'role':node.name,'text':text,'section':section,'protected':protected,'node':node})
    return result

def prepare_job(work):
    rows=translation_rows(article_dom(work))
    data=[{k:v for k,v in row.items() if k!='node'} for row in rows]
    store(work/'translation-input.json',data)
    return data


def normalize_source(work):
    """Repair source structure once, before computing translation identities."""
    dom = article_dom(work)
    normalize_breaks(dom)
    flatten_fake_tables(dom)
    split_numbered_references(dom)
    label_implicit_references(dom)
    label_first_page_abstract(dom)
    if not dom.select_one('.abstract'):
        hoist_front_matter(dom)
    join_broken_paragraphs(dom)
    path = work / 'article.html'
    pending = path.with_suffix('.pending')
    pending.write_text(str(dom), encoding='utf-8')
    pending.replace(path)


def label_first_page_abstract(dom):
    """Make an unlabeled abstract navigable when it follows submission metadata."""
    first = dom.find(id='page-1')
    if first is None or dom.find(lambda tag: tag.name in ('h2','h3','h4') and
                                 tag.get_text(' ', strip=True).casefold() in ('abstract','summary')):
        return
    previous = []
    for node in first.find_next_siblings(limit=14):
        if node.get('id') == 'page-2':
            break
        text = node.get_text(' ', strip=True)
        if node.name == 'p' and len(text)>400 and re.search(r'\bPublished online:', ' '.join(previous), re.I):
            heading = dom.new_tag('h2')
            heading.string = 'Abstract'
            node.insert_before(heading)
            for candidate in first.find_next_siblings():
                if candidate.get('id') == 'page-2':
                    break
                if candidate is heading or candidate is node:
                    continue
                label = candidate.get_text(' ', strip=True)
                if candidate.name == 'blockquote' or re.match(r'^(?:Accepted|Received|Published online):',label):
                    heading.insert_before(candidate.extract())
                elif candidate.name == 'p' and label.casefold() == 'check for updates':
                    candidate.decompose()
            panel = dom.new_tag('section', attrs={'class':'abstract'})
            heading.insert_before(panel)
            panel.append(heading.extract())
            panel.append(node.extract())
            return
        previous.append(text)

def split_pair(dom,node,target):
    orig=dom.new_tag('span',attrs={'lang':'en','class':'source-text'})
    zh=dom.new_tag('span',attrs={'lang':'zh-Hans','class':'translation-text'})
    for child in list(node.contents):
        orig.append(child.extract())
    for child in list(BeautifulSoup(target,'html.parser').contents):
        zh.append(child.extract())
    node.append(orig)
    node.append(zh)
    node['class']=(node.get('class') or [])+['parallel']

def target_html(row, text, ids):
    if not is_valid(text,row):
        raise ValueError(f'Missing or invalid translation for {row["id"]}: {row["text"][:80]}')
    result=[]
    last=0
    for mark in MARKER.finditer(text):
        result.append(link_in_prose(text[last:mark.start()],ids))
        result.append(row['protected'][int(mark[1])-1])
        last=mark.end()
    result.append(link_in_prose(text[last:],ids))
    return ''.join(result)

def add_links(dom, ids):
    for n in dom.select('p,li'):
        for node in list(n.find_all(string=True)):
            if node.find_parent(['a','code','sup','sub']):
                continue
            html=link_in_prose(str(node),ids)
            if '<a ' in html:
                node.replace_with(*list(BeautifulSoup(html,'html.parser').contents))

def add_reference_links(dom,numbers):
    if not numbers:
        return
    for sup in dom.select('p sup,figcaption sup'):
        if sup.find_parent(['blockquote','header']):
            continue
        text=sup.get_text()
        following=sup.find_next_sibling(string=True)
        if following and re.match(r'^(?:[CNOHPS]|Cl|Ca|Na)(?:\b|[−-])',str(following).lstrip()):
            continue
        if not re.fullmatch(r'[\d,–\- ]+',text) or sup.find('a'):
            continue
        def link(m):
            target=numbers.get(int(m[0]))
            return f'<a class="cite" href="#{target}">{m[0]}</a>' if target else m[0]
        content=re.sub(r'\d+',link,text)
        sup.clear()
        sup.extend(BeautifulSoup(content,'html.parser').contents)

REF_TITLES={'references','bibliography','literature cited','参考文献'}
REF_START=re.compile(r'(?<=[.;])\s*(?=(?:(?:de|van|von|der|den|di|da|la|le|del|dos|du)\s+)?[A-Z][A-Za-zÀ-ÿ\'’\-]+,\s+[A-Z]\.)')
REF_HAS_YEAR=re.compile(r'\((?:19|20)\d{2}[a-z]?\)')
REF_YEAR=re.compile(r'\((?:19|20)\d{2}[a-z]?\)')
REF_SURNAME=re.compile(r'([A-Z][A-Za-zÀ-ÿ\'’\-]+),\s+[A-Z]\.')
CITE=re.compile(r'([A-Z][A-Za-zÀ-ÿ\'’\-]+(?:\s+(?:et\s+al\.|and\s+[A-Z][A-Za-zÀ-ÿ\'’\-]+|&\s*[A-Z][A-Za-zÀ-ÿ\'’\-]+))?[,，]\s*(?:19|20)\d{2}[a-z]?)')

def structure_references(dom):
    """Split the bibliography into addressable entries keyed by author, year and number."""
    numbered = numbered_references(dom)
    heading=None
    for node in dom.find_all(['h2','h3','h4','h5','h6']):
        label=node.select_one('.source-text') or node
        if label.get_text(' ',strip=True).lower() in REF_TITLES:
            heading=node
            break
    body=[]
    if numbered:
        body = numbered
    elif heading is not None:
        for sibling in heading.find_next_siblings():
            if re.fullmatch(r'h[1-6]',sibling.name or ''):
                break
            # Only extract blocks that the bibliography parser consumes.
            # Publisher PDFs can place numbered figure plates after the references.
            if sibling.name in ('p', 'li', 'ol', 'ul') and 'page-anchor' not in sibling.get('class', []):
                body.append(sibling)
    else:
        return {}, {}
    entries=[]
    for node in body:
        if node.name=='ol':
            start=int(node.get('start',1))
            for offset,item in enumerate(node.find_all('li',recursive=False)):
                entries.append((start+offset,item.get_text(' ',strip=True)))
        elif node.name=='ul':
            for item in node.find_all('li',recursive=False):
                entries.append((None,item.get_text(' ',strip=True)))
        elif node.name in ('p','li'):
            merged=[]
            for part in REF_START.split(node.get_text(' ',strip=True)):
                part=part.strip()
                if not part:
                    continue
                # a piece without a year is a title fragment, not a citation
                if merged and not REF_HAS_YEAR.search(part):
                    merged[-1]=f'{merged[-1]} {part}'
                else:
                    merged.append(part)
            keep=re.compile(r'^(?:de|van|von|der|den|di|da|la|le|del|dos|du)\s+[A-Z]',re.I)
            for part in merged:
                if entries and part[:1].islower() and not keep.match(part):
                    previous=entries[-1][1]
                    entries[-1]=(entries[-1][0],f'{previous} {part}')
                else:
                    entries.append((None,part))
    entries=[(number,re.sub(r'\s+',' ',text).strip()) for number,text in entries if text.strip()]
    if not entries:
        return {},{}
    implicit = bool(numbered)
    if implicit:
        destinations = [item for node in body for item in node.find_all('li', recursive=False)]
    else:
        marker = dom.new_tag('div')
        heading.insert_after(marker)
        for node in body:
            node.extract()
    index={}
    numbers={}
    used=set()
    for position,(number,entry) in enumerate(entries,1):
        surnames=REF_SURNAME.findall(entry)
        year=REF_YEAR.search(entry)
        slug='-'.join(x for x in ((surnames[0].lower() if surnames else ''),
                                  (year.group()[1:5] if year else '')) if x) or str(position)
        slug=re.sub(r'[^a-z0-9-]+','-',slug)
        base=slug
        n=1
        while slug in used:
            n+=1
            slug=f'{base}-{n}'
        used.add(slug)
        anchor=f'ref-{slug}'
        node=dom.new_tag('p',attrs={'class':'ref-entry','id':anchor})
        node.string=entry
        if implicit:
            item = destinations[position-1]
            item['id'] = anchor
            item['class'] = ['ref-entry']
        else:
            marker.insert_before(node)
        if number is not None:
            numbers[number]=anchor
        if surnames:
            index.setdefault(surnames[0].lower(),anchor)
        if year:
            for surname in surnames[:2]:
                index.setdefault(f'{surname.lower()}-{year.group()[1:5]}',anchor)
    if not implicit:
        marker.decompose()
    return index,numbers


def numbered_references(dom):
    """Recognize a publisher's unheaded, numbered bibliography."""
    return [ol for ol in dom.find_all('ol')
            if (items := ol.find_all('li', recursive=False))
            and all(re.search(r'\((?:[^()]{0,60},\s*)?(?:19|20)\d{2}[a-z]?\)',item.get_text(' ', strip=True))
                    or re.search(r'https?://(?:doi\.org|zenodo\.org)', item.get_text(' ', strip=True))
                    for item in items)]


def split_numbered_references(dom):
    for group in numbered_references(dom):
        number = int(group.get('start', 1))
        for item in list(group.find_all('li', recursive=False)):
            text = item.get_text(' ', strip=True)
            while (cut := re.search(
                    rf'(?<=\)\.)\s+{number+1}\.\s+(?=[A-ZÀ-Ý][\w’\'-]+,\s+[A-Z])',text)):
                first = dom.new_tag('li')
                first.string = text[:cut.start()]
                item.insert_before(first)
                text = text[cut.end():]
                item.string = text
                number += 1
            number += 1


def label_implicit_references(dom):
    previous = None
    for group in numbered_references(dom):
        sibling = group.find_previous_sibling()
        while sibling and 'page-anchor' in sibling.get('class', []):
            sibling = sibling.find_previous_sibling()
        if sibling is not previous and (not sibling or sibling.get_text(' ', strip=True).casefold() not in REF_TITLES):
            heading = dom.new_tag('h2')
            heading.string = 'References'
            group.insert_before(heading)
        previous = group

def link_citations(dom,index):
    if not index:
        return
    for node in dom.select('p,li,figcaption'):
        if node.find_parent('p') or node.select_one('.ref-entry'):
            continue
        for text in list(node.find_all(string=True)):
            if text.find_parent(['a','sup','code']) or text.find_parent('p',class_='ref-entry'):
                continue
            value=str(text)
            if not CITE.search(value):
                continue
            pieces=[]; last=0
            for match in CITE.finditer(value):
                phrase=match.group(1)
                surname=re.split(r'[\s,，]',phrase,1)[0].strip()
                year=re.search(r'(?:19|20)\d{2}',phrase)
                target=index.get(f'{surname.lower()}-{year.group()}') if year else None
                target=target or index.get(surname.lower())
                if not target:
                    continue
                pieces.append(escape(value[last:match.start()]))
                pieces.append(f'<a class="cite" href="#{target}">{escape(phrase)}</a>')
                last=match.end()
            if not pieces:
                continue
            pieces.append(escape(value[last:]))
            text.replace_with(*list(BeautifulSoup(''.join(pieces),'html.parser').contents))

def label_captions(dom):
    for figure in dom.select('figure'):
        caption=figure.select_one('figcaption')
        if not caption:
            continue
        first=next((c for c in caption.children if isinstance(c,NavigableString) and str(c).strip()),None)
        if first is None:
            continue
        value=str(first)
        match=re.match(r'\s*(?:Figure|Fig\.?|Table|图|表)\s*[A-Z]?\d+[a-z]?(?:\.|。)?\s*',value,re.I)
        if not match:
            continue
        label=dom.new_tag('span',attrs={'class':'caption-label'})
        label.string=match.group().strip()
        rest=value[match.end():]
        if rest and not rest[0].isspace():
            rest=' '+rest
        first.replace_with(label, NavigableString(rest))

PANEL=re.compile(r'^\s*[（(]\s*[A-Z]\s*(?:[–\-—]\s*[A-Z])?\s*[)）]')
LEGEND=re.compile(r'^(?:[（(]?图例续下页[)）]?|[(（]?legend continued|see also (?:figure|table|fig\.))',re.I)

LEGEND_TEXT=re.compile(r'\s*\(legend continued on next page\)\s*|\s*（图例续下页）\s*')

def strip_legend(node):
    for text in list(node.find_all(string=True)):
        value=str(text)
        cleaned=LEGEND_TEXT.sub(' ',value)
        if cleaned!=value:
            text.replace_with(NavigableString(cleaned))

def gather_captions(dom):
    """Pull the legend paragraphs that trail a figure into that figure."""
    for figure in dom.select('figure'):
        if not figure.select_one('figcaption'):
            continue
        panels=[]
        node=figure
        while True:
            node=node.next_sibling
            if node is None:
                break
            if isinstance(node,Tag):
                if re.fullmatch(r'h[1-6]',node.name or '') or node.name in ('figure','table','details'):
                    break
                text=node.get_text(' ',strip=True) if node.name=='p' else ''
                if text and (PANEL.match(text) or LEGEND.search(text)):
                    panels.append(node)
        # "continued on next page" means the rest of the legend sits after the
        # page break; keep collecting panel paragraphs until the next plate.
        if panels and LEGEND.search(panels[-1].get_text(' ',strip=True)):
            node=panels[-1]
            while True:
                node=node.next_sibling
                if node is None:
                    break
                if not isinstance(node,Tag):
                    continue
                if node.name in ('figure','table','details'):
                    break
                if node.name!='p':
                    continue
                text=node.get_text(' ',strip=True)
                if not PANEL.match(text):
                    break
                panels.append(node)
            # The tail usually sits right above the next plate, after the body text.
            anchor=None
            heading=None
            node=panels[-1]
            while True:
                node=node.next_sibling
                if node is None:
                    break
                if not isinstance(node,Tag):
                    continue
                if node.name in ('figure','table','details'):
                    anchor=node
                    break
                if heading is None and re.fullmatch(r'h[2-6]',node.name or ''):
                    heading=node
            anchor=anchor or heading
            probe=anchor
            tail=[]
            while probe is not None:
                probe=probe.previous_sibling
                if probe is None:
                    break
                if not isinstance(probe,Tag):
                    continue
                if 'page-anchor' in (probe.get('class') or []):
                    continue
                if probe.name=='p' and probe not in panels:
                    text=probe.get_text(' ',strip=True)
                    if PANEL.match(text) or re.match(r'^[a-z(]',text):
                        tail.insert(0,probe)
                        continue
                break
            panels.extend(tail)
        if not panels:
            continue
        for node in panels:
            strip_legend(node)
        body=dom.new_tag('div',attrs={'class':'caption-body'})
        for node in panels:
            node.extract()
            body.append(node)
        figure.append(body)

META_START=re.compile(r'^(?:Correspondence|Received|Accepted|Published|These authors|Keywords?|Electronic supplementary|[©(])',re.I)

def is_meta_block(block):
    text=block.get_text(' ',strip=True)
    if not text:
        return False
    if block.name=='blockquote' and re.match(r'^\d\s*[A-Z]',text):
        return True
    return bool(META_START.match(text))

def hoist_front_matter(dom):
    """Move affiliation and submission blocks above the running text."""
    article=dom.select_one('article') or dom
    blocks=[child for child in article.children if isinstance(child,Tag)]
    metas=[block for block in blocks[:40] if is_meta_block(block)]
    if not metas:
        return
    anchor=None
    for index,block in enumerate(blocks):
        if block.name in ('h1','h2') and block not in metas:
            for follower in blocks[index+1:index+4]:
                if follower.name=='p' and follower not in metas:
                    anchor=follower
            break
    if anchor is None:
        return
    for block in metas:
        block.extract()
    for block in reversed(metas):
        anchor.insert_after(block)

def flatten_fake_tables(dom):
    """Turn one-cell boxes full of prose back into paragraphs.

    A layout model sometimes reports a text panel (the abstract, an author
    box) as a table, which then renders in a monospaced grid.
    """
    for figure in dom.select('figure'):
        table=figure.select_one('table')
        if table is None:
            continue
        cells=[(cell,cell.get_text(' ',strip=True)) for cell in table.select('td,th')]
        cells=[(cell,text) for cell,text in cells if text]
        if not cells:
            continue
        total=sum(len(text) for _,text in cells)
        cell,text=max(cells,key=lambda item:len(item[1]))
        if len(text)<200 or len(text)<total*.7:
            continue
        paragraph=dom.new_tag('p')
        for child in list(cell.contents):
            paragraph.append(child.extract())
        figure.replace_with(paragraph)

def join_broken_paragraphs(dom):
    """Re-join paragraphs a column break cut in half."""
    terminal=re.compile(r'[.!?。！？:：；;）)\]]$')
    def continuation(node):
        following = node.find_next_sibling()
        while following and (following.name == 'figure' or 'page-anchor' in following.get('class', [])):
            following = following.find_next_sibling()
        return following
    for paragraph in list(dom.select('p')):
        if paragraph.parent is not dom or is_meta_block(paragraph):
            continue
        following=continuation(paragraph)
        while following is not None and following.name=='p':
            head=paragraph.get_text(' ',strip=True)
            tail=following.get_text(' ',strip=True)
            continues = (re.match(r'^\(?[a-z]',tail)
                         or (head.count('(')>head.count(')') and re.match(r'^(?:Table|Fig\.) \d',tail))
                         or (re.search(r'\b\d+[A-Z]$',head) and re.match(r'^[A-Z][a-z]+ [a-z]',tail)))
            if len(head)<75 or terminal.search(head) or not continues or is_meta_block(following):
                break
            source=paragraph.select_one(':scope > .source-text')
            target=paragraph.select_one(':scope > .translation-text')
            next_source=following.select_one(':scope > .source-text')
            next_target=following.select_one(':scope > .translation-text')
            if source and target and next_source and next_target:
                # bilingual blocks carry one pair of spans each; merge per language
                source.append(NavigableString(' '))
                target.append(NavigableString(' '))
                for child in list(next_source.contents):
                    source.append(child.extract())
                for child in list(next_target.contents):
                    target.append(child.extract())
            else:
                paragraph.append(NavigableString(' '))
                for child in list(following.contents):
                    paragraph.append(child.extract())
            following.decompose()
            following=continuation(paragraph)

def normalize_breaks(dom):
    """Replace soft line breaks inside prose.

    Table cells and narrow columns arrive with a <br> per source line. Join a
    break with no space when it clearly split a word, otherwise turn it into
    a space.
    """
    for br in dom.select('br'):
        before=br.previous_sibling
        after=br.next_sibling
        prev_text=str(before)[-1:] if isinstance(before,NavigableString) else ''
        next_text=str(after)[:1] if isinstance(after,NavigableString) else ''
        glue = prev_text in '-–—' and next_text.islower()
        br.replace_with(NavigableString('' if glue else ' '))

REVIEW_REASONS={
    'short':'very short paragraph',
    'double-space':'double spaces in text',
    'no-terminal':'paragraph does not end with punctuation',
    'repeat':'identical neighbouring paragraphs',
    'digit':'standalone number, likely a page number',
    'long-word':'unusually long token, possibly glued words',
}

def review_html(html):
    return review_units(BeautifulSoup(html,'html.parser'))

def review_units(dom):
    """Collect text units a human or model should look at."""
    items=[]
    mode=getattr(dom.body,'attrs',{}).get('data-mode','en') if dom.body else 'en'
    langs = ('en','zh') if mode=='both' else ('zh',) if mode in ('zh','zh-Hans') else ('en',)
    for lang in langs:
        items.extend(review_language(dom, lang))
    return items


def review_language(dom, lang):
    chosen = '.translation-text' if lang == 'zh' else '.source-text'
    previous=''
    for index,node in enumerate(dom.select('main p, main li, main figcaption, #rail figcaption')):
        unit = node.select_one(':scope > ' + chosen) or node
        text=re.sub(r'\s+',' ',unit.get_text(' ',strip=True))
        if not text or node.get('class') == ['ref-entry'] or node.find_parent(class_='ref-entry'):
            continue
        reasons=[]
        meta=bool(META_START.match(text)) or bool(re.match(r'^\d\s*[A-Z]',text)) or text.count(',')>=6
        if meta:
            previous=text
            continue
        if len(text)<(15 if lang=='zh' else 45) and node.name=='p':
            reasons.append('short')
        if '  ' in unit.get_text():
            reasons.append('double-space')
        if node.name=="p" and len(text)>120 and not re.search(r'[.!?。！？:：；;]$',text):
            reasons.append('no-terminal')
        if text==previous:
            reasons.append('repeat')
        if re.fullmatch(r'\d{1,4}',text):
            reasons.append('digit')
        if re.search(r'[A-Za-z]{41,}',text):
            reasons.append('long-word')
        if reasons:
            yield {'index':index,'language':lang,'reasons':reasons,'text':text[:400]}
        previous=text

def load_polish(work):
    path=work/'polish.json'
    if not path.is_file():
        return []
    fixes=json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(fixes,list):
        raise ValueError('polish.json must hold a list of {find, replace} objects.')
    return fixes

def apply_patch(work,patch_path):
    fixes=json.loads(patch_path.read_text(encoding='utf-8'))
    if not isinstance(fixes,list):
        raise ValueError('The patch file must hold a list of {find, replace} objects.')
    target=work/'polish.json'
    merged=load_polish(work)
    for entry in fixes:
        if not isinstance(entry,dict) or not isinstance(entry.get('find'),str) or not entry['find'] or not isinstance(entry.get('replace'),str):
            raise ValueError('Each patch requires a nonempty find string and a replace string.')
        if entry not in merged:
            merged.append(entry)
    store(target, merged)
    print(f'{len(merged)} fixes recorded in {target}')

def place_figures(dom):
    """Leave a slot at the section that first mentions each plate; return the plates."""
    article=dom.select_one('article') or dom
    plates=[tag for tag in article.find_all('figure')
            if re.fullmatch(r'(?:(?:extended-data|supplementary|supporting)-)?(?:figure|table)-[a-z]?\d+[a-z]?',tag.get('id',''))]
    kept=[]
    for plate in plates:
        identifier=plate['id']
        blocks=[child for child in article.children if isinstance(child,Tag)]
        if plate not in blocks:
            continue
        position=None
        for index,block in enumerate(blocks):
            if block is plate or block.name in ('figure','h1'):
                continue
            for match in FIG.finditer(block.get_text(' ',strip=True)):
                if fig_id(match)==identifier:
                    position=index
                    break
            if position is not None:
                break
        slot=dom.new_tag('div',attrs={'class':'fig-slot','id':f'slot-{identifier}','data-fig':identifier})
        if position is None:
            plate.insert_before(slot)
        else:
            following=blocks[position+1:]
            heading=next((child for child in following if re.fullmatch(r'h[2-6]',child.name or '')),None)
            if heading is None:
                plate.insert_before(slot)
            else:
                heading.insert_before(slot)
        # A cross-page caption can contain a PDF page marker. Keep its anchor
        # at the plate's original location in the article, not in the figure rail.
        for page_anchor in list(plate.select('.page-anchor')):
            plate.insert_before(page_anchor.extract())
        plate.extract()
        kept.append(plate)
    return kept

def render(work,output,translation,mode):
    dom=article_dom(work)
    title=dom.h1.get_text(strip=True)
    translations=read_translations(translation) if translation else {}
    bilingual=translation is not None
    if bilingual and mode not in ('en','zh','both'):
        raise ValueError('Unknown reader language mode.')
    anchor_ids={n['id'] for n in dom.select('[id]')}
    primary=[]
    for i,h in enumerate(dom.select('h2,h3,h4,h5,h6'),1):
        anchor=f'section-{i}'
        h['id']=anchor
        label=h.get_text(' ',strip=True)
        if label.lower() in CAPTION_TITLE:
            h.name='h2'
            primary.append(h)
    headings=[h for h in dom.select('h2,h3,h4,h5,h6') if h in primary or h.name in ('h2','h3','h4')][:32]
    if bilingual:
        for row in translation_rows(dom):
            if row['role'] in ('h2','h3','h4','h5','h6') and row['text'].lower() in CAPTION_TITLE:
                value=CAPTION_TITLE[row['text'].lower()]
            else:
                value=translations.get(row['id'],'')
            split_pair(dom,row['node'],target_html(row,value,anchor_ids))
    add_links(dom,anchor_ids)
    reference_index,reference_numbers=structure_references(dom)
    add_reference_links(dom,reference_numbers)
    link_citations(dom,reference_index)
    for node in dom.select('p, li'):
        text=node.get_text(' ',strip=True)
        if re.search(r'https?://|[\w.+-]+@[\w-]+\.[\w.]+',text):
            node['class']=(node.get('class') or [])+['plain']
    # structural passes rely on plain text blocks; bilingual documents carry
    # paired spans, so they are left to the review loop instead
    if not bilingual and not (work/'source-normalized.json').exists():
        join_broken_paragraphs(dom)
        hoist_front_matter(dom)
    normalize_breaks(dom)
    flatten_fake_tables(dom)
    label_captions(dom)
    gather_captions(dom)
    plates=place_figures(dom)
    rail=''.join(str(plate) for plate in plates)
    labels=[]
    for heading in headings:
        translated=heading.select_one('.translation-text')
        label=heading.select_one('.source-text') or heading
        line=escape(label.get_text(' ',strip=True))
        if translated:
            line='<span class="source-text" lang="en">'+line+'</span><span class="translation-text" lang="zh-Hans">'+escape(translated.get_text(' ',strip=True))+'</span>'
        labels.append(f'<a href="#{heading["id"]}">{line}</a>')
    control=''
    lang='en'
    if bilingual:
        if mode!='en':
            lang='zh-Hans'
        options=''.join(f'<option value="{val}"'+(' selected' if val==mode else '')+f'>{label}</option>'
            for val,label in [('en','English'),('zh','中文'),('both','中英对照')])
        control='<div class="language-control" lang="zh-Hans"><label for="reading-language">阅读语言</label><select id="reading-language">'+options+'</select></div>'
        note=dom.new_tag('p',attrs={'class':'translation-note note-zh','lang':'zh-Hans'})
        note.string='译文供阅读参考。图内文字、公式图和参考文献条目保留原文。'
        dom.header.append(note)
    nav=control+'<a class="brand" href="#top">'+(
        '<span class="source-text" lang="en">Contents</span><span class="translation-text" lang="zh-Hans">目录</span>' if bilingual else 'Contents'
        )+'</a><div class="nav-links">'+''.join(labels)+'</div>'
    css=(ASSETS/'reader.css').read_text()
    js=(ASSETS/'reader.js').read_text()
    result=f'''<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title><style>{css}</style></head>
<body id="top" class="no-js" data-mode="{mode if bilingual else 'en'}">
<input class="switch" type="checkbox" id="outline-switch" checked>
<input class="switch" type="checkbox" id="rail-switch" checked>
<input class="switch" type="radio" name="reading-size" id="size-0">
<input class="switch" type="radio" name="reading-size" id="size-1" checked>
<input class="switch" type="radio" name="reading-size" id="size-2">
<input class="switch" type="radio" name="rail-width" id="rail-w-0">
<input class="switch" type="radio" name="rail-width" id="rail-w-1" checked>
<input class="switch" type="radio" name="rail-width" id="rail-w-2">
<input class="switch" type="radio" name="rail-size" id="rail-size-0">
<input class="switch" type="radio" name="rail-size" id="rail-size-1" checked>
<input class="switch" type="radio" name="rail-size" id="rail-size-2">
<input class="switch" type="radio" name="rail-size" id="rail-size-3">
<div class="app">
<header class="topbar">
<label class="ctrl" for="outline-switch" title="收起或展开目录"><span aria-hidden="true">☰</span> 目录</label>
<span class="grow"></span>
<div class="fontctl" role="group" aria-label="字号">
<label class="sz sz-0" for="size-0" title="小字号">A</label>
<label class="sz sz-1" for="size-1" title="标准字号">A</label>
<label class="sz sz-2" for="size-2" title="大字号">A</label>
</div>
<div class="widthctl" role="group" aria-label="图表栏宽度">
<label class="w w-0" for="rail-w-0" title="窄">窄</label>
<label class="w w-1" for="rail-w-1" title="中">中</label>
<label class="w w-2" for="rail-w-2" title="宽">宽</label>
</div>
<label class="ctrl" for="rail-switch" title="收起或展开图表栏"><span aria-hidden="true">◫</span> 图表</label>
</header>
<div class="shell">
<nav id="outline" aria-label="Contents">{nav}</nav>
<main><article>{dom}</article></main>
<div class="rail-resizer" id="rail-resizer" role="separator" aria-orientation="vertical" aria-label="调整图表栏宽度" tabindex="0"></div>
<aside id="rail" aria-label="Figures and tables"><div class="rail-head"><span>图表 · FIGURES</span><div class="rail-size" role="group" aria-label="图表字号"><label class="rs-0" for="rail-size-0" title="图表字号：小">A</label><label class="rs-1" for="rail-size-1" title="图表字号：中">A</label><label class="rs-2" for="rail-size-2" title="图表字号：大">A</label><label class="rs-3" for="rail-size-3" title="图表字号：特大">A</label></div></div>{rail}</aside>
</div>
</div>
<div class="cite-pop" id="cite-pop" role="dialog" aria-label="参考文献" hidden></div>
<dialog aria-label="Enlarged figure"><button class="close" type="button">Close ×</button><div class="enlarged"></div></dialog>
<script>{js}</script></body></html>'''
    for entry in load_polish(work):
        find=entry.get('find')
        if not find or result.count(find)!=1:
            raise ValueError('Polish patch must match exactly once: '+repr(str(find)[:100]))
        result=result.replace(find,entry.get('replace',''),1)
    verify(result)
    output.parent.mkdir(parents=True,exist_ok=True)
    pending=output.with_suffix(output.suffix+'.tmp')
    pending.write_text(result,encoding='utf-8')
    pending.replace(output)

def verify(html):
    dom=BeautifulSoup(html,'html.parser')
    ids=[n['id'] for n in dom.select('[id]')]
    if len(ids)!=len(set(ids)):
        raise ValueError('Some anchors are duplicated.')
    pages = [n.get('id') for n in dom.select('.page-anchor')]
    if not pages or pages != [f'page-{i}' for i in range(1, len(pages)+1)]:
        raise ValueError('PDF page anchors are missing or out of order.')
    uniq=set(ids)
    if any(a['href'][1:] not in uniq for a in dom.select('a[href^="#"]')):
        raise ValueError('Some links point to missing anchors.')
    if dom.select('script[src],iframe,link[rel="stylesheet"]') or any(not img.get('src','').startswith('data:image/png;base64,') for img in dom.select('img')):
        raise ValueError('Reader contains external visual or script assets.')
    if any(any(len(n.select(':scope > .' + cls))!=1 for cls in ('source-text','translation-text'))
           for n in dom.select('article .parallel, #rail .parallel')):
        raise ValueError('A bilingual text block is incomplete.')
    return len(dom.select('.page-anchor')),len(dom.select('figure')),len(dom.select('article .translation-text'))

def selected_pages(spec):
    pages=set()
    for selection in spec.split(',') if spec else []:
        points=[int(p) for p in selection.split('-',1)]
        first,last=points[0],points[-1]
        if first<1 or first>last:
            raise ValueError(f'Invalid PDF page range: {selection}')
        pages.update(range(first,last+1))
    return pages

def cli():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='command',required=True)
    def extraction_options(cmd):
        cmd.add_argument('pdf',type=Path)
        cmd.add_argument('--work',type=Path,required=True)
        cmd.add_argument('--ocr',choices=['auto','off','force'],default='auto')
        cmd.add_argument('--ocr-language',default='eng')
        cmd.add_argument('--facsimile',help='Original page image only, e.g. 33-37')
    def translator_option(cmd):
        cmd.add_argument('--translator',choices=['local','api','deepseek'],default='local',
                         help='Simplified Chinese translation backend (default: local)')
    convert=commands.add_parser('convert')
    extraction_options(convert)
    translator_option(convert)
    convert.add_argument('output',type=Path)
    convert.add_argument('--mode',choices=['en','zh','both'],default='en')
    prep=commands.add_parser('prepare')
    extraction_options(prep)
    mt=commands.add_parser('translate')
    translator_option(mt)
    mt.add_argument('--work',type=Path,required=True)
    build=commands.add_parser('render')
    translator_option(build)
    build.add_argument('--work',type=Path,required=True)
    build.add_argument('output',type=Path)
    build.add_argument('--mode',choices=['en','zh','both'],default='both')
    build.add_argument('--translations',type=Path)
    rev=commands.add_parser('review',help='List text units worth a human or model pass')
    rev.add_argument('html',type=Path)
    rev.add_argument('--out',type=Path)
    app=commands.add_parser('apply',help='Apply a JSON list of find/replace fixes')
    app.add_argument('--work',type=Path,required=True)
    app.add_argument('patch',type=Path)
    commands.add_parser('models')
    commands.add_parser('deepseek-setup',help='Save a DeepSeek key using a masked Mac prompt')
    test=commands.add_parser('verify')
    test.add_argument('html',type=Path)
    args=parser.parse_args()
    if args.command=='review':
        items=review_html(args.html.read_text(encoding='utf-8'))
        out=args.out or args.html.with_suffix('.review.json')
        out.write_text(json.dumps(items,ensure_ascii=False,indent=2),encoding='utf-8')
        print(f'{len(items)} units need review -> {out}')
    elif args.command=='apply':
        apply_patch(args.work,args.patch)
        print(f'patched {args.work/"article.html"}')
    elif args.command=='models':
        prepare_models(cache_path(),chrome_path())
    elif args.command=='deepseek-setup':
        from deepseek_keychain import setup_key
        setup_key()
    elif args.command=='verify':
        print('pages=%d, figures/tables=%d, translated blocks=%d'%verify(args.html.read_text(encoding='utf-8')))
    else:
        needs_translation=args.command=='translate' or (args.command=='convert' and args.mode!='en')
        translator=getattr(args,'translator','local')
        api_config=None
        if needs_translation and translator=='api':
            api_config=Config.from_env()
        elif needs_translation and translator=='deepseek':
            api_config=Config.deepseek()
        translation_name={
            'local':'translations.json',
            'api':'translations-api.json',
            'deepseek':'translations-deepseek.json',
        }[translator]
        if args.command in ('prepare','convert'):
            from extract import extract
            if args.command=='convert' and args.output.resolve()==args.pdf.resolve():
                raise ValueError('The HTML output cannot replace the source PDF.')
            audit=extract(args.pdf,args.work,ocr=args.ocr,language=args.ocr_language,facade=selected_pages(args.facsimile))
            normalize_source(args.work)
            store(args.work/'source-normalized.json', {'version': 1})
            unfinished=[c for c in audit.get('caption_audit',[]) if not c['clean_end']]
            print(f'Parsed {len(audit["pages"])} pages; visuals: {audit["counts"]}; unmatched captions: {len(audit["unmatched_captions"])}',flush=True)
            if audit.get('caption_strategy')=='labels-only':
                print('Caption type sizes unavailable (scanned pages); legends stay label-anchored.',flush=True)
            if unfinished:
                print('Captions without a closing sentence: '+', '.join(c['label'] for c in unfinished),flush=True)
            rows=prepare_job(args.work)
        if needs_translation:
            if args.command=='translate':
                rows=prepare_job(args.work)
            output=args.work/translation_name
            if api_config:
                translate_api(rows,args.work,api_config,output)
            else:
                translate(rows,output,prepare_models)
            print(f'Prepared {len(rows)} aligned blocks using the {translator} translator.',flush=True)
        if args.command in ('render','convert'):
            translation=getattr(args,'translations',None) or (args.work/translation_name if args.mode!='en' else None)
            if args.mode!='en' and (translation is None or not translation.is_file()):
                raise ValueError('Run translate or provide a translation JSON before creating a bilingual reader.')
            render(args.work,args.output,translation,args.mode)
            print(args.output.resolve())

if __name__=='__main__':
    try:
        cli()
    except (OSError,ValueError,RuntimeError) as exc:
        sys.exit(str(exc))
