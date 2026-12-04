"""Resolve a comment against its Docx snapshot without following references."""
from dataclasses import dataclass, field
import re
import xml.etree.ElementTree as ET


QUOTE_LIMIT = 1600
EXCERPT_LIMIT = 5000
HEADINGS = {f"h{level}" for level in range(1, 10)}


@dataclass(frozen=True)
class CommentImage:
    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class CommentContext:
    title: str = ""
    quote: str = ""
    excerpt: str = ""
    location: str = "unavailable"
    image_token: str = ""
    image: CommentImage | None = None


def block_text(node, depth=0):
    if depth > 30 or node.tag in {"img", "source", "whiteboard", "mention", "comment"}:
        return ""
    if node.tag == "br":
        return "\n"
    if node.tag == "latex":
        return "$" + (node.text or "") + "$"
    children = (block_text(child, depth + 1) + (child.tail or "") for child in node)
    return (node.text or "") + ("\n" if node.tag in {"table", "tr", "td", "th", "ol", "ul"} else "").join(children)


def compact(text):
    return re.sub(r"[\s$\u200b\ufeff]+", "", text)


def comment_context(snapshot, comment_id, quote):
    quote = quote.strip()[:QUOTE_LIMIT] if isinstance(quote, str) else ""
    try:
        document = ET.fromstring("<document>" + snapshot["content"] + "</document>")
    except (KeyError, TypeError, ET.ParseError):
        return CommentContext(quote=quote, location="quote" if quote else "unavailable")
    title_node = document.find("title")
    title = block_text(title_node).strip()[:140] if title_node is not None else ""
    blocks = [node for node in document if node.tag != "title"]
    reference_map = snapshot.get("reference_map")
    references = reference_map.get("comments") if isinstance(reference_map, dict) else None
    anchor = None
    for entry in references.values() if isinstance(references, dict) else ():
        try:
            ref = ET.fromstring(entry["data"])
        except (AttributeError, KeyError, TypeError, ET.ParseError):
            continue
        if ref.tag == "comment" and ref.get("comment-id") == comment_id:
            anchor = ref.get("block-id")
            selection = ref.find("quote")
            if not quote and selection is not None:
                quote = block_text(selection).strip()[:QUOTE_LIMIT]
            break
    located = next(((index, node) for index, block in enumerate(blocks)
                    for node in block.iter() if anchor and node.get("id") == anchor), None)
    location = "anchor"
    if located is None and quote:
        needle = compact(quote)
        matches = [(index, block) for index, block in enumerate(blocks)
                   if needle and needle in compact(block_text(block))]
        if len(matches) == 1 and compact(block_text(matches[0][1])).count(needle) == 1:
            located = matches[0]
            location = "quote_match"
    if located is None:
        lines = [block_text(block).strip()[:950] for block in blocks[:12]]
        excerpt = "\n\n".join(line for line in lines if line)[:EXCERPT_LIMIT]
        return CommentContext(title, quote, excerpt, "document" if excerpt else "quote" if quote else "unavailable")
    index, node = located
    heading = next((item for item in reversed(blocks[:index]) if item.tag in HEADINGS), None)
    surrounding = ([] if heading is None else [("所在标题", heading, 220)])
    if index > 0 and blocks[index - 1] is not heading:
        surrounding.append(("上文", blocks[index - 1], 850))
    surrounding.append(("引用所在块", node, 1900))
    surrounding.extend(("下文", item, 850) for item in blocks[index + 1:index + 3])
    excerpt = "\n\n".join(f"{label}：{text}" for label, element, limit in surrounding
                          if (text := block_text(element).strip()[:limit]))
    image_token = ""
    if location == "anchor":
        images = [node] if node.tag == "img" else list(node.iter("img")) if quote == "[图片]" else []
        if len(images) == 1 and re.fullmatch(r"[A-Za-z0-9]{1,128}", images[0].get("src", "")):
            image_token = images[0].get("src")
    return CommentContext(title, quote, excerpt[:EXCERPT_LIMIT], location, image_token)
