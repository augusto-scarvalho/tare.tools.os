"""Shared presentation for conversation-bound supporting screens."""
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, OptionList, SelectionList, TabPane, TextArea


class SupportPanel(ModalScreen):
    BINDINGS = [
        Binding('pagedown', 'scroll_page(1)', 'Page down', show=False),
        Binding('pageup', 'scroll_page(-1)', 'Page up', show=False),
    ]
    DEFAULT_CSS = '''
    SupportPanel { align: center middle; background: $background 80%; }
    SupportPanel .support-body { width: 96%; max-width: 120; height: 94%; padding: 0 1;
                                background: $background; border: round $primary 35%; }
    SupportPanel.narrow .support-body { width: 100%; height: 100%; border: none; }
    SupportPanel .panel-header { height: 1; margin: 0 0 1 0; }
    SupportPanel .panel-title { width: 1fr; height: 1; text-style: bold; color: $foreground; margin: 0; }
    SupportPanel .support-body Button { height: 1; min-height: 1; width: auto; min-width: 16; padding: 0 1;
                          border: none; background: transparent; color: $text-muted; text-style: none; }
    SupportPanel .support-body Button:hover, SupportPanel .support-body Button:focus,
    SupportPanel .support-body Button.-active { border: none; background: $primary 20%; color: $foreground; }
    SupportPanel .support-body Button.panel-primary { color: $primary; text-style: bold; }
    SupportPanel .support-body Button.panel-danger { color: $warning; }
    SupportPanel .support-body Button:disabled { color: $text-muted 50%; background: transparent; }
    SupportPanel .panel-actions { height: 1; margin: 1 0 0 0; align-horizontal: right; }
    SupportPanel .panel-actions Button { margin-left: 1; }
    SupportPanel Select { height: 1; margin: 0; }
    SupportPanel SelectCurrent { height: 1; border: none; padding: 0 1; background: $panel; }
    SupportPanel Select:focus > SelectCurrent,
    SupportPanel Select.-expanded > SelectCurrent { border: none !important; background: $primary 20%; }
    SupportPanel .support-body Input { height: 1; min-height: 1; border: none; padding: 0 1; background: $panel; }
    SupportPanel .support-body Input:focus { border: none; background: $primary 15%; }
    '''

    def on_resize(self, event):
        self.set_class(event.size.width < 100 or event.size.height < 30, 'narrow')

    def _active_scroll_container(self):
        """Return the visible VerticalScroll to page when focus is on a non-paging control."""
        def is_visible(widget):
            if not widget.display or widget.region.height <= 0:
                return False
            for ancestor in widget.ancestors:
                if ancestor is self:
                    return True
                if not getattr(ancestor, 'display', True):
                    return False
                if isinstance(ancestor, TabPane) and not ancestor.display:
                    return False
            return True

        focused = self.focused
        if focused is not None:
            if isinstance(focused, (TextArea, DataTable, OptionList, SelectionList)):
                return None
            for ancestor in focused.ancestors:
                if ancestor is self:
                    break
                if isinstance(ancestor, VerticalScroll) and is_visible(ancestor) and ancestor.max_scroll_y > 0:
                    return ancestor
        for container in self.query(VerticalScroll):
            if is_visible(container) and container.max_scroll_y > 0:
                return container
        return None

    def action_scroll_page(self, direction: int):
        container = self._active_scroll_container()
        if container is None:
            return
        if direction > 0:
            container.scroll_page_down(animate=False)
        else:
            container.scroll_page_up(animate=False)
