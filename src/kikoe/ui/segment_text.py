"""The text view that shows and edits one segment's text, sized for any width.

``Gtk.TextView`` answers every height request with the height of its last layout,
whatever width it is offered, so a row in a list first gets the wrong height and only
corrects itself after it has been drawn. This view lays its text out with Pango for the
offered width, line by line as the text view does, so rows are right in the first frame.
"""

from collections.abc import Sequence

from gi.repository import Adw, Gdk, Gtk, Pango

from kikoe.ui.templates import ui_file

_CURSOR_SPACE = 1
"""Pixels the text view keeps free at the end of each line for the caret."""
_MEASURED_WIDTHS = 4
"""Heights kept per text; resizing the window asks about a new width every frame."""
_MATCH_ALPHA = 0.2
_CURRENT_MATCH_ALPHA = 0.6
"""Opacity of the accent color behind found text, and behind the current match."""


@Gtk.Template(filename=ui_file("segment_text"))
class SegmentText(Gtk.TextView):
    __gtype_name__ = "KikoeSegmentText"

    def __init__(self) -> None:
        super().__init__()
        self._preedit = ""
        self._heights: dict[tuple[int, str], int] = {}
        """Heights of the current text by (width, font); width -1 is unlimited."""
        self._match_tags: tuple[Gtk.TextTag, Gtk.TextTag] | None = None
        self._match_accent: Gdk.RGBA | None = None
        self.get_buffer().connect("changed", self._on_buffer_changed)
        self.connect("preedit-changed", self._on_preedit_changed)

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        # The text view asks for a constant size, so GTK would never offer it a width.
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(  # pyright: ignore[reportIncompatibleMethodOverride]  # stubs use private _OrientationValueType
        self, orientation: Gtk.Orientation, for_size: int
    ) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.VERTICAL:
            height = self._height_for(for_size)
            return height, height, -1, -1
        minimum, natural, _baseline, _natural_baseline = Gtk.TextView.do_measure(
            self, orientation, for_size
        )
        return minimum, natural, -1, -1

    def _height_for(self, width: int) -> int:
        """The height at ``width``; with no width, at unlimited width as for a label."""
        font = self.get_pango_context().get_font_description()
        key = width, font.to_string() if font is not None else ""
        height = self._heights.get(key)
        if height is not None:
            return height
        if len(self._heights) >= _MEASURED_WIDTHS:
            self._heights.clear()
        wrap_width = width - self.get_left_margin() - self.get_right_margin() - _CURSOR_SPACE
        height = self.get_top_margin() + self.get_bottom_margin()
        for paragraph in self._laid_out_text().split("\n"):
            layout = self.create_pango_layout(paragraph)
            layout.set_width(max(1, wrap_width) * Pango.SCALE if width >= 0 else -1)
            layout.set_wrap(Pango.WrapMode.WORD_CHAR)
            # Lines are rounded to pixels one by one, as the text view does.
            lines = layout.get_iter()
            while True:
                top, bottom = lines.get_line_yrange()
                height += _pixels(bottom) - _pixels(top)
                if not lines.next_line():
                    break
            height += self.get_pixels_inside_wrap() * (layout.get_line_count() - 1)
            height += self.get_pixels_above_lines() + self.get_pixels_below_lines()
        self._heights[key] = height
        return height

    def show_matches(
        self, text: str, ranges: Sequence[tuple[int, int]], current: tuple[int, int] | None
    ) -> None:
        """Tint the ``ranges`` found in ``text``; the current match is also underlined.

        Nothing changes while the view holds other text, e.g. typing not saved yet: the
        tints already shown move along with that typing.
        """
        if self._match_tags is None and not ranges:
            return
        buffer = self.get_buffer()
        start, end = buffer.get_bounds()
        if buffer.get_text(start, end, False) != text:
            return
        match, current_match = self._find_tags()
        buffer.remove_tag(match, start, end)
        buffer.remove_tag(current_match, start, end)
        for first, last in ranges:
            buffer.apply_tag(
                current_match if (first, last) == current else match,
                buffer.get_iter_at_offset(first),
                buffer.get_iter_at_offset(last),
            )

    def _find_tags(self) -> tuple[Gtk.TextTag, Gtk.TextTag]:
        """The tags that tint matches, in the current accent color.

        Text tags cannot use CSS, so the color is read from the style manager. Only the
        background and underline change: they keep the measured height right.
        """
        if self._match_tags is None:
            match = Gtk.TextTag(name="find-match")
            current = Gtk.TextTag(name="find-current", underline=Pango.Underline.SINGLE)
            table = self.get_buffer().get_tag_table()
            table.add(match)
            table.add(current)
            self._match_tags = match, current
        accent = Adw.StyleManager.get_default().get_accent_color_rgba()
        if self._match_accent is None or not accent.equal(self._match_accent):
            self._match_accent = accent
            for tag, alpha in zip(
                self._match_tags, (_MATCH_ALPHA, _CURRENT_MATCH_ALPHA), strict=True
            ):
                color = accent.copy()
                color.alpha = alpha
                tag.set_property("background-rgba", color)
        return self._match_tags

    def _laid_out_text(self) -> str:
        """The text, including what an input method is still composing at the caret."""
        buffer = self.get_buffer()
        start, end = buffer.get_bounds()
        text = buffer.get_text(start, end, False)
        if self._preedit:
            cursor = buffer.get_iter_at_mark(buffer.get_insert()).get_offset()
            text = text[:cursor] + self._preedit + text[cursor:]
        return text

    def _remeasure(self) -> None:
        self._heights.clear()
        self.queue_resize()

    def _on_buffer_changed(self, _buffer: Gtk.TextBuffer) -> None:
        self._remeasure()

    def _on_preedit_changed(self, _view: Gtk.TextView, preedit: str) -> None:
        self._preedit = preedit
        self._remeasure()


def _pixels(units: int) -> int:
    """Pango units to pixels, rounded like ``PANGO_PIXELS``."""
    return (units + Pango.SCALE // 2) // Pango.SCALE
