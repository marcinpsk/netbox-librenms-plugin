"""Shared HTML-slicing helpers for template-content tests."""

from html.parser import HTMLParser


def extract_enclosing_tag(html, marker, tag="<button"):
    """
    Return the opening ``tag`` of the element that contains ``marker``.

    Slices from the last ``tag`` occurrence before ``marker`` up to (not
    including) the next ``>``, so an assertion can be scoped to one element's
    own attributes — another element carrying the same attribute elsewhere in
    the page can't mask the target element dropping it. Raises ValueError when
    the marker or tag is absent (str.index/str.rindex semantics), which fails
    the calling test loudly instead of asserting against the wrong slice.
    """
    marker_idx = html.index(marker)
    tag_start = html.rindex(tag, 0, marker_idx)
    return html[tag_start : html.index(">", tag_start)]


def open_tags(html, tag):
    """
    Return one attribute dict per opening ``tag`` element in ``html``, in document order.

    ``html.parser`` unescapes attribute values, so a rendered ``&amp;`` reads back as ``&``.
    Use this instead of a substring check when an assertion must hold for EVERY such element:
    a substring check passes as soon as one element carries the attribute.
    """

    class _Collector(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []

        def handle_starttag(self, name, attrs):
            if name == tag:
                self.tags.append(dict(attrs))

    collector = _Collector()
    collector.feed(html)
    return collector.tags


def element_text(html, attribute, value=None):
    """Return the text of the one element whose *attribute* is *value* (None: it has no value), with single spaces."""

    class _Reader(HTMLParser):
        _VOID = frozenset({"input", "br", "hr", "img", "meta", "link"})

        def __init__(self):
            super().__init__()
            self.found, self.depth = [], 0

        def handle_starttag(self, name, attrs):
            if name in self._VOID:
                return
            if self.depth:
                self.depth += 1
            elif (attribute, value) in attrs:
                self.found.append("")
                self.depth = 1

        def handle_endtag(self, name):
            if self.depth and name not in self._VOID:
                self.depth -= 1

        def handle_data(self, data):
            if self.depth:
                self.found[-1] += data

    reader = _Reader()
    reader.feed(html)
    (text,) = reader.found
    return " ".join(text.split())


class _ElementBounds(HTMLParser):
    """Find the source offsets of the element whose id is ``element_id``, as a browser reads the page."""

    # A browser reads textarea and title content as text, and keeps template content out of the document.
    TEXT = ("textarea", "title")
    SKIPPED = (*TEXT, "template")

    def __init__(self, html, element_id):
        super().__init__(convert_charrefs=False)
        self.html, self.element_id = html, element_id
        # HTMLParser.getpos() starts a line only after a newline, so the offsets count newlines only.
        self.line_starts = [0, *(index + 1 for index, char in enumerate(html) if char == "\n")]
        self.tag = None
        self.depth = 0
        self.start = self.end = None
        # The open skipped elements, innermost last.
        self.skipped = []

    def _offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_starttag(self, name, attrs):
        if self.skipped:
            # Text content holds no element, so only a template opens a skipped element in a template.
            if self.skipped[-1] not in self.TEXT and name in self.SKIPPED:
                self.skipped.append(name)
            return
        if self.tag is None and dict(attrs).get("id") == self.element_id:
            self.tag, self.depth, self.start = name, 1, self._offset()
        elif self.end is None and name == self.tag:
            self.depth += 1
        if name in self.SKIPPED:
            self.skipped.append(name)

    def handle_startendtag(self, name, attrs):
        # A quoted attribute value can hold ">", so a self-closing element ends with its own start tag text.
        if not self.skipped and self.tag is None and dict(attrs).get("id") == self.element_id:
            self.tag, self.start = name, self._offset()
            self.end = self.start + len(self.get_starttag_text())

    def handle_endtag(self, name):
        if self.skipped:
            if name != self.skipped[-1]:
                return
            self.skipped.pop()
            if self.skipped:
                return
        if self.end is None and name == self.tag:
            self.depth -= 1
            if self.depth == 0:
                self.end = self.html.index(">", self._offset()) + 1


def element_html(html, element_id):
    """
    Return the source of the element whose id is ``element_id``, from its opening tag through its end tag.

    Use it to scope an assertion to one element: a later element on the page cannot satisfy it.
    Raises ValueError when no element has the id or the element has no end tag.
    """
    bounds = _ElementBounds(html, element_id)
    bounds.feed(html)
    if bounds.start is None or bounds.end is None:
        raise ValueError(f"No complete element has the id {element_id!r}.")
    return html[bounds.start : bounds.end]
