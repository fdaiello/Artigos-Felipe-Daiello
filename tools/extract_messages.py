"""Turn the exported MisterPostman messages into one clean folder per message.

Usage: python3 tools/extract_messages.py [export/mensagens.json] [images] [messages]

For every message this writes  <out>/<date>-<slug>-<id>/
    index.html   clean, style-free HTML (article > div sections > p / h* / figure / ul)
    meta.json    id, title, date, images, attachments, problems
    images/      copies of the images the message uses
    files/       copies of attached PDFs / Word files
plus <out>/index.json (all messages) and <out>/report.json (problems, unused source files).

Requires lxml.
"""
import base64
import binascii
import html
import json
import os
import re
import shutil
import sys
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

import lxml.html

GUID = "ed03b895-23d7-4d2a-874e-379172015ebe"
DATA_URI = re.compile(r"data:image/([a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)")
BR = object()
EXCLUDED_IDS = {80667}  # empty draft "Nas pegadas do Conde Drácula" (only "sem texto")

DROP_TAGS = {"script", "style", "meta", "title", "link", "head", "xml", "object", "embed", "iframe", "map", "area"}
INLINE = {"strong": "strong", "b": "strong", "em": "em", "i": "em", "a": "a", "sup": "sup", "sub": "sub"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
CONTAINERS = {"div", "table", "blockquote", "td", "th", "tr", "section", "article"}
TEMPLATE_IDS = {"header", "menu", "footer"}
SECTION_TAGS = CONTAINERS | {"center"}


class Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs=None, children=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = children if children is not None else []


# ---------------------------------------------------------------- parsing

def to_tree(el):
    """lxml element -> Node tree (comments dropped, tail text turned into siblings)."""
    node = Node(el.tag.lower(), {k.lower(): v for k, v in el.attrib.items()})
    if el.text:
        node.children.append(el.text)
    for child in el:
        if isinstance(child.tag, str):
            tag = child.tag.lower()
            if tag not in DROP_TAGS and not tag.startswith("v:"):
                node.children.append(to_tree(child))
        if child.tail:
            node.children.append(child.tail)
    return node


def find(node, pred):
    for ch in node.children:
        if isinstance(ch, Node):
            if pred(ch):
                return ch
            hit = find(ch, pred)
            if hit is not None:
                return hit
    return None


def text_of(node):
    if isinstance(node, str):
        return node
    if node is BR:
        return " "
    return "".join(text_of(c) for c in node.children)


def clean_text(s):
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def strip_template(root):
    """Remove the platform template in place; return (content children, template headline or None).

    Content can also sit outside the template wrapper (e.g. a trailing photo gallery), so the
    whole tree is kept and only the template parts are cut out.
    """
    wrap = find(root, lambda n: n.attrs.get("id", "").lower() == "wrap")
    if wrap is None:
        return root.children, None
    headline = None
    header = find(wrap, lambda n: n.attrs.get("id", "").lower() == "header")
    if header is not None:
        headline = re.sub(r"\s*por Felipe Daiello\s*$", "", clean_text(text_of(header)), flags=re.I) or None
    content = []
    for ch in wrap.children:
        if isinstance(ch, Node):
            ident = ch.attrs.get("id", "").lower()
            if ident == "div4":  # separator before the "Patrocínios" sponsor block
                break
            if ident in TEMPLATE_IDS:
                continue
        content.append(ch)
    wrap.children = content
    return root.children, headline


# ---------------------------------------------------------------- assets

def slug(s, limit=60):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    return s[:limit].strip("-") or "sem-titulo"


class Assets:
    """Copies images/attachments of one message and records problems."""

    def __init__(self, source_index, msg_dir, data_images, used_sources):
        self.source_index = source_index
        self.msg_dir = msg_dir
        self.data_images = data_images
        self.used_sources = used_sources
        self.names = {}  # (sub, source key) -> relative path
        self.taken = set()
        self.images, self.attachments = [], []
        self.missing, self.dropped, self.external = [], [], []

    def _dest(self, sub, key, filename):
        if (sub, key) in self.names:
            return self.names[(sub, key)], False
        stem, ext = os.path.splitext(filename)
        base, n = slug(stem, 80), 1
        rel = f"{sub}/{base}{ext.lower()}"
        while rel in self.taken:
            n += 1
            rel = f"{sub}/{base}-{n}{ext.lower()}"
        self.taken.add(rel)
        self.names[(sub, key)] = rel
        os.makedirs(os.path.join(self.msg_dir, sub), exist_ok=True)
        return rel, True

    def _copy_source(self, sub, key):
        key = unicodedata.normalize("NFC", key).lower().lstrip("/")
        src = self.source_index.get(key)
        if src is None:
            return None
        rel, new = self._dest(sub, key, os.path.basename(src))
        if new:
            shutil.copyfile(src, os.path.join(self.msg_dir, rel))
            self.used_sources.add(key)
            (self.images if sub == "images" else self.attachments).append(rel)
        return rel

    @staticmethod
    def guid_key(url):
        i = url.lower().find(GUID + "/")
        if i < 0:
            return None
        return unquote(url[i + len(GUID) + 1:].split("?")[0].split("#")[0])

    def image(self, src):
        """Return the new relative src, or None when the image must be dropped."""
        src = (src or "").strip()
        if src.startswith("dataimg:"):
            ext, raw = self.data_images[int(src.split(":")[1])]
            if raw is None:
                self.dropped.append("embedded image with invalid base64 data")
                return None
            name = f"embedded-{len([k for k in self.names if k[1].startswith('data:')]) + 1:02d}.{ext}"
            rel, _ = self._dest("images", "data:" + src, name)
            with open(os.path.join(self.msg_dir, rel), "wb") as fh:
                fh.write(raw)
            self.images.append(rel)
            return rel
        low = src.lower()
        if not src or "/templates/" in low or low.endswith("/images/clips.png"):
            return None  # platform decoration
        if low.startswith("file:") or re.match(r"^[a-z]:\\", low):
            self.dropped.append(src)  # pointed at the author's own disk; never uploaded
            return None
        key = self.guid_key(src)
        if key is not None:
            rel = self._copy_source("images", key)
            if rel is None:
                self.missing.append(src)
            return rel
        self.external.append(src)
        return src

    def link(self, href):
        """Return (new href or None to unwrap, drop_whole_anchor)."""
        href = (href or "").strip()
        low = href.lower()
        parts = urlsplit(href)
        host = (parts.hostname or "").lower()
        if "banner-link.com.br" in host:
            return None, True
        if host.endswith("misterpostman.com.br"):
            if "leanexo.aspx" in low:
                q = parse_qs(parts.query)
                path, fn = q.get("Path", q.get("path", [""]))[0], q.get("Fn", q.get("fn", [""]))[0]
                i = path.lower().find(GUID)
                key = (path[i + len(GUID):].strip("/") + "/" + fn).lstrip("/") if i >= 0 else fn
                rel = self._copy_source("files", key)
                if rel is None:
                    self.missing.append(href)
                return rel, False
            key = self.guid_key(href)
            if key is not None:
                rel = self._copy_source("files", key)
                if rel is None:
                    self.missing.append(href)
                return rel, False
            return None, parts.path in ("", "/")  # bare link to the platform home page
        if not href or low.startswith(("file:", "javascript:", "#")) or host == "tempuri.org":
            return None, False
        return href, False


# ---------------------------------------------------------------- restructuring

def is_blank(x):
    return isinstance(x, str) and not x.replace("\xa0", " ").strip()


def has_img(node):
    return isinstance(node, Node) and (node.tag == "img" or any(has_img(c) for c in node.children))


def dissolve_tables(node):
    """Replace layout tables by plain divs; 'image | short text' rows become captioned figures."""
    for i, ch in enumerate(node.children):
        if not isinstance(ch, Node):
            continue
        dissolve_tables(ch)
        if ch.tag == "tr":
            cells = [c for c in ch.children if isinstance(c, Node) and c.tag in ("td", "th")]
            if len(cells) == 2:
                pics = [c for c in cells if has_img(c) and not clean_text(text_of(c))]
                caps = [c for c in cells if not has_img(c) and 0 < len(clean_text(text_of(c))) < 200]
                if len(pics) == 1 and len(caps) == 1:
                    node.children[i] = Node("captioned", {}, [pics[0], caps[0]])
                    continue
        if ch.tag in ("table", "tbody", "thead", "tfoot", "tr", "td", "th", "caption"):
            if ch.tag == "table":
                ch.attrs["data-table"] = "1"  # a table stays together as one section
            ch.tag = "div"


class Flattener:
    """Flattens arbitrary nested legacy markup into a list of simple blocks."""

    def __init__(self, assets):
        self.assets = assets
        self.blocks = []
        self.cur = []     # inline items of the paragraph being built
        self.stack = []   # active inline wrappers: (tag, attrs)

    # -- inline accumulation
    def add_text(self, s):
        s = re.sub(r"\s+", " ", s.replace("\xa0", " "))
        if not s:
            return
        item = s
        for tag, attrs in reversed(self.stack):
            item = Node(tag, dict(attrs), [item])
        self.cur.append(item)

    def flush(self, tag="p"):
        items, self.cur = self.cur, []
        para = []
        run = 0
        for it in items + [BR, BR]:
            if it is BR:
                run += 1
                continue
            if run >= 2:
                self._emit(tag, para)
                para = []
            elif run == 1 and para:
                para.append(BR)
            run = 0
            para.append(it)
        self._emit(tag, para)

    def _emit(self, tag, para):
        para = merge_inline(para)
        trim(para)
        if not para or not clean_text("".join(text_of(p) for p in para)):
            return
        if tag == "p" and clean_text("".join(text_of(p) for p in para)).rstrip(":").lower() == "patrocínios":
            return
        self.blocks.append(Node(tag, {}, para))

    def figure(self, src, alt, caption=None):
        rel = self.assets.image(src)
        if rel is None:
            return
        alt = clean_text(alt or "")
        if alt.lower() in ("replace img", "detalhes"):
            alt = ""
        kids = [Node("img", {"src": rel, "alt": alt})]
        if caption:
            kids.append(Node("figcaption", {}, [caption]))
        self.blocks.append(Node("figure", {}, kids))

    # -- tree walk
    def walk(self, children):
        for ch in children:
            if isinstance(ch, str):
                self.add_text(ch)
                continue
            tag = ch.tag
            if tag == "br":
                self.cur.append(BR)
            elif tag == "img":
                if (ch.attrs.get("alt") or "").strip().lower() == "replace img" and "/templates/" in ch.attrs.get("src", "").lower():
                    continue
                self.flush()
                self.figure(ch.attrs.get("src"), ch.attrs.get("alt"))
            elif tag == "captioned":
                self.flush()
                caption = clean_text(text_of(ch.children[1]))
                imgs = []
                collect_imgs(ch.children[0], imgs)
                for n, im in enumerate(imgs):
                    self.figure(im.attrs.get("src"), im.attrs.get("alt"), caption if n == len(imgs) - 1 else None)
            elif tag in INLINE:
                attrs = {}
                if tag == "a":
                    href, drop = self.assets.link(ch.attrs.get("href"))
                    if drop:
                        continue
                    if href is None:
                        self.walk(ch.children)
                        continue
                    attrs = {"href": href}
                    if not clean_text(text_of(ch)) and not has_img(ch):
                        continue
                self.stack.append((INLINE[tag], attrs))
                self.walk(ch.children)
                self.stack.pop()
            elif tag in HEADINGS:
                self.flush()
                self.walk(ch.children)
                self.flush(tag)
            elif tag in ("ul", "ol"):
                self.flush()
                items = []
                for li in ch.children:
                    if is_blank(li):
                        continue
                    sub = Flattener(self.assets)
                    sub.walk(li.children if isinstance(li, Node) else [li])
                    sub.flush()
                    inline = []
                    for b in sub.blocks:
                        if b.tag == "figure":
                            self.blocks.append(b)
                            continue
                        if inline:
                            inline.append(BR)
                        inline.extend(b.children)
                    if inline:
                        items.append(Node("li", {}, inline))
                if items:
                    self.blocks.append(Node(tag, {}, items))
            elif tag == "hr":
                self.flush()
                self.blocks.append(Node("hr"))
            elif tag in ("p", "div", "blockquote", "li", "dd", "dt", "dl", "pre", "address", "section", "article", "form"):
                self.flush()
                self.walk(ch.children)
                self.flush()
            else:  # font, span, center, u, o:p, st1:* ... -> keep only the content
                self.walk(ch.children)


def collect_imgs(node, out):
    if isinstance(node, Node):
        if node.tag == "img":
            out.append(node)
        for c in node.children:
            collect_imgs(c, out)


def merge_inline(items):
    """Merge neighbours like <strong>a</strong> <strong>b</strong>; drop empty wrappers."""
    out = []
    for it in items:
        if isinstance(it, Node):
            it.children = merge_inline(it.children)
            if not it.children:
                continue
            prev = out[-1] if out else None
            if isinstance(prev, Node) and prev.tag == it.tag and prev.attrs == it.attrs:
                prev.children = merge_inline(prev.children + it.children)
                continue
            if (isinstance(prev, str) and not prev.strip() and len(out) > 1 and isinstance(out[-2], Node)
                    and out[-2].tag == it.tag and out[-2].attrs == it.attrs):
                out.pop()
                out[-1].children = merge_inline(out[-1].children + [" "] + it.children)
                continue
            out.append(it)
        elif isinstance(it, str) and out and isinstance(out[-1], str):
            out[-1] = re.sub(r" +", " ", out[-1] + it)
        else:
            out.append(it)
    return out


def trim(para):
    while para and (para[0] is BR or is_blank(para[0])):
        para.pop(0)
    while para and (para[-1] is BR or is_blank(para[-1])):
        para.pop()
    if para and isinstance(para[0], str):
        para[0] = para[0].lstrip()
    if para and isinstance(para[-1], str):
        para[-1] = para[-1].rstrip()


def unwrap_single(children):
    children = [c for c in children if not is_blank(c)]
    while len(children) == 1 and isinstance(children[0], Node) and children[0].tag in SECTION_TAGS:
        children = [c for c in children[0].children if not is_blank(c)]
    return children


def build_sections(children, assets):
    """Containers holding 2+ blocks are sections; loose content between them is grouped.

    A container that itself holds several such containers is opened up, so the sections are
    the innermost meaningful groups (one text + photos table of the template, for example).
    """
    sections, run = [], []

    def close_run():
        if run:
            sections.append(list(run))
            run.clear()

    def flat(nodes):
        f = Flattener(assets)
        f.walk(nodes)
        f.flush()
        return f.blocks

    def rich(node):
        return isinstance(node, Node) and node.tag in SECTION_TAGS and count_content(node) >= 2

    def visit(children):
        for ch in unwrap_single(children):
            if isinstance(ch, Node) and ch.tag in SECTION_TAGS:
                inner = unwrap_single(ch.children)
                if "data-table" not in ch.attrs and sum(1 for c in inner if rich(c)) >= 2:
                    visit(inner)
                    continue
                blocks = flat([ch])
                if len(blocks) >= 2:
                    close_run()
                    sections.append(blocks)
                else:
                    run.extend(blocks)
            else:
                run.extend(flat([ch]))

    visit(children)
    close_run()
    return [group_figures(s) for s in sections if s]


def count_content(node):
    """Rough number of blocks a container would produce (text-bearing blocks + images)."""
    n = 0
    for ch in node.children:
        if isinstance(ch, str):
            n += 1 if ch.replace("\xa0", " ").strip() else 0
        elif ch.tag == "img":
            n += 1
        elif ch.tag in SECTION_TAGS or ch.tag in ("p", "ul", "ol", "tr", "td", "th", "tbody") or ch.tag in HEADINGS:
            n += count_content(ch) if (ch.tag in SECTION_TAGS or has_img(ch)) else (1 if clean_text(text_of(ch)) else 0)
        elif has_img(ch) or clean_text(text_of(ch)):
            n += 1
        if n >= 2:
            return n
    return n


def group_figures(blocks):
    out, i = [], 0
    while i < len(blocks):
        j = i
        while j < len(blocks) and blocks[j].tag == "figure":
            j += 1
        if j - i >= 2:
            out.append(Node("div", {"class": "gallery"}, blocks[i:j]))
            i = j
        else:
            out.append(blocks[i])
            i += 1
    return out


# ---------------------------------------------------------------- output

def render_inline(items):
    parts = []
    for it in items:
        if it is BR:
            parts.append("<br>")
        elif isinstance(it, str):
            parts.append(html.escape(it, quote=False))
        else:
            parts.append(f"<{it.tag}{render_attrs(it.attrs)}>{render_inline(it.children)}</{it.tag}>")
    return "".join(parts)


def render_attrs(attrs):
    return "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in attrs.items())


def render_block(b, indent):
    pad = "  " * indent
    if b.tag == "hr":
        return f"{pad}<hr>"
    if b.tag == "figure":
        lines = [f"{pad}<figure>"]
        for k in b.children:
            if k.tag == "img":
                lines.append(f"{pad}  <img{render_attrs(k.attrs)}>")
            else:
                lines.append(f"{pad}  <figcaption>{render_inline(k.children)}</figcaption>")
        return "\n".join(lines + [f"{pad}</figure>"])
    if b.tag in ("ul", "ol"):
        lines = [f"{pad}<{b.tag}>"] + [f"{pad}  <li>{render_inline(li.children)}</li>" for li in b.children]
        return "\n".join(lines + [f"{pad}</{b.tag}>"])
    if b.tag == "div":
        inner = "\n".join(render_block(k, indent + 1) for k in b.children)
        return f"{pad}<div{render_attrs(b.attrs)}>\n{inner}\n{pad}</div>"
    return f"{pad}<{b.tag}>{render_inline(b.children)}</{b.tag}>"


def render_page(title, sections):
    body = "\n".join(render_block(Node("div", {}, s), 2) for s in sections)
    return (
        "<!doctype html>\n<html lang=\"pt-BR\">\n<head>\n  <meta charset=\"utf-8\">\n"
        f"  <title>{html.escape(title, quote=False)}</title>\n</head>\n<body>\n  <article>\n{body}\n  </article>\n</body>\n</html>\n"
    )


def count_blocks(sections, tag):
    n = 0
    for s in sections:
        for b in s:
            n += sum(1 for k in b.children if k.tag == tag) if b.tag == "div" else int(b.tag == tag)
    return n


# ---------------------------------------------------------------- main

def index_sources(images_dir):
    index = {}
    for d, _, files in os.walk(images_dir):
        for f in files:
            path = os.path.join(d, f)
            key = unicodedata.normalize("NFC", os.path.relpath(path, images_dir)).lower()
            index[key] = path
    return index


def process(row, source_index, out_dir, used_sources):
    mid = row["mensagemId"]
    title = clean_text(row["nome"] or "") or f"Mensagem {mid}"
    date = (row["DtCriacao"] or "")[:19]
    folder = f"{date[:10] or '0000-00-00'}-{slug(title)}-{mid}"
    msg_dir = os.path.join(out_dir, folder)
    if os.path.isdir(msg_dir):
        shutil.rmtree(msg_dir)
    os.makedirs(msg_dir)

    data_images = []

    def stash(m):
        ext = {"jpeg": "jpg", "svg+xml": "svg", "x-icon": "ico"}.get(m.group(1).lower(), m.group(1).lower())
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", m.group(2)), validate=False)
        except (binascii.Error, ValueError):
            raw = None
        data_images.append((ext, raw))
        return f"dataimg:{len(data_images) - 1}"

    content = DATA_URI.sub(stash, row["conteudo"] or "")
    root = to_tree(lxml.html.fragment_fromstring(content, create_parent="div"))
    children, headline = strip_template(root)
    holder = Node("div", {}, children)
    dissolve_tables(holder)
    assets = Assets(source_index, msg_dir, data_images, used_sources)
    sections = build_sections(holder.children, assets)

    with open(os.path.join(msg_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(render_page(title, sections))
    text = " ".join(clean_text(text_of(b)) for s in sections for b in s)
    meta = {
        "id": mid,
        "title": title,
        "headline": headline if headline and headline != title else None,
        "date": date,
        "folder": folder,
        "words": len(text.split()),
        "paragraphs": count_blocks(sections, "p"),
        "images": assets.images,
        "attachments": assets.attachments,
        "missing": assets.missing,
        "dropped_local_images": assets.dropped,
        "external_images": assets.external,
    }
    with open(os.path.join(msg_dir, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    return meta


def main():
    export = sys.argv[1] if len(sys.argv) > 1 else "export/mensagens.json"
    images_dir = sys.argv[2] if len(sys.argv) > 2 else "images"
    out_dir = sys.argv[3] if len(sys.argv) > 3 else "messages"
    with open(export, encoding="utf-8") as fh:
        rows = json.load(fh)
    source_index = index_sources(images_dir)
    os.makedirs(out_dir, exist_ok=True)
    used, metas = set(), []
    for row in rows:
        if row["mensagemId"] in EXCLUDED_IDS:
            continue
        metas.append(process(row, source_index, out_dir, used))
    with open(os.path.join(out_dir, "index.json"), "w", encoding="utf-8") as fh:
        json.dump(metas, fh, ensure_ascii=False, indent=1)
    report = {
        "messages": len(metas),
        "images_copied": sum(len(m["images"]) for m in metas),
        "attachments_copied": sum(len(m["attachments"]) for m in metas),
        "messages_without_text": [m["folder"] for m in metas if m["words"] == 0],
        "missing": {m["folder"]: m["missing"] for m in metas if m["missing"]},
        "dropped_local_images": {m["folder"]: m["dropped_local_images"] for m in metas if m["dropped_local_images"]},
        "external_images": {m["folder"]: m["external_images"] for m in metas if m["external_images"]},
        "unused_source_files": sorted(set(source_index) - used),
    }
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print(f"messages: {report['messages']}")
    print(f"images copied: {report['images_copied']}  attachments copied: {report['attachments_copied']}")
    print(f"missing references: {sum(len(v) for v in report['missing'].values())} in {len(report['missing'])} messages")
    print(f"dropped local-disk images: {sum(len(v) for v in report['dropped_local_images'].values())}")
    print(f"external images kept: {sum(len(v) for v in report['external_images'].values())}")
    print(f"messages without text: {len(report['messages_without_text'])}")
    print(f"source files no message uses: {len(report['unused_source_files'])} of {len(source_index)}")


if __name__ == "__main__":
    main()
